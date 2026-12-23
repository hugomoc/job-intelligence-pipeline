"""Process-local P5 posting-group membership for automatic enrichment dispatch checks.

The posting association graph (``posting_associations``) is a pure function of each record's
association inputs: ``raw_jobs`` (record key, source, native ID, apply URL), the five
``job_enrichment_attempts`` fields read by ``posting_association_scope`` and the two read by
``matched_posting_scope`` (status and matched URL; P11) and the four evidence fields read by
``excluded_observations`` (P11 revisions 3.1 and 3.2). Rebuilding the SQL view runs
three Python identity functions over every record, which made each dispatch check cost about a second.

This cache keeps the identity-function outputs per record, keyed by that record's exact input tuple,
and the derived graph (contested source keys, local keys, group scopes and P5 status groups). Every
check first compares a SQL fingerprint of all current inputs, so a committed write by any writer or
process that can change membership (new verified identity, offline verified-description reuse, identity
corrections, inserted or deleted records) is seen before the next check. Only records whose inputs
changed are recomputed. Application status is never cached: the caller evaluates the existing
effective-status SQL over the current group members on every check.
"""

from __future__ import annotations

import threading
from collections import defaultdict

from src.posting_association import (
    EVIDENCE_FIELDS, excluded_observations, matched_posting_scope, posting_association_scope, posting_scope,
)
from src.repositories.recommendation_repository import association_source_identity, exact_posting_identity

# Column order of the posting_associations view.
ASSOCIATION_COLUMNS = ("record_key", "canonical_key", "source_key", "local_key", "sharing_scope",
                       "conflicting_posting_identity", "canonical_join_safe")

_INPUT_RELATION = "FROM raw_jobs r LEFT JOIN job_enrichment_attempts e USING(record_key)"
_INPUT_SQL = ("SELECT r.record_key, r.source, r.source_job_id, r.apply_url, e.verified_posting_key, "
              "e.official_job_url, e.verified_posting_key_source, e.verified_posting_key_trust, "
              "e.official_url_status, e.final_url, r.company_name, e.official_resolved_company, "
              "r.location, e.official_resolved_location " + _INPUT_RELATION)
# Order-independent digest of every association input (NULL and '' hash differently).
_FINGERPRINT_SQL = """
    SELECT count(*), coalesce(sum(h), 0)::HUGEINT, coalesce(bit_xor(h), 0) FROM (
        SELECT hash(struct_pack(k := r.record_key, s := r.source, i := r.source_job_id, u := r.apply_url,
                                vk := e.verified_posting_key, ou := e.official_job_url,
                                vs := e.verified_posting_key_source, vt := e.verified_posting_key_trust,
                                st := e.official_url_status, fu := e.final_url,
                                c := r.company_name, rc := e.official_resolved_company,
                                l := r.location, rl := e.official_resolved_location)) AS h
        {relation})
""".format(relation=_INPUT_RELATION)


def association_input_fingerprint(connection):
    return tuple(connection.execute(_FINGERPRINT_SQL).fetchone())


class PostingMembership:
    """Cached association rows and P5 status-group membership, revalidated on every use."""

    def __init__(self):
        self._lock = threading.Lock()
        self.reset()

    def reset(self):
        self.fingerprint = None
        self._outputs = {}        # record_key -> (input tuple, canonical_key, source_key, scoped identity,
                                  #                matched-only scope)
        self._rows = {}           # record_key -> posting_associations row (ASSOCIATION_COLUMNS order)
        self._group_of = {}       # record_key -> application_status_group
        self._members = {}        # application_status_group -> record keys
        self.stats = {"full_builds": 0, "refreshes": 0, "recomputed_records": 0, "reused_checks": 0}

    def members(self, connection, record_key):
        """Association rows of every member of record_key's P5 status group, current for this snapshot.

        Returns [] when the record does not exist. The connection should hold one read snapshot
        (a transaction) across this call and the caller's status read.
        """
        return self.group_members(connection, [record_key])

    def group_members(self, connection, record_keys):
        """Association rows of every member of the records' P5 status groups, each member once."""
        with self._lock:
            fingerprint = association_input_fingerprint(connection)
            if fingerprint != self.fingerprint:
                self._refresh(connection)
                self.fingerprint = fingerprint
            else:
                self.stats["reused_checks"] += 1
            groups = dict.fromkeys(self._group_of[key] for key in record_keys if key in self._group_of)
            return [self._rows[key] for group in groups for key in self._members[group]]

    def association_rows(self):
        return list(self._rows.values())

    def _refresh(self, connection):
        previous, outputs, recomputed = self._outputs, {}, 0
        for row in connection.execute(_INPUT_SQL).fetchall():
            record_key, source, source_job_id, apply_url = row[:4]
            cached = previous.get(record_key)
            if cached is not None and cached[0] == row:
                outputs[record_key] = cached
                continue
            # Same pure functions, arguments and NULL handling as the posting_associations view.
            verified = posting_association_scope(*row[4:9])
            outputs[record_key] = (
                row,
                exact_posting_identity(source, source_job_id, apply_url, record_key),
                association_source_identity(source, source_job_id, apply_url, record_key),
                posting_scope(verified, matched_posting_scope(row[8], row[9])) or None,     # NULLIF(..., '')
                not verified,
            )
            recomputed += 1
        self.stats["full_builds" if not previous else "refreshes"] += 1
        self.stats["recomputed_records"] += recomputed
        self._outputs = outputs
        self._build_graph()

    def _build_graph(self):
        """The posting_associations and effective-status group rules, applied to cached outputs."""
        scopes = defaultdict(set)
        for _, _, source_key, scoped, _ in self._outputs.values():
            if scoped is not None:
                scopes[source_key].add(scoped)
        contested = {source_key for source_key, values in scopes.items() if len(values) > 1}
        withheld, isolated = self._excluded(contested)
        local, local_keys_by_canonical, group_scope = {}, defaultdict(set), {}
        for record_key, (_, canonical_key, source_key, scoped, _) in self._outputs.items():
            is_contested = source_key in contested
            local_key = "record:" + record_key if is_contested or record_key in isolated else source_key
            sharing_scope = None if is_contested or record_key in withheld else scoped
            local[record_key] = (canonical_key, source_key, local_key, sharing_scope, is_contested)
            local_keys_by_canonical[canonical_key].add(local_key)
            if sharing_scope is not None:
                current = group_scope.get(local_key)
                group_scope[local_key] = sharing_scope if current is None else max(current, sharing_scope)
        rows, group_of, members = {}, {}, defaultdict(list)
        for record_key, (canonical_key, source_key, local_key, sharing_scope, is_contested) in local.items():
            rows[record_key] = (record_key, canonical_key, source_key, local_key, sharing_scope, is_contested,
                                len(local_keys_by_canonical[canonical_key]) == 1)
            scope = group_scope.get(local_key)
            group = "exact:" + local_key if scope is None else "scoped:" + scope
            group_of[record_key] = group
            members[group].append(record_key)
        self._rows, self._group_of, self._members = rows, group_of, dict(members)

    def _excluded(self, contested):
        """The view's evidence rule: (withheld, isolated) record keys (excluded_observations)."""
        by_scope, scope_of_source = defaultdict(list), {}
        for record_key, (row, _, source_key, scoped, matched) in self._outputs.items():
            if scoped is not None and source_key not in contested:
                by_scope[scoped].append(dict(record_key=record_key, source_key=source_key, matched=matched,
                                             **dict(zip(EVIDENCE_FIELDS, row[10:14]))))
                scope_of_source[source_key] = scoped
        repeats = defaultdict(list)
        for record_key, (row, _, source_key, scoped, _) in self._outputs.items():
            if scoped is None and source_key in scope_of_source:
                repeats[scope_of_source[source_key]].append(dict(
                    record_key=record_key, source_key=source_key, matched=False, repeat=True,
                    company_name=row[10], official_resolved_company=None,
                    location=row[12], official_resolved_location=None))
        withheld, isolated = set(), set()
        for scope, members in by_scope.items():
            if len(members) > 1 and any(member["matched"] for member in members):
                scope_withheld, scope_isolated = excluded_observations(members + repeats[scope])
                withheld |= scope_withheld
                isolated |= scope_isolated
        return withheld, isolated
