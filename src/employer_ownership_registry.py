"""Persistent employer ownership registry (P1c-2).

Durable record of ownership relationships independently established under
the approved A -> B/C contract:

- ``corporate_root``: A, structured organization evidence on an independent
  (generated or company-domain-hint) root. It establishes corporate identity
  only and never authorizes a posting on its own. Aliases attach here.
- ``recruitment``: A followed by B/C, a published careers link (or its redirect
  chain) from that confirmed root to an exact recruitment scope: an ATS
  provider + tenant, or a recruitment host.
- ``employer_ownership_aliases``: names the same controlling organization asserts
  in the bound organization evidence (name / legalName / alternateName).

Authority = validity 'valid' AND current policy version AND now < expires_at
AND the relationship is not quarantined (a scope or corporate host claimed by
different employers) AND its corporate root is not contradicted. expires_at is
the ACTUAL observation time + 30 days. Reads never create, refresh or extend.

Writes come only from an in-process discovery OBSERVATION (open_observation ->
record_* -> persist, consumed once). Job dictionaries, flags, basis strings and
caller timestamps are never admission evidence. Posting verification, matched
or legacy records, search-dependent roots, guessed or searched tenants, titles,
hostnames and posting-declared websites never write here.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

POLICY_VERSION = "employer-ownership-v1"
TTL = timedelta(days=30)
TABLE = "employer_ownership_registry"
ALIAS_TABLE = "employer_ownership_aliases"

KIND_CORPORATE_ROOT = "corporate_root"
KIND_RECRUITMENT = "recruitment"
VALID = "valid"
CONTRADICTED = "contradicted"
OUTCOME_CONFIRMED = "confirmed"
OUTCOME_TRANSIENT = "transient_failure"
OUTCOME_CONTRADICTION = "contradiction"
QUARANTINE_REASON = "conflicting_employer"

# Corporate-identity bases (A and the approved alternative encodings).
CORPORATE_BASES = frozenset({
    "A_jsonld", "A_microdata", "A_rdfa", "A_linked_page_jsonld",
})
RELATIONSHIP_BASIS = "B_published_careers_link"


def now_utc() -> datetime:
    """Injectable clock: tests patch this function."""
    return datetime.now(timezone.utc)


def _utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# ------------------------------------------------------------------ schema
SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    entry_id VARCHAR PRIMARY KEY,
    relationship_kind VARCHAR NOT NULL,
    employer_key VARCHAR NOT NULL,
    employer_display_name VARCHAR,
    corporate_root VARCHAR NOT NULL,
    corporate_url VARCHAR NOT NULL,
    corporate_host VARCHAR NOT NULL,
    root_source VARCHAR NOT NULL,
    corporate_basis VARCHAR NOT NULL,
    organization_page_url VARCHAR,
    relationship_basis VARCHAR,
    careers_url VARCHAR,
    published_destination VARCHAR,
    scope_provider VARCHAR,
    scope_id VARCHAR,
    evidence_chain_json VARCHAR NOT NULL,
    policy_version VARCHAR NOT NULL,
    first_confirmed_at TIMESTAMPTZ NOT NULL,
    confirmed_at TIMESTAMPTZ NOT NULL,
    last_validated_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    validity_state VARCHAR NOT NULL,
    status_reason VARCHAR,
    status_changed_at TIMESTAMPTZ,
    last_revalidation_outcome VARCHAR,
    last_revalidation_reason VARCHAR,
    last_revalidation_at TIMESTAMPTZ
);
CREATE TABLE IF NOT EXISTS {ALIAS_TABLE} (
    alias_id VARCHAR PRIMARY KEY,
    employer_key VARCHAR NOT NULL,
    alias_key VARCHAR NOT NULL,
    alias_display_name VARCHAR,
    evidence_property VARCHAR NOT NULL,
    source_entry_id VARCHAR NOT NULL,
    organization_page_url VARCHAR,
    policy_version VARCHAR NOT NULL,
    confirmed_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
);
"""


def ensure_tables(connection) -> None:
    """Idempotent, additive schema. Databases without entries keep P1c-1 rules."""
    for statement in filter(None, (part.strip() for part in SCHEMA.split(";"))):
        connection.execute(statement)


def initialize_registry_tables() -> None:
    from src.database import get_connection
    with get_connection() as connection:
        ensure_tables(connection)


def _tables_present(connection) -> bool:
    names = {row[0] for row in connection.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_name IN (?, ?)",
        [TABLE, ALIAS_TABLE]).fetchall()}
    return names == {TABLE, ALIAS_TABLE}


# ------------------------------------------------------------------ identities
def scope_identity(url: str | None) -> tuple[str, str] | None:
    """Exact recruitment scope (provider, tenant) or ('host', host). None if unvalidatable."""
    from src.verified_posting_identity import recruitment_scope
    provider, scope_id = recruitment_scope(str(url or ""))
    if not provider or not scope_id or provider == "shared_platform":
        return None
    return provider, scope_id


def recruitment_entry_covers(entry, url):
    """Check the persisted destination as well as the indexed provider and tenant."""
    from src.verified_posting_identity import recruitment_region_covers
    scope = scope_identity(url)
    return bool(scope and (entry.get("scope_provider"), entry.get("scope_id")) == scope
                and recruitment_region_covers(entry.get("published_destination"), url))


def corporate_host(url: str | None) -> str:
    from urllib.parse import urlsplit
    return (urlsplit(str(url or "")).hostname or "").casefold().removeprefix("www.")


def entry_id_for(kind: str, employer_key: str, corp_host: str,
                 scope: tuple[str, str] | None = None) -> str:
    parts = [kind, employer_key, corp_host, *(scope or ("", ""))]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def is_authoritative(row: dict | None, now: datetime | None = None) -> bool:
    """Row-level validity: valid, current policy, unexpired. Pure; never extends anything.

    Not sufficient alone: see entry_authority (quarantine and corporate root).
    """
    if not row:
        return False
    now = now or now_utc()
    expires = _utc(row.get("expires_at"))
    return bool(row.get("validity_state") == VALID
                and row.get("policy_version") == POLICY_VERSION
                and expires is not None and now < expires)


# ------------------------------------------------------------------ reads
def _rows(connection, sql: str, params: list) -> list[dict]:
    cursor = connection.execute(sql, params)
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, values)) for values in cursor.fetchall()]


def authority_context(connection) -> dict:
    """Relationships that grant nothing, whoever claims them.

    quarantined_scopes / quarantined_hosts: disputed between employers
    (conflict quarantine; never lifted automatically). blocked_roots:
    (employer, corporate host) pairs whose corporate-root entry is contradicted.
    """
    if not _tables_present(connection):
        return {"quarantined_scopes": set(), "quarantined_hosts": set(), "blocked_roots": set()}
    scopes, hosts, blocked = set(), set(), set()
    for row in _rows(connection, f"SELECT relationship_kind, employer_key, corporate_host, scope_provider, "
                                 f"scope_id, validity_state, status_reason FROM {TABLE} "
                                 f"WHERE validity_state <> ? OR status_reason = ?", [VALID, QUARANTINE_REASON]):
        if row["status_reason"] == QUARANTINE_REASON:
            if row["relationship_kind"] == KIND_RECRUITMENT:
                scopes.add((row["scope_provider"], row["scope_id"]))
            else:
                hosts.add(row["corporate_host"])
        if row["relationship_kind"] == KIND_CORPORATE_ROOT and row["validity_state"] == CONTRADICTED:
            blocked.add((row["employer_key"], row["corporate_host"]))
    return {"quarantined_scopes": scopes, "quarantined_hosts": hosts, "blocked_roots": blocked}


def entry_authority(row: dict | None, context: dict, now: datetime | None = None) -> bool:
    """Full authority of a stored entry under the given context."""
    if not is_authoritative(row, now):
        return False
    if row.get("corporate_host") in context["quarantined_hosts"]:
        return False
    if (row.get("employer_key"), row.get("corporate_host")) in context["blocked_roots"]:
        return False
    if row.get("relationship_kind") == KIND_RECRUITMENT and (
            (row.get("scope_provider"), row.get("scope_id")) in context["quarantined_scopes"]):
        return False
    return True


def load_entry(entry_id: str | None) -> dict | None:
    """The persisted entry itself (no authority judgement). None if absent."""
    if not entry_id:
        return None
    from src.database import get_connection
    with get_connection() as connection:
        if not _tables_present(connection):
            return None
        rows = _rows(connection, f"SELECT * FROM {TABLE} WHERE entry_id = ?", [str(entry_id)])
    return rows[0] if rows else None


def authoritative_entry(entry_id: str | None, *, connection=None, now: datetime | None = None) -> dict | None:
    """The stored entry when it is fully authoritative NOW (save-time re-read), else None."""
    if not entry_id:
        return None
    if connection is None:
        from src.database import get_connection
        with get_connection() as own:
            return authoritative_entry(entry_id, connection=own, now=now)
    if not _tables_present(connection):
        return None
    rows = _rows(connection, f"SELECT * FROM {TABLE} WHERE entry_id = ?", [str(entry_id)])
    if not rows:
        return None
    return rows[0] if entry_authority(rows[0], authority_context(connection), now) else None


def recruitment_entry_id(employer_key: str, corporate_url: str | None, posting_url: str | None) -> str | None:
    """Deterministic id of the recruitment entry an in-process chain must have been admitted as."""
    scope = scope_identity(posting_url)
    host = corporate_host(corporate_url)
    if not employer_key or not scope or not host:
        return None
    return entry_id_for(KIND_RECRUITMENT, employer_key, host, scope)


def employer_snapshot(employer_key: str) -> dict:
    """Read-only snapshot for discovery and selection (claims and guidance only).

    Includes the employer's rows (valid or not), its aliases and the authority
    context (quarantine, blocked roots). Never authority at save time.
    """
    snapshot = {"employer_key": employer_key, "entries": [], "aliases": [],
                "context": {"quarantined_scopes": set(), "quarantined_hosts": set(), "blocked_roots": set()}}
    if not employer_key:
        return snapshot
    from src.database import get_connection
    with get_connection() as connection:
        if not _tables_present(connection):
            return snapshot
        snapshot["entries"] = _rows(connection, f"SELECT * FROM {TABLE} WHERE employer_key = ?", [employer_key])
        snapshot["aliases"] = _rows(connection, f"SELECT * FROM {ALIAS_TABLE} WHERE employer_key = ?",
                                    [employer_key])
        snapshot["context"] = authority_context(connection)
    return snapshot


def snapshot_authority(entry: dict, snapshot: dict, now: datetime | None = None) -> bool:
    return entry_authority(entry, snapshot.get("context") or authority_context_empty(), now)


def authority_context_empty() -> dict:
    return {"quarantined_scopes": set(), "quarantined_hosts": set(), "blocked_roots": set()}


def authoritative_aliases(employer_key: str, now: datetime | None = None,
                          snapshot: dict | None = None) -> set[str]:
    """Alias keys whose source corporate-root entry is fully authoritative.

    DB read unless a snapshot is given (selection only). Aliases of a
    quarantined or contradicted root, or reconciled away, grant nothing.
    """
    if not employer_key:
        return set()
    now = now or now_utc()
    data = snapshot if snapshot is not None else employer_snapshot(employer_key)
    entries = {row["entry_id"]: row for row in data.get("entries", [])}
    context = data.get("context") or authority_context_empty()
    keys = set()
    for alias in data.get("aliases", []):
        source = entries.get(alias.get("source_entry_id"))
        expires = _utc(alias.get("expires_at"))
        if (alias.get("employer_key") == employer_key and alias.get("policy_version") == POLICY_VERSION
                and expires is not None and now < expires and source is not None
                and source.get("relationship_kind") == KIND_CORPORATE_ROOT
                and entry_authority(source, context, now)):
            keys.add(alias["alias_key"])
    return keys


# ------------------------------------------------------------------ observations
_OBSERVATIONS: dict[str, dict] = {}
_MAX_OPEN_OBSERVATIONS = 256


def open_observation(employer_key: str, company_name: str, snapshot: dict | None = None) -> str:
    """Start one discovery observation (in-process, single use). Returns its id."""
    import uuid
    while len(_OBSERVATIONS) >= _MAX_OPEN_OBSERVATIONS:
        _OBSERVATIONS.pop(next(iter(_OBSERVATIONS)))
    observation_id = uuid.uuid4().hex
    _OBSERVATIONS[observation_id] = {
        "employer_key": employer_key, "company_name": company_name, "opened_at": now_utc(),
        "admissions": [], "revalidations": [],
        "snapshot_entry_ids": {row["entry_id"] for row in (snapshot or {}).get("entries", [])},
    }
    return observation_id


def record_admission(observation_id: str, evidence: dict) -> None:
    """Called by discovery at the moment it observed a fresh qualifying fetch."""
    observation = _OBSERVATIONS.get(observation_id)
    if observation is not None:
        observation["admissions"].append(dict(evidence, observed_at=now_utc()))


def record_revalidation(observation_id: str, outcome: dict) -> None:
    observation = _OBSERVATIONS.get(observation_id)
    if observation is not None:
        observation["revalidations"].append(dict(outcome, observed_at=now_utc()))


def observation(observation_id: str) -> dict | None:
    """Read-only view for diagnostics and tests."""
    found = _OBSERVATIONS.get(observation_id)
    return None if found is None else dict(found)


# ------------------------------------------------------------------ admission
def corporate_admission_reason(evidence: dict, employer_key: str | None = None) -> str | None:
    """None when this A evidence, observed by discovery, may create or refresh a corporate-root entry."""
    from src.enrichment.employer_careers import corporate_roots, excluded_corporate_lead, public_https_url
    from src.enrichment.job_identity import normalize_company_name
    from src.verified_posting_identity import INDEPENDENT_ROOT_SOURCES
    company = evidence.get("company_name") or ""
    key = normalize_company_name(company)
    if not key or evidence.get("company") != key or (employer_key is not None and key != employer_key):
        return "employer_identity_mismatch"
    if evidence.get("root_source") not in INDEPENDENT_ROOT_SOURCES:
        return "root_not_independent"
    if evidence.get("corporate_root") not in corporate_roots(company):
        return "root_not_derived_from_employer"
    if evidence.get("corporate_basis") not in CORPORATE_BASES:
        return "corporate_basis_not_qualified"
    corporate_url = evidence.get("corporate_url") or ""
    if not public_https_url(corporate_url) or excluded_corporate_lead(corporate_url):
        return "corporate_url_not_qualified"
    return None


def recruitment_admission_reason(evidence: dict, employer_key: str | None = None) -> str | None:
    """None when this observed A -> B/C chain may create or refresh a recruitment entry."""
    from src.enrichment.employer_careers import excluded_corporate_lead, public_https_url
    from src.verified_posting_identity import OWNERSHIP_CHAIN_BASIS
    reason = corporate_admission_reason(evidence, employer_key)
    if reason:
        return reason
    if evidence.get("basis") != OWNERSHIP_CHAIN_BASIS:
        return "relationship_basis_not_qualified"
    careers, destination = evidence.get("careers_url") or "", evidence.get("published_destination") or ""
    for link in (careers, destination):
        if not public_https_url(link) or excluded_corporate_lead(link):
            return "published_link_not_qualified"
    if scope_identity(destination) is None:
        return "recruitment_scope_unvalidatable"
    return None


def _chain_json(evidence: dict) -> str:
    hops = [{"kind": kind, "url": evidence.get(field)}
            for kind, field in (("root", "corporate_root"), ("root_final", "corporate_url"),
                                ("organization_page", "organization_page_url"),
                                ("published_link", "careers_url"),
                                ("published_destination", "published_destination"))
            if evidence.get(field)]
    return json.dumps(hops, sort_keys=True)


def _same_relationship_rows(connection, entry: dict) -> list[dict]:
    """Every stored claim on the same disputed relationship by ANOTHER employer (any state)."""
    if entry["relationship_kind"] == KIND_RECRUITMENT:
        return _rows(connection,
                     f"SELECT * FROM {TABLE} WHERE relationship_kind = ? AND scope_provider = ? "
                     f"AND scope_id = ? AND employer_key <> ?",
                     [KIND_RECRUITMENT, entry["scope_provider"], entry["scope_id"], entry["employer_key"]])
    return _rows(connection,
                 f"SELECT * FROM {TABLE} WHERE relationship_kind = ? AND corporate_host = ? AND employer_key <> ?",
                 [KIND_CORPORATE_ROOT, entry["corporate_host"], entry["employer_key"]])


def _relationship_quarantined(connection, entry: dict) -> bool:
    context = authority_context(connection)
    if entry["relationship_kind"] == KIND_RECRUITMENT:
        return (entry["scope_provider"], entry["scope_id"]) in context["quarantined_scopes"]
    return entry["corporate_host"] in context["quarantined_hosts"]


def _quarantine(connection, entry_id: str, now: datetime) -> None:
    _mark(connection, entry_id, CONTRADICTED, QUARANTINE_REASON, now, OUTCOME_CONTRADICTION)


def _decisive_at(row: dict) -> datetime:
    confirmed = _utc(row["confirmed_at"])
    return max(confirmed, _utc(row["status_changed_at"]) or confirmed)


def _upsert(connection, entry: dict, now: datetime) -> str | None:
    """Admit or refresh one relationship. Returns the entry id when it is (re)validated.

    - The disputed relationship stays quarantined for EVERY claimant, including
      the original ones, and expiry or revalidation never lifts it.
    - A claim on a relationship another employer has ever claimed quarantines it.
    - A confirmation must be newer than the last decisive evidence.
    """
    existing = _rows(connection, f"SELECT * FROM {TABLE} WHERE entry_id = ?", [entry["entry_id"]])
    observed = entry["confirmed_at"]
    if existing and _decisive_at(existing[0]) >= observed:
        return None   # stale or duplicate observation: idempotent, never a renewal
    quarantined = _relationship_quarantined(connection, entry)
    others = _same_relationship_rows(connection, entry)
    if quarantined or others:
        for row in others:
            if row.get("status_reason") != QUARANTINE_REASON:
                _quarantine(connection, row["entry_id"], now)
        if existing:
            if existing[0].get("status_reason") != QUARANTINE_REASON:
                _quarantine(connection, entry["entry_id"], now)
            return None
        entry = dict(entry, validity_state=CONTRADICTED, status_reason=QUARANTINE_REASON, status_changed_at=now,
                     last_revalidation_outcome=OUTCOME_CONTRADICTION, last_revalidation_reason=QUARANTINE_REASON,
                     last_revalidation_at=now)
    if existing and existing[0].get("status_reason") == QUARANTINE_REASON:
        return None
    first = existing[0]["first_confirmed_at"] if existing else observed
    entry = dict(entry, first_confirmed_at=first)
    columns = list(entry)
    connection.execute(
        f"INSERT OR REPLACE INTO {TABLE} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [entry[column] for column in columns])
    return None if entry["validity_state"] != VALID else entry["entry_id"]


def _mark(connection, entry_id, state, reason, now, outcome) -> None:
    connection.execute(
        f"UPDATE {TABLE} SET validity_state = ?, status_reason = ?, status_changed_at = ?, "
        f"last_revalidation_outcome = ?, last_revalidation_reason = ?, last_revalidation_at = ? "
        f"WHERE entry_id = ?", [state, reason, now, outcome, reason, now, entry_id])


def _base_entry(evidence: dict, kind: str, scope, observed_at: datetime) -> dict:
    corp_host = corporate_host(evidence.get("corporate_url"))
    return {
        "entry_id": entry_id_for(kind, evidence["company"], corp_host, scope),
        "relationship_kind": kind,
        "employer_key": evidence["company"],
        "employer_display_name": evidence.get("organization_name"),
        "corporate_root": evidence["corporate_root"],
        "corporate_url": evidence["corporate_url"],
        "corporate_host": corp_host,
        "root_source": evidence["root_source"],
        "corporate_basis": evidence["corporate_basis"],
        "organization_page_url": evidence.get("organization_page_url"),
        "relationship_basis": RELATIONSHIP_BASIS if kind == KIND_RECRUITMENT else None,
        "careers_url": evidence.get("careers_url") if kind == KIND_RECRUITMENT else None,
        "published_destination": evidence.get("published_destination") if kind == KIND_RECRUITMENT else None,
        "scope_provider": scope[0] if scope else None,
        "scope_id": scope[1] if scope else None,
        "evidence_chain_json": _chain_json(evidence),
        "policy_version": POLICY_VERSION,
        "confirmed_at": observed_at,       # the ACTUAL observation time, never the persist time
        "last_validated_at": observed_at,
        "expires_at": observed_at + TTL,
        "validity_state": VALID,
        "status_reason": None,
        "status_changed_at": observed_at,
        "last_revalidation_outcome": OUTCOME_CONFIRMED,
        "last_revalidation_reason": None,
        "last_revalidation_at": observed_at,
    }


def _reconcile_aliases(connection, entry_id: str, evidence: dict, observed_at: datetime) -> None:
    """The fresh root confirmation's alias set replaces this source's previous set."""
    current = {}
    for alias in evidence.get("organization_aliases") or []:
        if alias.get("key") and alias["key"] != evidence["company"]:
            current.setdefault(alias["key"], alias)
    for row in _rows(connection, f"SELECT alias_id, alias_key FROM {ALIAS_TABLE} WHERE source_entry_id = ?",
                     [entry_id]):
        if row["alias_key"] not in current:
            # No longer declared by the same organization: stops granting now.
            connection.execute(f"UPDATE {ALIAS_TABLE} SET expires_at = ? WHERE alias_id = ?",
                               [observed_at, row["alias_id"]])
    for alias_key, alias in current.items():
        alias_id = hashlib.sha256(f"{entry_id}|{alias_key}".encode()).hexdigest()
        connection.execute(
            f"INSERT OR REPLACE INTO {ALIAS_TABLE} (alias_id, employer_key, alias_key, alias_display_name, "
            f"evidence_property, source_entry_id, organization_page_url, policy_version, confirmed_at, expires_at) "
            f"VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [alias_id, evidence["company"], alias_key, alias.get("display"), alias["property"], entry_id,
             evidence.get("organization_page_url"), POLICY_VERSION, observed_at, observed_at + TTL])


def persist_observations(observation_ids, *, now: datetime | None = None) -> dict:
    """Persist (once) what each discovery observation actually saw."""
    summary = {"admitted": [], "rejected": [], "contradicted": [], "transient": [], "quarantined": []}
    observations = [(oid, _OBSERVATIONS.pop(oid, None)) for oid in observation_ids or []]
    observations = [(oid, obs) for oid, obs in observations if obs is not None]
    if not any(obs["admissions"] or obs["revalidations"] for _, obs in observations):
        return summary
    from src.database import get_connection
    from src.enrichment import employer_careers
    now = now or now_utc()
    evict = set()
    contradicted_proofs = set()
    with get_connection() as connection:
        ensure_tables(connection)
        connection.execute("BEGIN TRANSACTION")
        try:
            for _, obs in observations:
                employer_key = obs["employer_key"]
                for outcome in obs["revalidations"]:
                    entry_id = outcome.get("entry_id")
                    rows = _rows(connection, f"SELECT * FROM {TABLE} WHERE entry_id = ?", [entry_id])
                    # Only entries this observation actually read, of this employer.
                    if (not rows or rows[0]["employer_key"] != employer_key
                            or entry_id not in obs["snapshot_entry_ids"]
                            or rows[0].get("status_reason") == QUARANTINE_REASON):
                        summary["rejected"].append("revalidation_target_not_observed")
                        continue
                    row = rows[0]
                    observed_at = outcome["observed_at"]
                    if outcome.get("outcome") == OUTCOME_CONTRADICTION:
                        if observed_at < _decisive_at(row):
                            continue
                        _mark(connection, entry_id, CONTRADICTED, outcome.get("reason"),
                              observed_at, OUTCOME_CONTRADICTION)
                        summary["contradicted"].append(entry_id)
                        scope = ((row["scope_provider"], row["scope_id"])
                                 if row["relationship_kind"] == KIND_RECRUITMENT else None)
                        contradicted_proofs.add((employer_key, row["corporate_host"], scope))
                    elif outcome.get("outcome") == OUTCOME_TRANSIENT:
                        last_revalidation = _utc(row["last_revalidation_at"])
                        if last_revalidation and observed_at < last_revalidation:
                            continue
                        connection.execute(
                            f"UPDATE {TABLE} SET last_revalidation_outcome = ?, last_revalidation_reason = ?, "
                            f"last_revalidation_at = ? WHERE entry_id = ?",
                            [OUTCOME_TRANSIENT, outcome.get("reason"), observed_at, entry_id])
                        summary["transient"].append(entry_id)
                for evidence in obs["admissions"]:
                    kind = evidence.get("kind")
                    if kind == KIND_CORPORATE_ROOT:
                        reason, scope = corporate_admission_reason(evidence, employer_key), None
                    elif kind == KIND_RECRUITMENT:
                        reason = recruitment_admission_reason(evidence, employer_key)
                        scope = scope_identity(evidence.get("published_destination"))
                    else:
                        reason, scope = "unknown_relationship_kind", None
                    if reason:
                        summary["rejected"].append(reason)
                        continue
                    entry = _base_entry(evidence, kind, scope, _utc(evidence["observed_at"]))
                    written = _upsert(connection, entry, now)
                    if not written:
                        stored = _rows(connection, f"SELECT status_reason FROM {TABLE} WHERE entry_id = ?",
                                       [entry["entry_id"]])
                        if stored and stored[0]["status_reason"] == QUARANTINE_REASON:
                            summary["quarantined"].append(entry["entry_id"])
                            evict.add(employer_key)
                        else:
                            summary["rejected"].append("stale_or_duplicate_observation")
                        continue
                    summary["admitted"].append(written)
                    if kind == KIND_CORPORATE_ROOT:
                        _reconcile_aliases(connection, written, evidence, _utc(evidence["observed_at"]))
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
    for key in evict:
        # In-process careers proofs may not outlive contradicted or quarantined evidence.
        employer_careers.CAREERS_CACHE.pop(key, None)
    for key, host, scope in contradicted_proofs:
        cached = employer_careers.CAREERS_CACHE.get(key)
        if cached and proof_covers_relationship(cached[1], host, scope):
            employer_careers.CAREERS_CACHE.pop(key, None)
    return summary


def proof_covers_relationship(proof: dict, host: str, scope: tuple | None) -> bool:
    if corporate_host(proof.get("corporate_url")) != host:
        return False
    return scope is None or any(
        scope_identity(proof.get(field)) == scope
        for field in ("careers_url", "published_destination")
    )


def persist_discovery_outcomes(job: dict, *, now: datetime | None = None) -> dict:
    """Persist this job's discovery observations. Job-dict admission lists are ignored."""
    return persist_observations(job.get("employer_registry_observations") or [], now=now)


def registry_proof(entry: dict) -> dict:
    """Discovery proof derived from an authoritative recruitment entry (never cached)."""
    from src.verified_posting_identity import REGISTRY_BASIS
    return {
        "company": entry["employer_key"], "corporate_root": entry["corporate_root"],
        "corporate_url": entry["corporate_url"], "root_source": entry["root_source"],
        "careers_url": entry["careers_url"], "published_destination": entry["published_destination"],
        "basis": REGISTRY_BASIS, "registry_entry_id": entry["entry_id"],
        "registry_scope": [entry["scope_provider"], entry["scope_id"]],
        "registry_expires_at": _utc(entry["expires_at"]).isoformat(),
        "registry_policy_version": entry["policy_version"],
    }
