"""CLI and helpers for enriching incomplete job descriptions.

Ingested email alerts often contain thin descriptions. This module tries to
fetch better public descriptions from the apply URL and records every attempt
so failed/blocked pages can be retried intentionally.
"""

from __future__ import annotations

from src.ai.resume_matcher import MATCHER_PROMPT_VERSION
from src import job_groups
from src import run_journal, run_journal_steps   # readable run logs (J-07), reporting only
from src.job_title_filter import classify_job_title
from src.description_attachment import USER_PASTED_RETAINED

import argparse
import os
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any


from src.database import (
    fetch_rows,
    get_connection,
    initialize_database,
    table_exists as main_table_exists,
)
from src.description_quality import assess_description_quality
from src.enrichment.capacity import is_lensa, lensa_slot_cap
from src.enrichment.job_description import (
    JobDescriptionResult,
    count_words,
    create_http_client,
    fetch_job_description,
    location_to_save,
    is_unsafe_linkedin_posting_redirect,
)
from src.enrichment.host_pauses import RateLimitGuard, WorkDeadline, guard_of, host_of
from src.enrichment.rate_limit_cooldown import RATE_LIMIT_DEFERRED
from src.enrichment.job_identity import (
    JobIdentityValidation,
    conflicting_requisitions,
    geographic_compatibility,
    location_compatibility,
    normalize_company_name,
    validate_job_identity,
)
from src.enrichment.staffing_agencies import is_staffing_agency
from src.enrichment.official_job_resolver import (
    ATS_STAGE,
    DIRECT_STAGE,
    GENUINE_SEARCH_OUTCOMES,
    OFFICIAL_RESOLUTION_BUDGET_SECONDS,
    SEARCH_STAGE,
    OFFICIAL_AMBIGUOUS,
    OFFICIAL_BLOCKED,
    OFFICIAL_ERROR,
    OFFICIAL_FOUND_VERIFIED,
    OFFICIAL_MATCHED_UNVERIFIED,
    OFFICIAL_NOT_FOUND,
    OFFICIAL_SEARCH_DEFERRED,
    OFFICIAL_INSUFFICIENT_IDENTITY,
    OfficialJobResolutionResult,
    TIME_BUDGET_DEFERRAL,
    GUESSED_BOARD_OWED,
    guessed_board_owed,
    with_guessed_board_owed,
    incomplete_description,
    public_search_concluded,
    paid_search_budget_deferral,
    paid_search_due,
    paid_search_pending,
    fetch_candidate_description,
    ats_type_for_url,
    looks_like_individual_posting_url,
    OfficialJobCandidate,
    is_aggregator_job,
    resolve_official_job,
    should_attempt_official_resolution,
)
from src.enrichment.public_search import available_providers as public_search_providers
from src.enrichment.retrieval_policy import (
    POLICY_SKIPPED, observed_alert_gate, protected_alert_gate, redact_protected_url, redact_protected_urls_in_text,
    with_alert_gate,
)
from src.enrichment_dispatch_membership import ASSOCIATION_COLUMNS, PostingMembership
from src.job_title_filter import EXCLUDED_TITLE_SQL_REGEX
from src.repositories.recommendation_repository import (
    _register_effective_application_status,
    _register_posting_associations,
    _source_url_locations,
    apply_admission_gate,
    calculate_enrichment_priority,
    description_has_quality_signals,
    description_state,
    extract_embedded_destination_url,
    register_exact_posting_identity_function,
)
from src.verified_posting_identity import (
    OwnershipEvidenceError,
    ats_company_agrees,
    VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP,
    VERIFIED_KEY_SOURCE_ACCEPTED_DIRECT_CANDIDATE,
    VERIFIED_KEY_SOURCE_DIRECT_ATS_SOURCE,
    VERIFIED_KEY_SOURCE_EMBEDDED_OFFICIAL_DESTINATION,
    VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED,
    VERIFIED_KEY_SOURCE_SOURCE_REDIRECT_VERIFIED,
    VERIFIED_KEY_SOURCE_VERIFIED_REUSE,
    VERIFIED_KEY_TRUST_TRUSTED,
    candidate_duplicate_fingerprint,
    description_hash,
    is_ats_hosted_posting,
    is_known_official_or_ats_url,
    ownership_chain_supports,
    same_specific_posting,
    verified_key_metadata_is_trusted,
    verified_posting_key_from_url,
    url_requisition_ids,
)


FAILED_STATUSES = {
    "blocked",
    "fetch_error",
    "invalid_url",
    "no_description",
    "not_improved",
    "resolution_rejected",
}
RETRYABLE_DESCRIPTION_STATUSES = FAILED_STATUSES | {POLICY_SKIPPED}

AGGREGATOR_SOURCES_REQUIRING_IDENTITY = {
    "glassdoor",
    "lensa",
    "jobleads",
}

DIRECT_OFFICIAL_SOURCES = {
    "ashby",
    "greenhouse",
    "icims",
    "lever",
    "smartrecruiters",
    "workday",
}

KNOWN_CANDIDATE_MATCH_VERIFIED = "MATCH_VERIFIED"
KNOWN_CANDIDATE_DIFFERENT_VERIFIED_POSTING = "DIFFERENT_VERIFIED_POSTING"
KNOWN_CANDIDATE_UNVERIFIED = "UNVERIFIED"
KNOWN_CANDIDATE_AMBIGUOUS = "AMBIGUOUS"
KNOWN_CANDIDATE_NO_CANDIDATE = "NO_CANDIDATE"

OFFICIAL_RETRY_COOLDOWN_DAYS = 7
OFFICIAL_RETRY_STATUSES = {
    OFFICIAL_INSUFFICIENT_IDENTITY,
    OFFICIAL_SEARCH_DEFERRED,
    OFFICIAL_AMBIGUOUS,
    OFFICIAL_BLOCKED,
    OFFICIAL_ERROR,
    OFFICIAL_NOT_FOUND,
    # P1c-1: ownership-unverified matches revisit ownership only after the SAME
    # existing cooldown; there is no immediate ownership retry loop.
    OFFICIAL_MATCHED_UNVERIFIED,
}
DEFAULT_ENRICHMENT_LIMIT = 25
# P1c-1: explicitly unverified description provenance, ranked below every
# independently verified official source (it is not in any verified rank set).
DESCRIPTION_SOURCE_MATCHED_UNVERIFIED = "matched_unverified_ats"
ENRICHMENT_DIAGNOSTIC_QUEUE_LIMIT = 10_000


@dataclass(frozen=True)
class EnrichmentProcessingResult:
    result: JobDescriptionResult
    stored_status: str
    stored_error: str | None
    identity_validation: JobIdentityValidation | None
    official_resolution: OfficialJobResolutionResult | None
    updated: bool
    pending_description: JobDescriptionResult | None = None
    pending_description_trusted: bool = False


def verified_official_description(official_resolution, identity_validation) -> bool:
    """Existing trusted verification: FOUND_VERIFIED with accepted fetched identity.

    Only such a description may supersede a user-pasted description; the
    caller still requires FULL_JD quality before replacing it.
    """
    return bool(official_resolution is not None
                and official_resolution.status == OFFICIAL_FOUND_VERIFIED
                and identity_validation is not None and identity_validation.accepted)


def description_update_covered(update, official_resolution) -> bool:
    """The validated FOUND_VERIFIED resolution covers THIS fetched posting and text.

    The update must be the resolution's own fetched result: same specific
    posting (key and tenant scope) as the verified official URL, and the same
    description. A separately staged description never inherits verification.
    """
    fetched = getattr(official_resolution, "description_result", None)
    return bool(update is not None and fetched is not None
                and official_resolution.status == OFFICIAL_FOUND_VERIFIED
                and official_resolution.official_job_url and update.final_url
                and same_specific_posting(update.final_url, official_resolution.official_job_url)
                and fetched.final_url and same_specific_posting(fetched.final_url, update.final_url)
                and fetched.description == update.description)


def validate_description_update(job, update, official_resolution, identity_validation,
                                requested_trusted: bool) -> bool:
    """Validate an automated description write on its OWN evidence.

    Returns the effective trusted-official privilege (may replace an active
    user paste) or raises ValueError. Shared by deferred saves and immediate
    writes. Manual pastes do not pass through here.
    - Covered by the validated verification: trusted only if requested and the
      verification itself is trusted (verified_official_description).
    - Otherwise ordinary rules: accepted identity of this fetched page and, for
      an ATS-hosted page, exact ATS-reported company. Never trusted.
    - A copy on Built In, Dice or another public page: its own stricter rules (readable_copies). Never trusted.
    """
    from src.enrichment import readable_copies
    if readable_copies.is_copy(update):
        if reason := readable_copies.rejection(job, update):
            raise ValueError(f"The copy is not this job: {reason}")
        return False
    from src.enrichment import named_website
    if named_website.covers(official_resolution, update):
        # The matched posting's own text, by the same checks as its link (J-22). Never trusted.
        if reason := named_website.rejection(job, update, official_resolution.named_website):
            raise ValueError("The description is not this job on the website that JobRight names: " + reason)
        return False
    if description_update_covered(update, official_resolution):
        return bool(requested_trusted
                    and verified_official_description(official_resolution, identity_validation))
    from src.enrichment import short_company_names, workday_names
    linked = getattr(official_resolution, "linked_board", None)      # J-29, checked again on this page
    if is_ats_hosted_posting(update.final_url) and not (
            registry_company_agrees(job, update) or short_company_names.agrees(job, update, linked)):
        # Every unverified recovery path (direct ATS source, embedded
        # destination, aggregator/known-candidate redirect, search) must carry
        # the ATS-reported company in exact agreement before a description is kept.
        raise ValueError("An ownership-unverified ATS description requires exact agreement "
                         "with the ATS-reported company")
    if update.status == "enriched" and not short_company_names.accept(job, update, workday_names.accept(
            job, update, validate_enrichment_identity(job, update)), linked).accepted:
        raise ValueError("A description that is not covered by a verification requires its own "
                         "accepted identity")
    return False


@dataclass(frozen=True)
class EnrichmentSaveOutcome:
    status: str
    description_updated: bool
    newly_recovered_complete: bool
    newly_verified: bool
    # Committed transition INTO the matched-but-ownership-unverified status.
    newly_matched: bool = False
    pending_search_retained: bool = False


@dataclass(frozen=True)
class EnrichmentBatchSummary:
    jobs_selected: int
    jobs_processed: int
    descriptions_updated: int
    totals: dict[str, int]
    stopped_for_time_budget: bool
    elapsed_seconds: float
    log_lines: tuple[str, ...]
    persistence_error: int = 0
    source_outcomes: dict[str, dict[str, int]] = field(default_factory=dict)
    processed_record_keys: tuple[str, ...] = ()
    # P16: deferrals are not failures; each job lands in exactly one bucket.
    accounting: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class KnownCandidateVerification:
    state: str
    verified_key: str | None = None
    official_resolution: OfficialJobResolutionResult | None = None


def initialize_enrichment_tables() -> None:
    """Add enrichment metadata tables/columns without changing raw job shape."""
    initialize_database()

    with get_connection() as connection:
        connection.execute(
            """
            ALTER TABLE raw_jobs
            ADD COLUMN IF NOT EXISTS
                description_updated_at TIMESTAMPTZ
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS
                job_enrichment_attempts (
                    record_key VARCHAR PRIMARY KEY,
                    source VARCHAR NOT NULL,

                    requested_url VARCHAR NOT NULL,
                    final_url VARCHAR,

                    status VARCHAR NOT NULL,
                    http_status INTEGER,
                    extraction_method VARCHAR,

                    description_word_count INTEGER
                        NOT NULL,
                    error_message VARCHAR,

                    attempt_count INTEGER
                        NOT NULL DEFAULT 1,

                    last_attempted_at TIMESTAMPTZ
                        DEFAULT CURRENT_TIMESTAMP
                )
            """
        )

        for statement in (
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS resolved_candidate_title VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS resolved_candidate_company VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS resolved_candidate_location VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS identity_confidence DOUBLE
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS title_similarity DOUBLE
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS company_similarity DOUBLE
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS identity_validation_reason VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_job_url VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_url_status VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_url_source VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_url_resolved_at TIMESTAMPTZ
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_url_confidence DOUBLE
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_url_validation_reason VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_resolved_title VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_resolved_company VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_resolved_location VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS verified_posting_key VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS verified_posting_key_source VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS verified_posting_key_verified_at TIMESTAMPTZ
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS verified_posting_key_confidence DOUBLE
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS verified_posting_key_trust VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS description_hash VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS description_source VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS posting_status VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS matched_prior_record_key VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS matched_prior_source VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS reused_description BOOLEAN
            """,
            # P1c-2: durable link from an ownership-grade verification to the
            # registry entry that authorized it (required for ownership transfer).
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS ownership_registry_entry_id VARCHAR
            """,
        ):
            connection.execute(statement)
        # P1c-2: persistent employer ownership registry (additive, idempotent).
        from src.employer_ownership_registry import ensure_tables as ensure_registry_tables
        ensure_registry_tables(connection)
        ensure_pending_paid_search_table(connection)


# P16 (approved schema addition): paid-search work deferred by an exhausted
# budget. Scheduling state only; official, identity and ownership evidence stay
# in job_enrichment_attempts and are never written by a deferral.
PENDING_PAID_SEARCH_DDL = """
CREATE TABLE IF NOT EXISTS pending_paid_search (
    record_key VARCHAR PRIMARY KEY,
    pending_since TIMESTAMPTZ NOT NULL,
    last_deferred_at TIMESTAMPTZ NOT NULL,
    deferral_count INTEGER NOT NULL DEFAULT 1,
    employer_ats_completed_at TIMESTAMPTZ,
    source_completed_at TIMESTAMPTZ
)
"""
PENDING_PAID_SEARCH_FIELDS = (
    "pending_paid_search_since", "pending_paid_search_last_deferred_at", "pending_paid_search_deferral_count",
    "pending_employer_ats_completed_at", "pending_source_completed_at",
)


def ensure_pending_paid_search_table(connection) -> None:
    connection.execute(PENDING_PAID_SEARCH_DDL)


def pending_paid_search_table_exists(connection) -> bool:
    return main_table_exists(connection, "pending_paid_search")


def _annotate_pending_paid_search(connection, jobs) -> None:
    """Read-only: a missing table (older database, read-only replay) means none pending."""
    if not jobs or not pending_paid_search_table_exists(connection):
        return
    pending = {row[0]: row[1:] for row in connection.execute(
        "SELECT record_key, pending_since, last_deferred_at, deferral_count, employer_ats_completed_at,"
        " source_completed_at FROM pending_paid_search").fetchall()}
    for job in jobs:
        values = pending.get(job.get("record_key"))
        if values is not None:
            job.update(zip(PENDING_PAID_SEARCH_FIELDS, values))


def requires_identity_validation(
    job: dict[str, Any],
    result: JobDescriptionResult,
) -> bool:
    source = str(job.get("source") or "").casefold()
    final_url = str(result.final_url or "").casefold()

    return (
        source in AGGREGATOR_SOURCES_REQUIRING_IDENTITY
        or source == "linkedin"
        or "jobleads.com" in final_url
        or "lensa.com" in final_url
    )


def trusted_original_identity_key(job):
    """Never bootstrap missing-company proof from an old title-only acceptance."""
    direct = direct_source_url_verified_key(job)
    if direct:
        return direct
    if not stored_verified_key_is_trusted(job):
        return None
    source = str(job.get("verified_posting_key_source") or "")
    independently_bound_sources = {
        "direct_ats_source", "source_redirect_verified", "embedded_official_destination",
        "explicit_requisition_id",
    }
    if source not in independently_bound_sources and not job.get("official_resolved_company"):
        return None
    return authoritative_verified_key_for_job(job) or None


def authoritative_key_url(job, key):
    """The record's own URL that carries ``key`` (needed for its tenant scope)."""
    key = str(key or "").strip()
    if not key:
        return ""
    apply_url = str(job.get("apply_url") or "").strip()
    urls = []
    if official_status_value(job) == OFFICIAL_FOUND_VERIFIED:
        urls.append(job.get("official_job_url"))
    if (stored_candidate_identity_accepted(job)
            and official_status_value(job) != OFFICIAL_MATCHED_UNVERIFIED):
        urls.append(job.get("resolved_candidate_url"))
    urls += [extract_embedded_destination_url(apply_url), apply_url]
    for url in urls:
        url = str(url or "").strip()
        if url and verified_posting_key_from_url(url) == key:
            return url
    return ""


def scoped_original_identity_key(job, url):
    """Original-key evidence, only where it names this same specific posting.

    Stored keys carry no tenant: ``icims:5774`` on another iCIMS host, or
    ``greenhouse:101`` on another board, is a different posting.
    """
    original = trusted_original_identity_key(job)
    if not original or original != verified_posting_key_from_url(url):
        return original
    origin = authoritative_key_url(job, original)
    return original if origin and same_specific_posting(origin, url) else None


def trusted_identity_proof(job, result):
    """Compare an independent original identity with the fetched posting key."""
    return dict(trusted_original_posting_key=scoped_original_identity_key(job, result.final_url),
                resolved_posting_key=verified_posting_key_from_url(result.final_url) or None)


def ownership_record_supports(record, job, url):
    """A stored ownership-grade verification that may TRANSFER ownership to ``job`` now."""
    return ownership_record_entry(record, job, url) is not None


def ownership_record_entry(record, job, url, *, connection=None):
    """Registry entry id backing an ownership transfer from a persisted record, else None.

    The record must be an ownership-grade verification of this employer's same
    specific posting AND carry a durable link to a registry entry that is
    authoritative NOW (valid, current policy, unexpired, not quarantined, root
    not contradicted) for this employer and the posting's exact scope. A label,
    status or timestamp alone never transfers ownership: unlinked records (for
    example P1c-1 chain verifications) keep their own verification only.
    """
    record = record or {}
    key = ownership_grade_verified_key(record)
    expected = normalize_company_name(job.get("company_name"))
    # The record's employer is the company its verification resolved; its own
    # alert name is used only when no resolved company was stored.
    employer = normalize_company_name(record.get("official_resolved_company") or record.get("company_name") or "")
    if not (key and key == verified_posting_key_from_url(url)
            and expected and employer == expected
            and same_specific_posting(str(record.get("official_job_url") or ""), url)):
        return None
    from src import employer_ownership_registry as registry
    entry = registry.authoritative_entry(record.get("ownership_registry_entry_id"), connection=connection)
    if not (entry and entry.get("relationship_kind") == registry.KIND_RECRUITMENT
            and entry.get("employer_key") == expected and registry.recruitment_entry_covers(entry, url)):
        return None
    return entry["entry_id"]


OWNERSHIP_LINK_COLUMN = "ownership_registry_entry_id"


def _ownership_link_column_present(connection) -> bool:
    return bool(connection.execute(
        "SELECT count(*) FROM information_schema.columns WHERE table_name = 'job_enrichment_attempts' "
        "AND column_name = ?", [OWNERSHIP_LINK_COLUMN]).fetchone()[0])


def _ensure_ownership_link_column(connection) -> None:
    """Additive and idempotent: databases created before P1c-2 gain the column on first save."""
    connection.execute(f"ALTER TABLE job_enrichment_attempts ADD COLUMN IF NOT EXISTS {OWNERSHIP_LINK_COLUMN} VARCHAR")


def load_ownership_record(record_key, *, connection=None):
    """Read the persisted record itself; caller-supplied dictionaries are not evidence."""
    if not record_key:
        return None
    from contextlib import nullcontext
    with (get_connection() if connection is None else nullcontext(connection)) as connection:
        # Databases without the link column have no linked verifications.
        link = ("attempts." + OWNERSHIP_LINK_COLUMN if _ownership_link_column_present(connection)
                else "NULL AS " + OWNERSHIP_LINK_COLUMN)
        present = {row[0] for row in connection.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_name IN ('raw_jobs', 'job_enrichment_attempts')").fetchall()}
        if present != {"raw_jobs", "job_enrichment_attempts"}:
            return None   # no persisted record can exist (fresh or partial schema)
        cursor = connection.execute(
            f"""
            SELECT jobs.company_name, attempts.verified_posting_key, attempts.official_job_url,
                   attempts.official_url_status, attempts.official_resolved_company,
                   attempts.verified_posting_key_source, attempts.verified_posting_key_trust,
                   {link},
                   attempts.verified_posting_key_verified_at, attempts.verified_posting_key_confidence,
                   attempts.official_url_source, attempts.official_resolved_title,
                   attempts.official_url_validation_reason
            FROM raw_jobs AS jobs
            INNER JOIN job_enrichment_attempts AS attempts ON jobs.record_key = attempts.record_key
            WHERE attempts.record_key = ?
            """,
            [str(record_key)],
        )
        names = [column[0] for column in cursor.description]
        values = cursor.fetchone()
    return dict(zip(names, values)) if values else None


def persisted_same_posting_verification(record, url):
    """``record`` (as persisted) is a trusted FOUND_VERIFIED of this same specific posting."""
    record = record or {}
    stored_url = str(record.get("official_job_url") or "").strip()
    key = str(record.get("verified_posting_key") or "").strip()
    return bool(official_status_value(record) == OFFICIAL_FOUND_VERIFIED
                and stored_url and key and stored_verified_key_is_trusted(record)
                and key == verified_posting_key_from_url(url)
                and verified_posting_key_from_url(stored_url) == key
                and same_specific_posting(stored_url, url))


def prior_persisted_verification(job, url, *, connection=None):
    """The record's own persisted verification of this same posting, else None.

    Read from the database: verification fields in the caller's job dictionary
    (possibly stale or fabricated) never establish or preserve a verification.
    """
    record = load_ownership_record(job.get("record_key"), connection=connection)
    return record if persisted_same_posting_verification(record, url) else None


def ownership_validated_for_save(job, resolution):
    """True only when ownership_registry_entry_for_save finds current registry authority."""
    return ownership_registry_entry_for_save(job, resolution) is not None


def registry_derived_proof(proof) -> bool:
    from src.verified_posting_identity import REGISTRY_BASIS
    proof = proof or {}
    return proof.get("basis") == REGISTRY_BASIS or any(
        field in proof for field in ("registry_entry_id", "registry_scope",
                                     "registry_expires_at", "registry_policy_version"))


def verification_requires_registry(job, resolution) -> bool:
    """Require authority for ATS verification and registry-dependent claims on any host."""
    if resolution is None or resolution.status != OFFICIAL_FOUND_VERIFIED:
        return False
    proof = resolution.employer_provenance or job.get("employer_careers_provenance")
    return (is_ats_hosted_posting(resolution.official_job_url)
            or getattr(resolution, "ownership_attestation", None) in {"registry", "persisted_record"}
            or registry_derived_proof(proof))


def ownership_registry_entry_for_save(job, resolution, *, connection=None):
    """The authoritative registry entry backing an ownership claim at save time, else None.

    Every ownership-grade save requires a CURRENT persisted registry entry
    (valid, current policy, unexpired, not quarantined, root not contradicted)
    for this employer and the posting's exact recruitment scope:

    - fresh chain (in-process A -> B/C): its relationship must have been
      admitted by discovery (persisted before this save);
    - registry claim: the referenced entry itself;
    - persisted record: the entry the record is durably linked to.

    The evidence BASIS decides the requirement; an attestation label cannot
    swap the rules (a registry proof labelled 'chain' is still validated
    against the stored entry). Caller-supplied ids, scopes, expiries and
    labels are never authority.
    """
    from src import employer_ownership_registry as registry
    if resolution is None or resolution.status != OFFICIAL_FOUND_VERIFIED or not resolution.official_job_url:
        return None
    url = resolution.official_job_url
    company = job.get("company_name")
    attestation = getattr(resolution, "ownership_attestation", None)
    proof = resolution.employer_provenance or {}
    if attestation == "registry" or registry_derived_proof(proof or job.get("employer_careers_provenance")):
        entry = registry.authoritative_entry(proof.get("registry_entry_id"), connection=connection)
    elif attestation == "persisted_record":
        owner = load_ownership_record(getattr(resolution, "ownership_record_key", None), connection=connection)
        return ownership_record_entry(owner, job, url, connection=connection)
    elif attestation and ownership_chain_supports(proof, url, company):
        entry = registry.authoritative_entry(registry.recruitment_entry_id(
            normalize_company_name(company), proof.get("corporate_url"), url), connection=connection)
    else:
        return None
    return entry["entry_id"] if registry_entry_supports(entry, proof, url, company) else None


def registry_entry_supports(entry, proof, url, company) -> bool:
    """The PERSISTED registry entry authorizes this employer's ownership of this exact posting.

    Authoritative (valid, current policy, unexpired), a recruitment relationship
    of this exact employer from an independent root derived from its name,
    covering the posting's exact recruitment scope, and the claim was attached to
    this same specific posting. Posting identity is still checked separately.
    """
    from src import employer_ownership_registry as registry
    from src.enrichment.employer_careers import corporate_roots
    from src.verified_posting_identity import INDEPENDENT_ROOT_SOURCES
    posting = str((proof or {}).get("posting_url") or "")
    return bool(entry and registry.is_authoritative(entry)
                and entry.get("relationship_kind") == registry.KIND_RECRUITMENT
                and entry.get("employer_key") == normalize_company_name(company)
                and entry.get("root_source") in INDEPENDENT_ROOT_SOURCES
                and entry.get("corporate_root") in corporate_roots(company)
                and registry.recruitment_entry_covers(entry, url)
                and posting and same_specific_posting(posting, url))


def reconcile_resolution_with_registry(job, resolution):
    """Enforce current authority on a selected registry-dependent FOUND_VERIFIED.

    Selection used structural claims and a snapshot. After discovery's
    observations are persisted, ownership must still be backed by a current
    registry entry (fresh chains must have been admitted; quarantined or
    contradicted relationships grant nothing). Otherwise the result becomes a
    matched-but-unverified posting when every matched-posting requirement holds
    (posting identity, tenant scope, exact or alias company), else nothing.
    """
    if not verification_requires_registry(job, resolution):
        return resolution
    proof = resolution.employer_provenance or job.get("employer_careers_provenance")
    if not getattr(resolution, "ownership_attestation", None) and not registry_derived_proof(proof):
        return resolution
    if (ownership_validated_for_save(job, resolution)
            or (persisted_same_posting_verification(job, resolution.official_job_url)
                and prior_persisted_verification(job, resolution.official_job_url))):
        return resolution
    from dataclasses import replace as _with
    reason = "; employer ownership not backed by current registry evidence"
    job.setdefault("employer_discovery_trace", []).append(
        dict(url=resolution.official_job_url, reason="ownership_registry_authority_unavailable"))
    matched = _with(resolution, status=OFFICIAL_MATCHED_UNVERIFIED, official_job_url=None,
                    ownership_attestation=None, employer_provenance=None,
                    official_url_validation_reason=str(resolution.official_url_validation_reason or "") + reason)
    fetched = resolution.description_result
    if fetched is not None:
        try:
            _validate_matched_posting_for_save(job, fetched, resolution.identity_validation, matched)
            return matched
        except ValueError:
            pass
    return _with(matched, status=OFFICIAL_NOT_FOUND, description_result=None)


def registry_alias_keys(job, resolved_company) -> set[str]:
    """Authoritative aliases of the job's employer, re-read from the registry, only
    when the resolved company is not already an exact match (no read otherwise)."""
    expected = normalize_company_name(job.get("company_name"))
    reported = normalize_company_name(resolved_company or "")
    if not expected or not reported or expected == reported:
        return set()
    from src import employer_ownership_registry as registry
    return registry.authoritative_aliases(expected)


def registry_company_agrees(job, result) -> bool:
    """Exact ATS-reported company, or an alias independently established for this
    employer and read from the registry itself (never from the caller), or a Workday
    posting that states a legal or internal name of the alert's company (J-03, matched only)."""
    from src.enrichment import workday_names
    if ats_company_agrees(job.get("company_name"), result) or workday_names.agrees(job, result):
        return True
    from src import employer_ownership_registry as registry
    aliases = registry.authoritative_aliases(normalize_company_name(job.get("company_name")))
    return bool(aliases) and ats_company_agrees(job.get("company_name"), result, aliases)


def is_resolved_posting_url(url: str | None) -> bool:
    """An ATS-hosted or known official posting, not a job board or aggregator page."""
    from src.verified_posting_identity import is_ats_hosted_posting
    return bool(url) and (is_ats_hosted_posting(url) or is_known_official_or_ats_url(url))


def validate_enrichment_identity(
    job: dict[str, Any],
    result: JobDescriptionResult,
) -> JobIdentityValidation:
    # Defensive second boundary: even if an alternate extraction path
    # produces a long page, an expired/search redirect cannot be a JD.
    if is_unsafe_linkedin_posting_redirect(job.get("apply_url"), result.final_url):
        return JobIdentityValidation(
            accepted=False,
            confidence=0.0,
            title_similarity=None,
            company_similarity=None,
            occupation_match=None,
            reason="original LinkedIn posting redirected to generic/expired or different job page",
        )
    location_status, location_reason = location_compatibility(
        job.get("location"), result.resolved_location, result.resolved_location_source
    )
    if (not requires_identity_validation(job, result)
            and not is_known_official_or_ats_url(result.final_url or "")
            and not result.resolved_title and not result.resolved_company):
        return JobIdentityValidation(
            accepted=location_status != "mismatch",
            confidence=1.0,
            title_similarity=None,
            company_similarity=None,
            occupation_match=None,
            reason=("location mismatch: " + location_reason if location_status == "mismatch"
                    else "identity validation not required for this source"),
            location_compatibility=location_status,
            location_reason=location_reason,
        )

    if not result.resolved_title and not result.resolved_company:
        return JobIdentityValidation(
            accepted=False,
            confidence=0.0,
            title_similarity=None,
            company_similarity=None,
            occupation_match=None,
            reason="resolved identity metadata unavailable",
        )

    return validate_job_identity(
        company_aliases=registry_alias_keys(job, result.resolved_company),
        original_title=job.get("title"),
        original_company=job.get("company_name"),
        resolved_title=result.resolved_title,
        resolved_company=result.resolved_company,
        original_location=job.get("location"),
        resolved_location=result.resolved_location,
        resolved_location_source=result.resolved_location_source,
        # Location statements count only as RESOLVED employer-posting evidence,
        # never from the alert's own source or aggregator page.
        resolved_description=(result.description if is_resolved_posting_url(result.final_url) else None),
        **trusted_identity_proof(job, result),
    )


def table_exists(
    connection,
    table_name: str,
) -> bool:
    result = connection.execute(
        """
        SELECT COUNT(*)
        FROM information_schema.tables
        WHERE table_name = ?
        """,
        [table_name],
    ).fetchone()

    return bool(
        result
        and result[0]
    )


def as_utc_datetime(
    value: Any,
) -> datetime | None:
    if value is None:
        return None

    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)

        return value.astimezone(timezone.utc)

    return None


def official_retry_cutoff(
    now: datetime | None = None,
) -> datetime:
    reference = now or datetime.now(timezone.utc)

    return reference - timedelta(days=OFFICIAL_RETRY_COOLDOWN_DAYS)


def official_status_value(
    job: dict[str, Any],
) -> str:
    return str(job.get("official_url_status") or "").strip()


def needs_official_resolution(
    job: dict[str, Any],
    force: bool = False,
    now: datetime | None = None,
) -> bool:
    status = official_status_value(job)

    if status == OFFICIAL_FOUND_VERIFIED and not job.get("requires_trusted_posting_key"):
        return False

    if force:
        return True

    if (job.get("description_state") == "FULL_JD"
            and not job.get("manual_description_active")  # a paste never stops employer lookups
            and not is_aggregator_job(job)
            and not job.get("requires_trusted_posting_key")):
        return False  # Legacy description-only callers; daily identity work is explicit.

    if not status:
        return True

    if paid_search_due(job, now=now, cooldown_days=OFFICIAL_RETRY_COOLDOWN_DAYS):
        # P16: the lookup never reached paid search (budget exhausted); it is
        # pending work, not an attempt, so no retry cooldown of its own applies.
        # A newer non-completing outcome's cooldown still does (then it resumes).
        return True

    if status not in OFFICIAL_RETRY_STATUSES and not (
            status == OFFICIAL_FOUND_VERIFIED and job.get("requires_trusted_posting_key")):
        return True

    last_official_attempt = (
        as_utc_datetime(job.get("official_url_resolved_at"))
        or as_utc_datetime(job.get("previous_attempted_at"))
    )

    if last_official_attempt is None:
        return True

    return last_official_attempt <= official_retry_cutoff(now)


# P16: free stages a budget deferral completed, timestamped per stage in
# pending_paid_search. Each stage has its own freshness.
STAGE_EMPLOYER_ATS = "employer_ats"
STAGE_SOURCE = "source"
_STAGE_FIELDS = ((STAGE_EMPLOYER_ATS, "pending_employer_ats_completed_at"),
                 (STAGE_SOURCE, "pending_source_completed_at"))


def paid_search_budget_deferred(job: dict[str, Any]) -> bool:
    """The legacy official marker only (rows written before pending_paid_search)."""
    return paid_search_budget_deferral(job.get("official_url_status"),
                                       job.get("official_url_validation_reason"))


def reusable_paid_search_stages(job: dict[str, Any], now: datetime | None = None) -> frozenset[str]:
    """Free stages this record completed before its pending search, still fresh.

    Within the existing official retry window (7 days) per stage. Legacy
    markers have no stage times and reuse nothing.
    """
    if not paid_search_pending(job):
        return frozenset()
    reference = now or datetime.now(timezone.utc)
    cutoff = official_retry_cutoff(reference)
    fresh = set()
    for stage, field_name in _STAGE_FIELDS:
        completed = as_utc_datetime(job.get(field_name))
        if completed is not None and cutoff < completed <= reference:
            fresh.add(stage)
    return frozenset(fresh)


def _write_pending_paid_search_state(connection, record_key, *, deferred_at=None, stages=frozenset(),
                                     clear=False) -> None:
    """Inside the caller's transaction: record a deferral, or clear the pending work."""
    if clear:
        connection.execute("DELETE FROM pending_paid_search WHERE record_key = ?", [record_key])
        return
    stamps = [deferred_at if stage in stages else None for stage, _ in _STAGE_FIELDS]
    connection.execute(
        """
        INSERT INTO pending_paid_search (record_key, pending_since, last_deferred_at, deferral_count,
                                         employer_ats_completed_at, source_completed_at)
        VALUES (?, ?, ?, 1, ?, ?)
        ON CONFLICT (record_key) DO UPDATE SET
            last_deferred_at = excluded.last_deferred_at,
            deferral_count = pending_paid_search.deferral_count + 1,
            employer_ats_completed_at = COALESCE(excluded.employer_ats_completed_at,
                                                 pending_paid_search.employer_ats_completed_at),
            source_completed_at = COALESCE(excluded.source_completed_at, pending_paid_search.source_completed_at)
        """,
        [record_key, deferred_at, deferred_at, *stamps])


def _pending_paid_search_resolved(job, official_resolution, persisted_official_status) -> bool:
    """Only completed paid search or valid evidence making it unnecessary clears it.

    Never: any alert fetch (even one that supplied a complete description), a
    policy skip, a LinkedIn cooldown, or a circuit-open or deadline deferral.
    """
    status = getattr(official_resolution, "status", None)
    if job.get("paid_search_completed") and (status in GENUINE_SEARCH_OUTCOMES or guessed_board_owed(
            dict(official_url_status=status,
                 official_url_validation_reason=getattr(official_resolution, "official_url_validation_reason", None)))):
        return True   # the paid search ran and produced a genuine outcome
    if persisted_official_status in {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED} and status in {
            OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED}:
        return True   # a free stage established the posting: search is no longer needed
    return False


SEARCH_NOT_COMPLETED = "Public search has not completed"


def time_budget_deferral(resolution) -> bool:
    """The per-job time limit ended this stage before it finished."""
    return getattr(resolution, "status", None) == OFFICIAL_SEARCH_DEFERRED and str(
        getattr(resolution, "official_url_validation_reason", None) or "").startswith(TIME_BUDGET_DEFERRAL)


def has_established_link(resolution) -> bool:
    return getattr(resolution, "status", None) in {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED}


# R-01: an attempt row written although the original alert was not requested.
# With an incomplete description it means the alert is still owed: never a
# failed description attempt.
ALERT_NOT_REQUESTED = "official_resolution_only"


def prior_public_search_concluded(job: dict[str, Any]) -> bool:
    """A stored outcome shows that public search finished for this record.

    A completed alert fetch is never evidence of a search, and an ambiguous or
    matched employer result written before search ran does not prove one either.
    """
    if paid_search_pending(job):
        return False
    if guessed_board_owed(job):
        return True   # only written after a finished search
    status = official_status_value(job)
    if status in {OFFICIAL_NOT_FOUND, OFFICIAL_BLOCKED, OFFICIAL_INSUFFICIENT_IDENTITY}:
        return True
    return status in GENUINE_SEARCH_OUTCOMES and (
        job.get("previous_status") == ALERT_NOT_REQUESTED or job.get("official_url_source") == "search")


def policy_skip_cooling(
    job: dict[str, Any],
    now: datetime | None = None,
) -> bool:
    """A policy skip waits out the same seven-day cooldown as other retries."""
    attempted_at = as_utc_datetime(job.get("previous_attempted_at"))
    return (job.get("previous_status") == POLICY_SKIPPED
            and attempted_at is not None and attempted_at > official_retry_cutoff(now))


def needs_description_enrichment(
    job: dict[str, Any],
    minimum_words: int,
    retry_failed: bool,
    force: bool = False,
    now: datetime | None = None,
    *,
    apply_policy_cooldown: bool = True,
) -> bool:
    """Callers that schedule and report cooldowns themselves pass apply_policy_cooldown=False."""
    if force:
        return True

    if (
        job["current_word_count"] >= minimum_words
        and job["description_state"] == "FULL_JD"
    ):
        return False

    previous_status = job.get("previous_status")
    if previous_status == POLICY_SKIPPED:
        return retry_failed and not (apply_policy_cooldown and policy_skip_cooling(job, now))

    # Verified URL identity does not imply that description retrieval completed.
    if (official_status_value(job) == OFFICIAL_FOUND_VERIFIED
            and trusted_known_official_description_url(job)
            and previous_status not in FAILED_STATUSES):
        return True

    if previous_status == ALERT_NOT_REQUESTED:
        # R-01: no description page was requested. The work is still owed, but not
        # while an unfinished employer search waits out its own cooldown.
        return bool(prior_public_search_concluded(job) or paid_search_due(
            job, now=now, cooldown_days=OFFICIAL_RETRY_COOLDOWN_DAYS)
            or needs_official_resolution(job, now=now))

    if previous_status:
        return (
            retry_failed
            and previous_status in FAILED_STATUSES
        )

    return True


def load_verified_reuse_candidates(
    minimum_words: int,
) -> list[dict[str, Any]]:
    """Load verified historical postings that can seed safe local reuse."""
    with get_connection() as connection:
        link = ("attempts." + OWNERSHIP_LINK_COLUMN if _ownership_link_column_present(connection)
                else "NULL AS " + OWNERSHIP_LINK_COLUMN)
        cursor = connection.execute(
            f"""
            SELECT
                jobs.record_key,
                jobs.source,
                jobs.title,
                jobs.company_name,
                jobs.location,
                jobs.description,
                jobs.description_updated_at,
                attempts.verified_posting_key,
                attempts.description_hash,
                attempts.official_job_url,
                attempts.official_url_status,
                attempts.official_url_source,
                attempts.official_url_confidence,
                attempts.official_url_validation_reason,
                attempts.official_resolved_title,
                attempts.official_resolved_company,
                attempts.official_resolved_location,
                attempts.last_attempted_at,
                attempts.posting_status,
                attempts.verified_posting_key_source,
                attempts.verified_posting_key_verified_at,
                attempts.verified_posting_key_confidence,
                attempts.verified_posting_key_trust,
                {link}
            FROM raw_jobs AS jobs
            INNER JOIN job_enrichment_attempts AS attempts
                ON jobs.record_key = attempts.record_key
            WHERE attempts.verified_posting_key IS NOT NULL
              AND TRIM(attempts.verified_posting_key) <> ''
              AND attempts.status = 'enriched'
              AND jobs.description IS NOT NULL
              AND TRIM(jobs.description) <> ''
              AND array_length(
                  regexp_split_to_array(
                      TRIM(jobs.description),
                      '\\s+'
                  )
              ) >= ?
            """,
            [minimum_words],
        )
        columns = [
            description[0]
            for description in cursor.description
        ]
        rows = cursor.fetchall()
        unproven = job_groups.unproven_records(connection)   # their descriptions are never shared

    rows_as_dicts = [
        dict(zip(columns, row))
        for row in rows
        if row[0] not in unproven
    ]

    trusted_candidates: list[dict[str, Any]] = []
    for candidate in rows_as_dicts:
        # Posting identity only: these rows are also fuzzy-candidate hints that
        # still require independent source verification. Reuse that confers
        # verification is restricted to ownership-grade rows (see below).
        authoritative_key = authoritative_verified_key_for_job(candidate)

        if not authoritative_key:
            continue

        if not stored_verified_key_is_trusted(candidate):
            continue

        candidate["verified_posting_key"] = authoritative_key
        trusted_candidates.append(candidate)

    return trusted_candidates


def stored_verified_key_is_trusted(
    job: dict[str, Any],
) -> bool:
    """Return true only for persisted keys with explicit trusted provenance."""
    from src.job_domains import is_third_party_url, posting_key_can_be_trusted
    key = str(job.get("verified_posting_key") or "")
    if is_third_party_url(job.get("official_job_url")) or (key and not posting_key_can_be_trusted(key)):
        return False
    return verified_key_metadata_is_trusted(
        job.get("verified_posting_key_source"),
        job.get("verified_posting_key_trust"),
    )


def _compatible_verified_key(
    stored_key: str,
    derived_key: str,
) -> str:
    """Return a derived key only when it does not conflict with storage."""
    if not derived_key:
        return ""

    if stored_key and stored_key != derived_key:
        return ""

    return derived_key


def ownership_grade_verified_key(job: dict[str, Any]) -> str:
    """Key of a stored verification whose employer ownership was attested.

    Only rows written with VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP qualify. Legacy
    FOUND_VERIFIED rows, 'employer' labels and other trusted provenance labels
    remain posting identity and never confer ownership on another posting.
    """
    key = str(job.get("verified_posting_key") or "").strip()
    url = str(job.get("official_job_url") or "").strip()
    if (key and url and official_status_value(job) == OFFICIAL_FOUND_VERIFIED
            and str(job.get("verified_posting_key_source") or "").strip() == VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP
            and stored_verified_key_is_trusted(job)
            and verified_posting_key_from_url(url) == key):
        return key
    return ""


def authoritative_verified_key_for_job(
    job: dict[str, Any],
) -> str:
    """Return verified posting identity from source-independent evidence only.

    This is posting identity, not employer ownership: see
    ownership_grade_verified_key for the ownership-grade subset.
    """
    from src.job_domains import is_third_party_url, posting_key_can_be_trusted
    explicit_key = str(job.get("verified_posting_key") or "").strip()
    if is_third_party_url(job.get("official_job_url")) or (explicit_key and not posting_key_can_be_trusted(explicit_key)):
        return ""

    if explicit_key and stored_verified_key_is_trusted(job):
        official_url = str(job.get("official_job_url") or "").strip()
        if (
            str(job.get("official_url_status") or "").strip()
            == OFFICIAL_FOUND_VERIFIED
            and official_url
        ):
            official_key = verified_posting_key_from_url(official_url)

            if official_key and official_key != explicit_key:
                return ""

        resolved_candidate_url = str(
            job.get("resolved_candidate_url") or ""
        ).strip()
        if resolved_candidate_url and stored_candidate_identity_accepted(job):
            resolved_key = verified_posting_key_from_url(
                resolved_candidate_url
            )

            if resolved_key and resolved_key != explicit_key:
                return ""

        return explicit_key

    official_status = str(
        job.get("official_url_status") or ""
    ).strip()
    official_url = str(job.get("official_job_url") or "").strip()

    if (
        official_status == OFFICIAL_FOUND_VERIFIED
        and official_url
        and is_known_official_or_ats_url(official_url)
    ):
        key = verified_posting_key_from_url(official_url)

        compatible_key = _compatible_verified_key(
            explicit_key,
            key,
        )

        if compatible_key:
            return compatible_key

    resolved_candidate_url = str(
        job.get("resolved_candidate_url") or ""
    ).strip()

    if (
        resolved_candidate_url
        and is_known_official_or_ats_url(resolved_candidate_url)
        and stored_candidate_identity_accepted(job)
        # A matched-but-ownership-unverified ATS posting is never a source of
        # cross-source identity; only the record's own source link may be.
        and official_status_value(job) != OFFICIAL_MATCHED_UNVERIFIED
    ):
        key = verified_posting_key_from_url(resolved_candidate_url)

        compatible_key = _compatible_verified_key(
            explicit_key,
            key,
        )

        if compatible_key:
            return compatible_key

    direct_key = direct_source_url_verified_key(job)

    compatible_direct_key = _compatible_verified_key(
        explicit_key,
        direct_key,
    )

    if compatible_direct_key:
        return compatible_direct_key

    return ""


def stored_candidate_identity_accepted(
    job: dict[str, Any],
) -> bool:
    """Return true for previously accepted direct-page enrichment attempts."""
    if str(job.get("previous_status") or "").strip() != "enriched":
        return False

    confidence = job.get("identity_confidence")

    if confidence is None:
        return stored_verified_key_is_trusted(job)

    try:
        return float(confidence) >= 0.78
    except (TypeError, ValueError):
        return False


def direct_source_verified_key_source(
    job: dict[str, Any],
) -> str:
    """Classify why the source record's own URL can be trusted."""
    apply_url = str(job.get("apply_url") or "").strip()
    source = str(job.get("source") or "").strip().casefold()

    embedded_destination = extract_embedded_destination_url(apply_url)

    if (
        embedded_destination
        and is_known_official_or_ats_url(embedded_destination)
        and verified_posting_key_from_url(embedded_destination)
    ):
        return VERIFIED_KEY_SOURCE_EMBEDDED_OFFICIAL_DESTINATION

    if (
        apply_url
        and is_known_official_or_ats_url(apply_url)
        and verified_posting_key_from_url(apply_url)
    ):
        if source in DIRECT_OFFICIAL_SOURCES:
            return VERIFIED_KEY_SOURCE_DIRECT_ATS_SOURCE

        if not is_aggregator_job(job):
            return VERIFIED_KEY_SOURCE_DIRECT_ATS_SOURCE

    return ""


def direct_source_url_verified_key(
    job: dict[str, Any],
) -> str:
    """Derive official identity from the source record's own URL evidence."""
    apply_url = str(job.get("apply_url") or "").strip()
    source = str(job.get("source") or "").strip().casefold()

    embedded_destination = extract_embedded_destination_url(apply_url)

    if (
        embedded_destination
        and is_known_official_or_ats_url(embedded_destination)
    ):
        return verified_posting_key_from_url(embedded_destination)

    if not apply_url or not is_known_official_or_ats_url(apply_url):
        return ""

    if source in DIRECT_OFFICIAL_SOURCES:
        return verified_posting_key_from_url(apply_url)

    if not is_aggregator_job(job):
        return verified_posting_key_from_url(apply_url)

    return ""


def source_result_verified_key(
    job: dict[str, Any],
    source_result: JobDescriptionResult,
) -> str:
    """Derive official identity from the new source fetch/redirect result."""
    direct_key = direct_source_url_verified_key(job)

    if direct_key:
        return direct_key

    final_url = str(source_result.final_url or "").strip()

    if final_url and is_known_official_or_ats_url(final_url):
        return verified_posting_key_from_url(final_url)

    return ""


def find_known_official_candidates(
    job: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Find fuzzy candidate openings that still require verification."""
    job_candidate_key = candidate_duplicate_fingerprint(
        str(job.get("title") or ""),
        str(job.get("company_name") or ""),
        str(job.get("location") or ""),
    )

    if not job_candidate_key.strip("|"):
        return []

    matches: list[dict[str, Any]] = []
    for candidate in candidates:
        if candidate.get("record_key") == job.get("record_key"):
            continue

        candidate_key = candidate_duplicate_fingerprint(
            str(candidate.get("title") or ""),
            str(candidate.get("company_name") or ""),
            str(candidate.get("location") or ""),
        )

        if candidate_key != job_candidate_key:
            continue

        if not candidate.get("verified_posting_key"):
            continue

        if not candidate.get("official_job_url"):
            continue

        matches.append(candidate)

    return matches


def annotate_known_official_candidates(
    jobs: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
) -> dict[str, int]:
    """Annotate fuzzy matches as verification hints without mutating identity."""
    counts = {
        "candidates_found": 0,
        "single_candidate_needs_verification": 0,
        "ambiguous": 0,
        "no_candidate": 0,
    }

    # An index keeps the exact existing fingerprint semantics, but prevents
    # rescanning/re-normalizing all historical verified postings for each job.
    # Candidate insertion order is preserved for choosing the first match.
    indexed_candidates: dict[str, list[dict[str, Any]]] = {}
    for candidate in candidates:
        if not candidate.get("verified_posting_key") or not candidate.get("official_job_url"):
            continue
        fingerprint = candidate_duplicate_fingerprint(
            str(candidate.get("title") or ""),
            str(candidate.get("company_name") or ""),
            str(candidate.get("location") or ""),
        )
        indexed_candidates.setdefault(fingerprint, []).append(candidate)

    for job in jobs:
        fingerprint = candidate_duplicate_fingerprint(
            str(job.get("title") or ""),
            str(job.get("company_name") or ""),
            str(job.get("location") or ""),
        )
        matches = (
            [candidate for candidate in indexed_candidates.get(fingerprint, [])
             if candidate.get("record_key") != job.get("record_key")]
            if fingerprint.strip("|") else []
        )
        distinct_keys = sorted(
            {
                str(candidate.get("verified_posting_key") or "")
                for candidate in matches
                if candidate.get("verified_posting_key")
            }
        )

        if not distinct_keys:
            job["known_official_candidate_status"] = "no_candidate"
            job["known_official_candidate_count"] = 0
            counts["no_candidate"] += 1
            continue

        counts["candidates_found"] += 1
        job["known_official_candidate_count"] = len(distinct_keys)

        if len(distinct_keys) > 1:
            job["known_official_candidate_status"] = "ambiguous"
            job["known_official_candidate_keys"] = distinct_keys
            counts["ambiguous"] += 1
            continue

        selected_key = distinct_keys[0]
        selected_candidate = next(
            candidate
            for candidate in matches
            if candidate.get("verified_posting_key") == selected_key
        )
        job["known_official_candidate_status"] = (
            "single_candidate_needs_verification"
        )
        job["known_official_candidate_key"] = selected_key
        job["known_official_candidate_url"] = selected_candidate.get(
            "official_job_url"
        )
        job["known_official_candidate_source"] = selected_candidate.get(
            "source"
        )
        job["known_official_candidate_record_key"] = selected_candidate.get(
            "record_key"
        )
        counts["single_candidate_needs_verification"] += 1

    return counts


def reuse_verified_description(
    job: dict[str, Any],
    candidate: dict[str, Any],
    validation: JobIdentityValidation,
) -> None:
    """Copy a verified description after authoritative identity is confirmed."""
    candidate_key = str(candidate.get("verified_posting_key") or "").strip()
    job_key = authoritative_verified_key_for_job(job)

    if not candidate_key or candidate_key != job_key:
        raise ValueError(
            "Verified description reuse requires matching authoritative "
            "posting keys."
        )
    candidate_url = str(candidate.get("official_job_url") or "")
    if not same_specific_posting(authoritative_key_url(job, job_key), candidate_url):
        raise ValueError("Verified description reuse requires the same recruitment scope (tenant), "
                         "not only the same posting key.")
    # Re-read the supporting record: the candidate dictionary is not evidence.
    if not ownership_record_supports(load_ownership_record(candidate.get("record_key")), job, candidate_url):
        raise OwnershipEvidenceError(
            "Verified description reuse requires a stored verification with attested employer ownership.")

    description = str(candidate.get("description") or "")
    word_count = count_words(description)
    official_url = str(candidate.get("official_job_url") or "")
    now = datetime.now(timezone.utc)

    # Only update raw_jobs after the identity guard accepts the same transaction.
    job["description"] = description
    job["description_updated_at"] = now
    job["current_word_count"] = word_count
    job["raw_description_word_count"] = word_count
    job["description_quality_signals"] = description_has_quality_signals(
        description
    )
    job["verified_posting_key"] = candidate.get("verified_posting_key")
    job["verified_posting_key_source"] = VERIFIED_KEY_SOURCE_VERIFIED_REUSE
    job["verified_posting_key_verified_at"] = now
    job["verified_posting_key_confidence"] = float(validation.confidence)
    job["verified_posting_key_trust"] = VERIFIED_KEY_TRUST_TRUSTED
    job["description_hash"] = (
        candidate.get("description_hash")
        or description_hash(description)
    )
    job["description_source"] = "verified_reuse"
    job["posting_status"] = candidate.get("posting_status") or "unknown"
    job["matched_prior_record_key"] = candidate.get("record_key")
    job["matched_prior_source"] = candidate.get("source")
    job["reused_description"] = True
    job["official_job_url"] = official_url
    job["official_url_status"] = OFFICIAL_FOUND_VERIFIED
    job["official_url_source"] = candidate.get("official_url_source")
    job["official_url_confidence"] = candidate.get(
        "official_url_confidence"
    )
    job["official_url_validation_reason"] = (
        "reused verified posting identity from historical duplicate"
    )
    job["official_resolved_title"] = (
        candidate.get("official_resolved_title")
        or candidate.get("title")
    )
    job["official_resolved_company"] = (
        candidate.get("official_resolved_company")
    )
    job["official_resolved_location"] = (
        candidate.get("official_resolved_location")
        or candidate.get("location")
    )

    result = JobDescriptionResult(
        requested_url=str(job.get("apply_url") or ""),
        final_url=official_url or str(candidate.get("final_url") or ""),
        status="enriched",
        http_status=None,
        extraction_method="verified_reuse",
        description=description,
        word_count=word_count,
        error_message=None,
        resolved_title=str(job["official_resolved_title"] or ""),
        resolved_company=str(job["official_resolved_company"] or ""),
        resolved_location=str(job["official_resolved_location"] or ""),
    )
    official_resolution = OfficialJobResolutionResult(
        status=OFFICIAL_FOUND_VERIFIED,
        official_job_url=official_url,
        official_url_source=str(candidate.get("official_url_source") or ""),
        official_url_resolved_at=now,
        official_url_confidence=float(validation.confidence),
        official_url_validation_reason=validation.reason,
        resolved_title=result.resolved_title,
        resolved_company=result.resolved_company,
        resolved_location=result.resolved_location,
        description_result=result,
        identity_validation=validation,
        # Re-checked at save time against this persisted record.
        ownership_attestation="persisted_record",
        ownership_record_key=str(candidate.get("record_key") or "") or None,
    )

    save_enrichment_attempt(
        job=job,
        result=result,
        status="enriched",
        error_message=None,
        identity_validation=validation,
        official_resolution=official_resolution,
        description_update=result,
        description_update_trusted=True,  # matching ownership-grade verified posting key
    )


def reuse_authoritative_verified_descriptions_before_queue(
    jobs: list[dict[str, Any]],
    minimum_words: int,
    *,
    candidates: list[dict[str, Any]] | None = None,
) -> int:
    """Reuse descriptions only when the new record has authoritative identity."""
    if candidates is None:
        candidates = load_verified_reuse_candidates(minimum_words=minimum_words)

    if not candidates:
        return 0

    candidates_by_key: dict[str, list[dict[str, Any]]] = {}

    for candidate in candidates:
        # P1c-1: only stored verifications with attested employer ownership may
        # confer verification on another record; legacy and matched rows may not.
        if not ownership_grade_verified_key(candidate):
            continue
        key = str(candidate.get("verified_posting_key") or "").strip()

        if not key:
            continue

        candidates_by_key.setdefault(key, []).append(candidate)

    reused_count = 0
    for job in jobs:
        if int(job.get("current_word_count") or 0) >= minimum_words:
            continue

        authoritative_key = authoritative_verified_key_for_job(job)

        if not authoritative_key:
            continue

        job_url = authoritative_key_url(job, authoritative_key)
        matches = [candidate for candidate in candidates_by_key.get(authoritative_key, [])
                   if ownership_record_supports(candidate, job, str(candidate.get("official_job_url") or ""))
                   and same_specific_posting(job_url, str(candidate.get("official_job_url") or ""))]

        if not matches:
            continue

        candidate = matches[0]
        validation = validate_job_identity(
            original_title=str(job.get("title") or ""),
            original_company=str(job.get("company_name") or ""),
            resolved_title=str(
                candidate.get("official_resolved_title")
                or candidate.get("title")
                or ""
            ),
            resolved_company=str(
                candidate.get("official_resolved_company")
                or ""
            ),
            trusted_original_posting_key=scoped_original_identity_key(
                job, str(candidate.get("official_job_url") or "")),
            resolved_posting_key=str(candidate.get("verified_posting_key") or ""),
            original_location=str(job.get("location") or ""),
            resolved_location=str(
                candidate.get("official_resolved_location")
                or candidate.get("location")
                or ""
            ),
        )

        if not validation.accepted:
            continue

        job["verified_posting_key"] = authoritative_key
        reuse_verified_description(
            job=job,
            candidate=candidate,
            validation=validation,
        )
        reused_count += 1

    return reused_count


def prepare_verified_candidate_metadata_before_queue(
    jobs: list[dict[str, Any]],
    minimum_words: int,
    *,
    timing: dict[str, float] | None = None,
) -> dict[str, int]:
    """Run offline authoritative reuse and indexed fuzzy annotation."""
    started = time.monotonic()
    candidates = load_verified_reuse_candidates(minimum_words=minimum_words)
    # P1c-1: stored records no longer seed employer careers proof. Only a chain
    # attested in this process populates the careers cache; nothing to preload.
    if timing is not None:
        timing["load_verified_candidates_ms"] = round(
            (time.monotonic() - started) * 1000, 1
        )

    started = time.monotonic()
    offline_reused = reuse_authoritative_verified_descriptions_before_queue(
        jobs=jobs, minimum_words=minimum_words, candidates=candidates,
    )
    if timing is not None:
        timing["authoritative_reuse_ms"] = round(
            (time.monotonic() - started) * 1000, 1
        )

    stats = {
        "offline_reused": offline_reused,
        "candidates_found": 0,
        "single_candidate_needs_verification": 0,
        "ambiguous": 0,
        "no_candidate": 0,
    }
    started = time.monotonic()
    stats.update(annotate_known_official_candidates(jobs=jobs, candidates=candidates))
    if timing is not None:
        timing["fuzzy_annotation_ms"] = round(
            (time.monotonic() - started) * 1000, 1
        )
        timing["verified_candidate_count"] = len(candidates)
        timing["jobs_considered"] = len(jobs)
    return stats


# Text can veto a skip only when the alert declares a posting identifier.
_EXPLICIT_REQUISITION = re.compile(
    r"\b(?:requisition|req\.?)(?:[ \t_-]+(?:id|no\.?|number|reference))?"
    r"[ \t]*[:#][ \t]*([a-z0-9]+(?:[._-][a-z0-9]+)*)(?![\w-])", re.I | re.M,
)


_ENRICHMENT_POSTING_STATUS_SQL = """
        CREATE OR REPLACE TEMP VIEW {view} AS
        SELECT a.record_key, a.local_key, a.application_status_group, a.application_status,
               a.application_status_conflict, a.application_status_record_key,
               a.conflicting_posting_identity, a.sharing_scope,
               r.source, r.apply_url, r.title, r.description,
               action.apply_url AS action_apply_url, action.title AS action_title,
               action.description AS action_description,
               e.requested_url AS previous_requested_url, e.status AS previous_status,
               e.official_url_status
        FROM {effective} a
        JOIN {raw_jobs} r USING(record_key)
        LEFT JOIN {raw_jobs} action ON action.record_key = a.application_status_record_key
        LEFT JOIN job_enrichment_attempts e ON e.record_key = a.record_key
    """


def _register_enrichment_posting_status(connection):
    _register_posting_associations(connection)
    _register_effective_application_status(connection, include_posting_context=True)
    connection.execute(_ENRICHMENT_POSTING_STATUS_SQL.format(
        view="enrichment_posting_status", effective="effective_application_status", raw_jobs="raw_jobs"))


# P5 group membership for dispatch checks: revalidated against a fingerprint of the current
# association inputs at every check and refreshed incrementally when the fingerprint changes.
# Equal fingerprints can collide. Application status is always read fresh for the group's members.
DISPATCH_MEMBERSHIP_COLUMNS = ASSOCIATION_COLUMNS
_DISPATCH_MEMBERSHIP = PostingMembership()


def dispatch_membership():
    return _DISPATCH_MEMBERSHIP


def dispatch_membership_stats():
    return dict(_DISPATCH_MEMBERSHIP.stats)


def reset_dispatch_membership_cache():
    _DISPATCH_MEMBERSHIP.reset()


def _current_dispatch_posting_status(record_key):
    """Evaluate one posting's current P5 group in a fresh, guard-owned snapshot.

    Every row the status SQL reads belongs to a group member: actions join members, the selected
    action record is a member, and the result row is the target. So the members' current raw_jobs and
    application_status rows (read in the same snapshot, never cached) give the full-table result.
    """
    with get_connection() as connection:
        connection.execute("BEGIN TRANSACTION")
        try:
            members = _DISPATCH_MEMBERSHIP.members(connection, record_key)
            if not members:
                return None
            keys = [row[0] for row in members]
            placeholders = ", ".join(["?"] * len(keys))
            for name, table in (("enrichment_guard_raw_jobs", "raw_jobs"),
                                ("enrichment_guard_application_status", "application_status")):
                connection.execute(f"CREATE OR REPLACE TEMP TABLE {name} AS "
                                   f"SELECT * FROM {table} WHERE record_key IN ({placeholders})", keys)
            connection.execute("""
                CREATE OR REPLACE TEMP TABLE enrichment_guard_associations (
                    record_key VARCHAR, canonical_key VARCHAR, source_key VARCHAR, local_key VARCHAR,
                    sharing_scope VARCHAR, conflicting_posting_identity BOOLEAN, canonical_join_safe BOOLEAN)
            """)
            connection.execute(
                "INSERT INTO enrichment_guard_associations VALUES "
                + ", ".join(["(?, ?, ?, ?, ?, ?, ?)"] * len(members)),
                [value for row in members for value in row],
            )
            _register_effective_application_status(
                connection, include_posting_context=True, associations="enrichment_guard_associations",
                view="enrichment_guard_effective_status", application_status="enrichment_guard_application_status",
                raw_jobs="enrichment_guard_raw_jobs")
            connection.execute(_ENRICHMENT_POSTING_STATUS_SQL.format(
                view="enrichment_guard_posting_status", effective="enrichment_guard_effective_status",
                raw_jobs="enrichment_guard_raw_jobs"))
            cursor = connection.execute(
                "SELECT * FROM enrichment_guard_posting_status WHERE record_key = ?", [record_key],
            )
            row = cursor.fetchone()
            return None if row is None else dict(zip((column[0] for column in cursor.description), row))
        finally:
            connection.execute("ROLLBACK")  # Discard the guard's temporary relations.


def _posting_locators(url):
    try:
        return _source_url_locations(str(url or "").strip()) - {""}
    except (TypeError, ValueError):
        return set()


def _declared_requisitions(title, description, url):
    return url_requisition_ids(url or "") | {
        value.casefold() for value in _EXPLICIT_REQUISITION.findall(
            f"{title or ''}\n{description or ''}")
    }


def automatic_enrichment_exclusion(job):
    """Use P5's status and let unresolved incoming evidence reach validation."""
    status = job.get("application_status")
    if status not in ("applied", "removed") or not job.get("application_status_record_key"):
        return None
    if job.get("application_status_conflict") or job.get("conflicting_posting_identity"):
        # Handled records keep their own status. No disputed alias is skipped.
        return status if job["application_status_record_key"] == job["record_key"] else None
    if job.get("previous_status") == "resolution_rejected" or job.get("official_url_status") in (
        OFFICIAL_AMBIGUOUS, OFFICIAL_INSUFFICIENT_IDENTITY, OFFICIAL_MATCHED_UNVERIFIED,
    ):
        return None
    if (job.get("official_url_status") == OFFICIAL_FOUND_VERIFIED and not job.get("sharing_scope")
            or job.get("requires_trusted_posting_key") and not job.get("sharing_scope")):
        return None
    url = job["apply_url"]
    locator = _posting_locators(url)
    if len(locator) != 1:
        return None
    if job.get("sharing_scope") and any("|tenant:" in value for value in locator):
        if locator != {job["sharing_scope"]}:
            return None
    if job.get("previous_requested_url") and locator != _posting_locators(job["previous_requested_url"]):
        return None
    if locator != _posting_locators(job["action_apply_url"]):
        # A scoped link already independently accepted on this row can also
        # corroborate a different alert locator. This never grants ownership.
        if not job.get("sharing_scope") or locator != {job["sharing_scope"]}:
            return None
    try:
        incoming = _declared_requisitions(job["title"], job["description"], url)
        recorded = _declared_requisitions(job["action_title"], job["action_description"], job["action_apply_url"])
    except ValueError:
        return None
    return status if not incoming or (len(incoming) == 1 and incoming == recorded) else None


def _note_handled_skip(skips, job, status):
    if skips is not None and not (job["application_status_conflict"] or job["conflicting_posting_identity"]):
        skips[job["record_key"]] = (job["source"], status, job["application_status_group"])


def handled_skip_diagnostics(skips, route):
    counts = {}
    groups = {}
    for source, status, group in skips.values():
        entry = counts.setdefault(source, {}).setdefault(status, {"observations": 0})
        entry["observations"] += 1
        distinct = groups.setdefault((source, status), set())
        distinct.add(group)
        entry["distinct_postings"] = len(distinct)
    return dict(route=route, observations=len(skips),
                distinct_postings=len({group for _, _, group in skips.values()}), by_source=counts)


def skip_automatic_enrichment_dispatch(job, skips):
    """Check current status using a short-lived connection owned by the guard."""
    # Callers supplying a low-level job without an automatic plan retain their
    # existing behavior. A real plan always carries the P5 group.
    if "application_status_group" not in job:
        return False
    current = _current_dispatch_posting_status(job["record_key"])
    if current is None:
        return False
    if current["apply_url"] != job["apply_url"]:
        # The selected posting URL is stale. A future plan must use the new URL.
        return True
    current["requires_trusted_posting_key"] = job.get("requires_trusted_posting_key")
    status = automatic_enrichment_exclusion(current)
    if status and job.get("link_unproven") is not None:
        with get_connection() as connection:
            if job_groups.action_of_another_card(connection, job["record_key"], current["application_status_record_key"]):
                status = None
    if not status:
        # Another copy of the same job may have been applied to or removed meanwhile.
        with get_connection() as connection:
            status = job_groups.handled(connection, job["record_key"])
            if not status:
                from src import closed_jobs
                status = "closed" if closed_jobs.states(connection, [job["record_key"]]).get(
                    job["record_key"], closed_jobs.DEFAULTS)["job_closed"] else None
    if status:
        _note_handled_skip(skips, current, status)
    elif skips is not None:
        skips.pop(job["record_key"], None)
    return status is not None


def _with_pending_filter(connection, sql):
    """P16: the targeted prefilter keeps records that owe a paid search."""
    pending = ("OR raw_jobs.record_key IN (SELECT record_key FROM pending_paid_search)"
               if pending_paid_search_table_exists(connection) else "")
    return sql.replace("/*P16_PENDING*/", pending).replace(
        "/*ROW_KEY*/", job_groups.row_key_sql(connection, "r.record_key", "p.local_key"))


def _load_enrichment_rows(resume_hash, targeted_retry_only):
    with get_connection() as connection:
        _register_enrichment_posting_status(connection)
        columns, rows = fetch_rows(connection, _with_pending_filter(connection,
    """
    WITH all_jobs AS (
        -- Score joins stay local to the same scoped source identity.
        SELECT r.record_key, r.description_updated_at, /*ROW_KEY*/ AS posting_status_key
        FROM raw_jobs r JOIN posting_associations p USING(record_key)
    ),
    jobs AS (
        SELECT raw_jobs.*,
            COALESCE(NULLIF(raw_jobs.job_fingerprint, ''), raw_jobs.record_key)
                AS duplicate_fingerprint,
            all_jobs.posting_status_key AS exact_posting_key,
            all_jobs.posting_status_key AS posting_status_key
        FROM raw_jobs
        INNER JOIN all_jobs ON raw_jobs.record_key = all_jobs.record_key
        WHERE (? = FALSE OR EXISTS (
            SELECT 1 FROM job_enrichment_attempts AS transient_attempt
            WHERE transient_attempt.record_key = raw_jobs.record_key
              AND (
                  transient_attempt.official_url_status IN (
                      'SEARCH_DEFERRED', 'INSUFFICIENT_IDENTITY'
                  )
                  OR (
                      transient_attempt.official_url_status IN ('ERROR', 'BLOCKED')
                      AND transient_attempt.official_url_source = 'search'
                  )
              )
        ) /*P16_PENDING*/)
    ),

    best_rule_match AS (
        SELECT
            record_key,
            match_score,
            is_recommended,
            needs_review,

            ROW_NUMBER() OVER (
                PARTITION BY record_key
                ORDER BY
                    is_recommended DESC,
                    needs_review DESC,
                    match_score DESC
            ) AS match_rank

        FROM job_matches
    ),

    scored_jobs AS (
        SELECT DISTINCT
            score_jobs.posting_status_key AS exact_posting_key,
            max(scores.overall_score) AS ai_score
        FROM resume_job_scores AS scores
        INNER JOIN all_jobs AS score_jobs
            ON scores.record_key = score_jobs.record_key
        WHERE scores.description_complete = true
          AND (? IS NULL OR scores.resume_hash = ?)
          AND coalesce(scores.prompt_version, 'v1') = ?
          AND scores.scored_at >= coalesce(
              score_jobs.description_updated_at,
              TIMESTAMPTZ '1970-01-01 00:00:00+00'
          )
        GROUP BY score_jobs.posting_status_key
    )

    SELECT
        jobs.record_key,
        jobs.exact_posting_key,
        jobs.duplicate_fingerprint,
        jobs.source,
        jobs.title,
        jobs.company_name,
        jobs.location,
        jobs.description,
        jobs.apply_url,
        jobs.email_date,
        jobs.discovered_at,
        jobs.description_updated_at,
        application.application_status,
        application.application_status_conflict,
        application.application_status_group,
        application.application_status_record_key,
        application.conflicting_posting_identity,
        application.sharing_scope,
        application.action_apply_url,
        application.action_title,
        application.action_description,
        application.previous_requested_url,
        COALESCE(
            jobs.title_classification,
            CASE
                WHEN regexp_matches(
                    lower(coalesce(jobs.title, '')),
                    ?
                )
                THEN 'FILTERED_OUT'
                ELSE 'POSSIBLE_MATCH'
            END
        ) AS title_classification,
        jobs.title_match_score,
        scored_jobs.ai_score,

        attempts.status
            AS previous_status,
        attempts.http_status
            AS previous_http_status,
        attempts.error_message
            AS previous_error_message,
        attempts.attempt_count,
        attempts.last_attempted_at
            AS previous_attempted_at,
        attempts.final_url
            AS resolved_candidate_url,
        attempts.identity_confidence,
        attempts.identity_validation_reason,
        attempts.official_job_url,
        attempts.official_url_status,
        attempts.official_url_resolved_at,
        attempts.official_url_source,
        attempts.official_url_confidence,
        attempts.official_url_validation_reason,
        attempts.official_resolved_title,
        attempts.official_resolved_company,
        attempts.official_resolved_location,
        attempts.resolved_candidate_location,
        attempts.verified_posting_key,
        attempts.verified_posting_key_source,
        attempts.verified_posting_key_verified_at,
        attempts.verified_posting_key_confidence,
        attempts.verified_posting_key_trust,
        attempts.description_hash,
        attempts.description_source,
        attempts.posting_status,
        attempts.matched_prior_record_key,
        attempts.matched_prior_source,
        attempts.reused_description,

        COALESCE(
            matches.match_score,
            0
        ) AS rule_score,

        COALESCE(
            matches.is_recommended,
            FALSE
        ) AS is_recommended,

        COALESCE(
            matches.needs_review,
            FALSE
        ) AS needs_review

    FROM jobs AS jobs

    LEFT JOIN job_enrichment_attempts
        AS attempts
        ON jobs.record_key =
           attempts.record_key

    LEFT JOIN best_rule_match AS matches
        ON jobs.record_key =
           matches.record_key
       AND matches.match_rank = 1

    JOIN enrichment_posting_status AS application ON application.record_key = jobs.record_key

    LEFT JOIN scored_jobs
        ON jobs.exact_posting_key = scored_jobs.exact_posting_key

    WHERE jobs.apply_url IS NOT NULL

    ORDER BY
        jobs.discovered_at DESC,
        jobs.title,
        jobs.company_name
    """),
            [targeted_retry_only, resume_hash, resume_hash, MATCHER_PROMPT_VERSION, EXCLUDED_TITLE_SQL_REGEX],
    )

        return [dict(zip(columns, row)) for row in rows]


def _classify_enrichment_rows(jobs, resume_hash=None):
    # Active user pastes: protects them from unverified refetches and applies
    # the narrow resolution_rejected exception to description_state.
    from src.description_attachment import annotate_description_attachments
    with get_connection() as connection:
        annotate_description_attachments(connection, jobs)
        _annotate_actionability_status(connection, jobs)
        _annotate_pending_paid_search(connection, jobs)
        job_groups.attach_search_state(connection, jobs)
        from src.enrichment import readable_copies
        readable_copies.annotate(connection, jobs)
        # Read here, from every copy: ``one_search_per_job`` drops some of them.
        from src.repositories.recommendation_repository import job_locations, queue_resume_hash
        new = [job["record_key"] for job in jobs if job.get("application_status") == "new"]
        locations = job_locations(connection, new, queue_resume_hash(connection, resume_hash))

    for job in jobs:
        job["far_from_home"] = job["record_key"] in locations and locations[job["record_key"]].far_from_home
        current_word_count = count_words(
            job.get("description")
        )
        job["current_word_count"] = current_word_count
        job["raw_description_word_count"] = current_word_count
        job["description_quality_signals"] = (
            description_has_quality_signals(job.get("description"))
        )
        job["description_state"] = description_state(job)


def _annotate_actionability_status(connection, jobs):
    """Read-only: the stored activity check of each record's exact posting, if any."""
    if not jobs or not main_table_exists(connection, "job_actionability"):
        return
    checks = {key: (status, posting_key, official_url) for key, status, posting_key, official_url in connection.execute(
        "SELECT record_key, actionability_status, actionability_posting_key, actionability_official_url "
        "FROM job_actionability WHERE record_key IN (SELECT unnest(?))",
        [[job["record_key"] for job in jobs]]).fetchall()}
    for job in jobs:
        status, posting_key, official_url = checks.get(job["record_key"], (None, None, None))
        job.setdefault("actionability_status", status)
        job.setdefault("actionability_posting_key", posting_key)
        job.setdefault("actionability_official_url", official_url)


EXPIRED_HTTP_STATUSES = frozenset({404, 410})


def confirmed_expired(job: dict[str, Any]) -> bool:
    """Expired on the source URL or the verified official posting only.

    The saved attempt's request was one of those two URLs (search candidates are
    never saved as the attempt result), or the activity check found the exact
    verified posting closed or expired. A stored check counts only while it is
    bound to the record's current trusted posting key and official URL.
    """
    if str(job.get("actionability_status") or "") == "INACTIVE":
        from src.actionability import trusted_key
        key = trusted_key(job)
        if (key and key == job.get("actionability_posting_key")
                and job.get("official_job_url") == job.get("actionability_official_url")):
            return True
    if job.get("previous_http_status") not in EXPIRED_HTTP_STATUSES:
        return False
    requested = str(job.get("previous_requested_url") or "")
    if requested and requested == redact_protected_url(job.get("apply_url")):
        return True
    return bool(requested and official_status_value(job) == OFFICIAL_FOUND_VERIFIED
                and requested == str(job.get("official_job_url") or ""))


def current_enrichment_groups(record_keys):
    if not record_keys:
        return set()
    with get_connection() as connection:
        _register_posting_associations(connection)
        _register_effective_application_status(connection)
        group = ("coalesce(job_group, application_status_group)" if job_groups.active(connection)
                 else "application_status_group")
        rows = connection.execute(
            f"SELECT {group} FROM effective_application_status "
            "WHERE record_key IN (SELECT unnest(?))", [list(record_keys)],
        ).fetchall()
    return {group for group, in rows}


def _handled_enrichment_exclusions(jobs, guarded):
    return {
        job["record_key"]: status for job in jobs
        if (status := automatic_enrichment_exclusion(job))
    } if guarded else {}


def load_jobs_to_enrich(
    limit: int | None,
    minimum_words: int,
    source: str | None,
    retry_failed: bool,
    force: bool,
    resume_hash: str | None = None,
    never_attempted_only: bool = False,
    deduplicate: bool = True,
    retry_official_search: bool = False,
    targeted_retry_only: bool = False,
    load_timing: dict[str, float] | None = None,
    inventory_only: bool = False,
    handled_skips: dict | None = None,
    automatic: bool = True,
    lensa_cap: int | None = None,
    loaded: dict | None = None,
) -> list[dict[str, Any]]:
    # ``loaded``: filled for the run log only (every row read, and the rows kept); it changes nothing.
    # Use the exact existing Python selection/identity checks. This optional
    # SQL prefilter only removes records the targeted transient queue could
    # never select, before materializing their JDs/admission evaluations.
    preparation_started = time.monotonic()
    initialize_enrichment_tables()
    job_groups.refresh()
    if load_timing is not None:
        load_timing["initialize_tables_ms"] = round(
            1000 * (time.monotonic() - preparation_started), 1
        )

    database_started = time.monotonic()
    jobs = _load_enrichment_rows(resume_hash, targeted_retry_only)

    if load_timing is not None:
        load_timing["load_sql_ms"] = round(
            1000 * (time.monotonic() - database_started), 1
        )
    transform_started = time.monotonic()
    _classify_enrichment_rows(jobs, resume_hash)

    if load_timing is not None:
        load_timing["description_classification_ms"] = round(
            1000 * (time.monotonic() - transform_started), 1
        )
    metadata_started = time.monotonic()
    candidate_phases = {} if load_timing is not None else None
    guarded = automatic and not (force or inventory_only)
    if loaded is not None:
        loaded["rows"] = jobs
    if automatic and not force:
        jobs = job_groups.one_search_per_job(jobs, confirmed_expired)
    if loaded is not None:
        loaded["kept"] = jobs
    excluded = _handled_enrichment_exclusions(jobs, guarded)
    if not inventory_only:
        metadata = prepare_verified_candidate_metadata_before_queue(
            jobs=[job for job in jobs if job["record_key"] not in excluded],
            minimum_words=minimum_words,
            timing=candidate_phases,
        )
        if metadata and metadata.get("offline_reused"):
            # One committed attachment can change identity and inherited
            # status on other rows. Re-read P5 and the partitioned score join
            # together, retaining read-only hints from preparation.
            refresh_started = time.monotonic()
            prepared = {job["record_key"]: job for job in jobs}
            jobs = [
                prepared[row["record_key"]] | row
                for row in _load_enrichment_rows(resume_hash, targeted_retry_only)
                if row["record_key"] in prepared
            ]
            _classify_enrichment_rows(jobs, resume_hash)
            if automatic and not force:
                jobs = job_groups.one_search_per_job(jobs, confirmed_expired)
            excluded = _handled_enrichment_exclusions(jobs, guarded)
            if candidate_phases is not None:
                candidate_phases["posting_projection_refresh_ms"] = round(
                    1000 * (time.monotonic() - refresh_started), 1
                )
    if load_timing is not None:
        load_timing["verified_candidate_details"] = candidate_phases
        load_timing["prepare_candidate_metadata_ms"] = round(
            1000 * (time.monotonic() - metadata_started), 1
        )
    admission_started = time.monotonic()

    for job in jobs:
        job["description_state"] = description_state(job)

    if inventory_only:
        # Inventory/diagnostics must not perform authoritative-reuse writes or
        # truncate before the daily selectors. Respect verified personal history
        # and the active candidate's assessments, as the UI does.
        from src.candidate_assessments import overlay_saved_scores
        from src.repositories.recommendation_repository import has_current_complete_ai_score
        with get_connection() as connection:
            if resume_hash:
                overlay_saved_scores(connection, resume_hash, jobs)
        for job in jobs:
            job["has_current_complete_ai_assessment"] = has_current_complete_ai_score(job)
        if resume_hash:
            # This attaches admission diagnostics to ALL records; the shared
            # selector still excludes hard gaps and non-target titles.
            apply_admission_gate(jobs, resume_hash, include_low_priority=True, keep_filtered_out=True)
        return [job for job in jobs if not source or job["source"].casefold() == source.casefold()]

    if resume_hash:
        jobs = apply_admission_gate(
            jobs=jobs,
            resume_hash=resume_hash,
            include_low_priority=True,
            keep_filtered_out=True,
        )

    if load_timing is not None:
        load_timing["admission_gate_ms"] = round(
            1000 * (time.monotonic() - admission_started), 1
        )
    for job in jobs:
        priority = calculate_enrichment_priority(job)
        job["enrichment_priority_score"] = priority.score
        job["enrichment_priority_tier"] = priority.tier
        job["enrichment_priority_reason"] = priority.reason

    jobs.sort(
        key=lambda job: (
            int(
                job.get("application_status") == "new"
                and job.get("title_classification") in {"STRONG_MATCH", "POSSIBLE_MATCH"}
                and classify_job_title(job.get("title")).matched_pattern is not None
                and not job.get("critical_skill_gaps")
                and int(job.get("attempt_count") or 0) == 0
                and not job.get("previous_status")
                and job.get("description_state") != "FULL_JD"
            ),
            job["enrichment_priority_score"],
            job.get("discovered_at") or datetime.min.replace(
                tzinfo=timezone.utc
            ),
            job.get("title") or "",
            job.get("company_name") or "",
        ),
        reverse=True,
    )

    selected: list[dict[str, Any]] = []
    selected_exact_keys: set[str] = set()
    selected_lensa = 0
    # P1c-1: a matched-but-unverified job with a complete description is the
    # lowest priority. It may use an otherwise unfilled slot, never displace an
    # eligible unresolved job. Ordering among all other candidates is unchanged.
    complete_matched_backfill: list[tuple[dict[str, Any], str]] = []

    for job in jobs:
        exact_key = job.get("job_group") or job["application_status_group"]

        if never_attempted_only and (job.get("previous_status") or int(job.get("attempt_count") or 0) > 0):
            continue
        # Confirmed expired postings are not retried automatically (forced runs may).
        if not force and confirmed_expired(job):
            continue
        if automatic and not force and job["far_from_home"]:
            continue
        transient_search = (
            official_status_value(job) in {OFFICIAL_SEARCH_DEFERRED, OFFICIAL_INSUFFICIENT_IDENTITY}
            or (official_status_value(job) in {OFFICIAL_ERROR, OFFICIAL_BLOCKED}
                and job.get("official_url_source") == "search")
            or paid_search_pending(job)   # P16: owed paid search is not filtered out here
        )
        if retry_official_search and not transient_search:
            continue

        if deduplicate and exact_key in selected_exact_keys:
            continue

        if (
            source
            and job["source"].casefold()
            != source.casefold()
        ):
            continue

        previous_status = job.get(
            "previous_status"
        )
        needs_description = needs_description_enrichment(
            job=job,
            minimum_words=minimum_words,
            retry_failed=retry_failed,
            force=force,
        )
        needs_official = needs_official_resolution(
            job=job,
            force=force,
        )
        if retry_official_search and transient_search and previous_status != POLICY_SKIPPED:
            needs_official = True
        job["needs_description_enrichment"] = needs_description
        job["needs_official_resolution"] = needs_official

        if not force:
            if not needs_description and not needs_official:
                continue
            if lensa_cap is not None and is_lensa(job) and selected_lensa >= lensa_cap:
                continue

        if status := excluded.get(job["record_key"]):
            # The first-attempt drain only processes rows needing a JD.
            if not never_attempted_only or (needs_description and job["description_state"] != "FULL_JD"):
                _note_handled_skip(handled_skips, job, status)
            continue

        if is_complete_matched_job(job):
            complete_matched_backfill.append((job, exact_key))
            continue

        job["enrichment_queue_rank"] = len(selected) + 1
        selected.append(job)
        selected_lensa += is_lensa(job)
        selected_exact_keys.add(exact_key)

        if len(selected) >= limit:
            break

    for job, exact_key in complete_matched_backfill:
        if len(selected) >= limit:
            break
        if deduplicate and exact_key in selected_exact_keys:
            continue
        # Backfill shares the route's Lensa cap with the main queue.
        if not force and lensa_cap is not None and is_lensa(job) and selected_lensa >= lensa_cap:
            continue
        job["enrichment_queue_rank"] = len(selected) + 1
        selected.append(job)
        selected_lensa += is_lensa(job)
        selected_exact_keys.add(exact_key)

    return selected


def is_complete_matched_job(job: dict[str, Any]) -> bool:
    """Matched-but-ownership-unverified with a complete stored description."""
    return (official_status_value(job) == OFFICIAL_MATCHED_UNVERIFIED
            and description_state(job) == "FULL_JD")


def default_enrichment_totals() -> dict[str, int]:
    return {
        "enriched": 0,
        "blocked": 0,
        "no_description": 0,
        "fetch_error": 0,
        "persistence_error": 0,
        "invalid_url": 0,
        "not_improved": 0,
        "resolution_rejected": 0,
    }


def summarize_enrichment_queue(
    jobs: list[dict[str, Any]],
) -> dict[str, int]:
    """Summarize the active enrichment batch without mutating job state."""
    attempted = sum(bool(job.get("previous_status") or job.get("attempt_count")) for job in jobs)
    return {
        "eligible_for_enrichment": len(jobs),
        "never_attempted": len(jobs) - attempted,
        "previously_attempted": attempted,
        "needs_description": sum(
            1
            for job in jobs
            if job.get("needs_description_enrichment")
        ),
        "needs_official_resolution": sum(
            1
            for job in jobs
            if job.get("needs_official_resolution")
        ),
    }


def failed_processing_result(
    job: dict[str, Any],
    error: Exception,
) -> EnrichmentProcessingResult:
    error_message = f"{type(error).__name__}: {error}"

    return EnrichmentProcessingResult(
        result=JobDescriptionResult(
            requested_url=str(job.get("apply_url") or ""),
            final_url=None,
            status="fetch_error",
            http_status=None,
            extraction_method=None,
            description="",
            word_count=0,
            error_message=error_message,
        ),
        stored_status="fetch_error",
        stored_error=error_message,
        identity_validation=None,
        official_resolution=None,
        updated=False,
    )


def safe_enrichment_log_message(value: Any) -> str:
    """Keep run diagnostics useful without URLs, credentials or log injection."""
    message = " ".join(str(value).split())
    for name, secret in os.environ.items():
        if (len(secret) >= 6 and re.search(
                r"(?:TOKEN|SECRET|PASSWORD|CREDENTIAL|API_KEY|ACCESS_KEY)", name, re.I)):
            message = message.replace(secret, "[redacted]")
    message = re.sub(r"(?i)\b(?:https?|ftp)://[^\s<>]+", "[URL omitted]", message)
    message = re.sub(
        r"(?i)\b(?:bearer|basic)\s+[^\s,;\"']+", "[authorization redacted]", message,
    )
    message = re.sub(
        r"(?i)(\b(?:authorization|proxy-authorization|api[-_ ]?key|access[-_ ]?token|"
        r"refresh[-_ ]?token|token|password|passwd|secret|credentials?)\b[\"']?\s*[:=]\s*)"
        r"(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)",
        r"\1[redacted]", message,
    )
    message = re.sub(r"\b(?:sk-[A-Za-z0-9_-]{10,}|AKIA[A-Z0-9]{16})\b", "[redacted]", message)
    return message[:1000]


def safe_posting_url_diagnostic(value: Any) -> str:
    """Display URL identity while dropping credentials and non-identity queries.

    Scheme punctuation is escaped so the normal run-log URL scrubber cannot
    discard the already-sanitized identity. No clickable credential URL escapes.
    """
    from urllib.parse import parse_qsl, urlencode, urlsplit
    from src.verified_posting_identity import JOB_ID_QUERY_PARAMETERS
    try:
        value = redact_protected_url(value)
        parsed = urlsplit(str(value or ""))
        if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
            return "<absent or malformed>"
        query = urlencode([(key, val) for key, val in parse_qsl(parsed.query)
                           if key.casefold() in JOB_ID_QUERY_PARAMETERS])
        host = parsed.hostname + (f":{parsed.port}" if parsed.port else "")
        display = f"{parsed.scheme}[:]//{host}{parsed.path}"
        if query:
            display += "?" + query
        return safe_enrichment_log_message(display)
    except (TypeError, ValueError):
        return "<absent or malformed>"


def log_identity_diagnostics(log, job: dict, url: Any, source: Any, reason: Any) -> None:
    """Explain rejected identity without mutating rows or retaining page payloads."""
    try:
        candidate_key = verified_posting_key_from_url(url)
    except (TypeError, ValueError):
        candidate_key = "<malformed>"
    log("Identity diagnostic: " + safe_enrichment_log_message(
        f"record_key={job.get('record_key')}; source={job.get('source')}; rejection={reason}"))
    log("  original apply_url=" + safe_posting_url_diagnostic(job.get("apply_url")))
    log("  candidate official_job_url=" + safe_posting_url_diagnostic(url))
    log("  official_url_source=" + safe_enrichment_log_message(source))
    for name, value in (("verified_posting_key", job.get("verified_posting_key")),
                        ("verified_posting_key_source", job.get("verified_posting_key_source")),
                        ("verified_posting_key_trust", job.get("verified_posting_key_trust")),
                        ("candidate_url_key (not proof)", candidate_key)):
        if str(value or "").startswith("official-url:"):
            value = "official-url:" + safe_posting_url_diagnostic(str(value)[len("official-url:"):])
        log("  " + name + "=" + safe_enrichment_log_message(value or "<none>"))


from src.workflow_observability import CURRENT, cli, stage, stage_counts


@stage("enrichment_batch")
def process_enrichment_batch(
    jobs: list[dict[str, Any]],
    client,
    delay_seconds: float = 0.0,
    max_seconds: float | None = None,
    emit=None,
    search_circuit=None,
    rate_limit_guard=None,
    *,
    force=False,
    route="daily enrichment",
    coverage=None,
) -> EnrichmentBatchSummary:
    """One pass through the frozen plan, sharing all run-scoped protections."""
    totals = default_enrichment_totals()
    updated_count = 0
    processed_count = 0
    processed_record_keys: list[str] = []
    source_outcomes: dict[str, dict[str, int]] = {}
    accounting = dict(paid_search_deferred=0, rate_limit_deferred=0, genuine_failures=0,
                      persistence_errors=0, other_outcomes=0)
    stopped_for_time_budget = False
    started_at = time.monotonic()
    log_lines: list[str] = []

    def log(message: str) -> None:
        message = safe_enrichment_log_message(message)
        log_lines.append(message)

        if emit:
            emit(message)

    guard = rate_limit_guard if isinstance(rate_limit_guard, RateLimitGuard) else None
    if guard is not None:
        guard.install(client)
    paused_logged = set()
    cooldown_deferrals = 0
    handled_skips = {}
    for index, job in enumerate(jobs, start=1):
        if (
            max_seconds is not None
            and time.monotonic() - started_at >= max_seconds
        ):
            stopped_for_time_budget = True
            log(
                "Stopping enrichment because the max-seconds "
                f"budget was reached after {processed_count} jobs."
            )
            break

        # A subsequent daily chunk must respect a stop from a previous one.
        # Legacy callers sample their guard after the first attempted save.
        if coverage and rate_limit_guard is not None and rate_limit_guard.stopped:
            break
        if coverage:
            client.search_request_budget.begin_turn(job["record_key"])
        if not force and skip_automatic_enrichment_dispatch(job, handled_skips):
            if coverage:
                coverage.record(job, "dispatch_policy" if job["record_key"] in handled_skips
                                else "unfinished", client.search_request_budget)
            stage_counts("enrichment_batch",handled_skips=1)
            continue
        log(
            "Enriching "
            f"{index}/{len(jobs)}: "
            f"{job.get('title') or 'Untitled job'} | "
            f"{job.get('company_name') or 'Unknown company'}"
        )
        journal_job = run_journal.set_job(job)   # reporting only (J-07): later lines name this job
        run_journal_steps.turn(job, index, len(jobs))

        try:
            options = {"search_circuit": search_circuit} if search_circuit is not None else {}
            if coverage:
                coverage.begin(job, client.search_request_budget)
            stage_counts("enrichment_batch",attempts=1)
            processed = process_enrichment_job(
                job=job,
                client=client,
                defer_description_write=True,
                **options,
            )
        except Exception as error:
            log(
                f"Processing failed for {job.get('title') or 'Untitled job'} | "
                f"{job.get('company_name') or 'Unknown company'} "
                f"[record_key={job.get('record_key')}]: {type(error).__name__}: {error}"
            )
            run_journal_steps.processing_failed(job, error)
            processed = failed_processing_result(
                job=job,
                error=error,
            )
            try:
                from src.enrichment.company_pages import settle
                settle(job)          # a page read before the failure keeps its link (J-40)
            except Exception as page_error:
                log(f"Employer page not decided [record_key={job.get('record_key')}]: {type(page_error).__name__}")

        # Per-provider events survive failures, fallbacks and cache hits. Log one
        # sanitized URL per line so the existing line limit cannot hide a result.
        import json
        for event in job.get("public_search_diagnostics", []):
            metadata = {key: value for key, value in event.items() if key != "returned_urls"}
            log("Search diagnostic: " + json.dumps(metadata))
            for decision in event["returned_urls"]:
                log("Search URL decision: " + json.dumps(decision))
        # Corporate-root requests, branding, careers links and inventory outcomes
        # were previously retained in memory only. Emit bounded, URL-sanitized
        # run-local evidence, including failed attempts, without raw HTML.
        from src.enrichment.retrieval_diagnostics import sanitize_url
        from src.workflow_diagnostics import emit as emit_diagnostic, emit_employer_trace
        from src.workflow_observability import observe_recording
        for event in job.get("employer_discovery_trace", []):
            observe_recording(emit_employer_trace, job, event)
            details = {"record_key": job.get("record_key"),
                       "url": (sanitize_url(event.get("url")) or "").replace("://", "[:]//")}
            for field in ("reason", "detail", "method", "http_status", "candidates_found", "root_source"):
                if field in event:
                    details[field] = event[field]
            for field in ("corporate_root", "corporate_url"):
                if field in event:
                    details[field] = (sanitize_url(event[field]) or "").replace("://", "[:]//")
            log("Employer chain diagnostic: " + json.dumps(details))
        result = processed.result
        stored_status = processed.stored_status
        stored_error = processed.stored_error
        identity_validation = processed.identity_validation
        source_cooldown = stored_status == RATE_LIMIT_DEFERRED
        if job.get("recovery_trace"):
            log("Recovery stages: " + " -> ".join(f"{name}={outcome}" for name, outcome in job["recovery_trace"]))

        if processed.official_resolution:
            official = processed.official_resolution
            if official.status in OFFICIAL_RETRY_STATUSES and official.status != OFFICIAL_MATCHED_UNVERIFIED:
                stage_counts("enrichment_batch", unresolved_retrieval=1)
            log(
                "Official resolution: "
                f"{official.status}; "
                f"url={official.official_job_url or '<none>'}; "
                f"reason={official.official_url_validation_reason}"
            )

        from src.enrichment.retrieval_diagnostics import format_line
        for entry in job.get("retrieval_diagnostics", []):
            # Sanitized: identity URL parts only; no HTML, cookies or secrets.
            log(safe_enrichment_log_message(format_line(entry)))

        for trace in job.get("candidate_validation_trace", []):
            if trace.get("reason") == "fetched URL lacks supported specific posting identity/provenance":
                log_identity_diagnostics(log, job, trace.get("final_url") or trace.get("url"),
                                         trace.get("official_url_source"), trace["reason"])

        source = str(job.get("source") or "unknown")
        outcomes = source_outcomes.setdefault(source, dict(
            jobs_processed=0, descriptions_updated=0, newly_recovered_complete=0, newly_verified=0,
            newly_matched=0,
        ))
        outcomes["jobs_processed"] += 1
        saved = persistence_failure = None
        deferred_by_budget = host_paused = source_cooldown_seen = search_interrupted = False
        try:
            saved = save_enrichment_attempt(
                job=job,
                result=result,
                status=stored_status,
                error_message=stored_error,
                identity_validation=identity_validation,
                official_resolution=processed.official_resolution,
                description_update=processed.pending_description,
                description_update_trusted=getattr(processed, "pending_description_trusted", False),
            )
        except Exception as error:
            # The identity guard and atomic save retain the prior attempt.
            # Do not retry the rejected result under a fetch-error disguise.
            persistence_failure = error
            totals["persistence_error"] += 1
            accounting["persistence_errors"] += 1
            if guard is not None:
                guard.put_off["persistence_error"] += 1
            if coverage:
                coverage.record(job, "persistence_error", client.search_request_budget)
            if stored_status == "fetch_error":
                totals["fetch_error"] += 1
            outcome = "rejected" if isinstance(error, ValueError) else "failed"
            observe_recording(emit_diagnostic, job, kind="Persistence",
                              stage="save_enrichment_attempt", outcome=outcome,
                              reason="save rejected or failed; prior state retained",
                              url=processed.official_resolution.official_job_url if processed.official_resolution else None)
            if processed.official_resolution:
                official = processed.official_resolution
                log_identity_diagnostics(log, job, official.official_job_url,
                                         official.official_url_source, error)
            log(
                f"Persistence {outcome} for {job.get('title') or 'Untitled job'} | "
                f"{job.get('company_name') or 'Unknown company'} "
                f"[record_key={job.get('record_key')}]: {type(error).__name__}: {error}"
            )
        else:
            updated = bool(saved and saved.description_updated)
            if saved:
                stage_counts("enrichment_batch", committed_enrichment=1)
                if job.get("reused_description") and updated:
                    stage_counts("enrichment_batch",reused_description=1)
                stored_status = saved.status
                outcomes["descriptions_updated"] += updated
                outcomes["newly_recovered_complete"] += saved.newly_recovered_complete
                outcomes["newly_verified"] += saved.newly_verified
                outcomes["newly_matched"] += saved.newly_matched
            updated_count += updated
            if source_cooldown and not updated:
                stored_status = RATE_LIMIT_DEFERRED   # reported as the deferral it is
            source_cooldown_seen = bool(source_cooldown and not updated)
            host_paused = bool(job.get("paused_hosts"))
            if host_paused:
                log("Deferred, not failed: waiting for rate-limited host(s) " + ", ".join(job["paused_hosts"]))
            elif job.get("skipped_guesses"):
                log("Not deferred: went on without rate-limited board(s) that were only a guess: "
                    + ", ".join(job["skipped_guesses"]))
            if source_cooldown and not updated and not host_paused:
                cooldown_deferrals += 1
                if guard is not None:
                    guard.defer_linkedin(job["record_key"])
            interruption = job.get("public_search_interruption")
            search_interrupted = bool(job.get("original_alert_withheld") or interruption == "interrupted") and not updated
            totals[stored_status] = totals.get(stored_status, 0) + 1
            official = processed.official_resolution
            deferred_by_budget = interruption == "budget" and not has_established_link(official) or (
                bool(official) and paid_search_budget_deferral(
                    getattr(official, "status", None), getattr(official, "official_url_validation_reason", None)))
            bucket = ("paid_search_deferred" if deferred_by_budget else
                      "rate_limit_deferred" if source_cooldown or host_paused else
                      "genuine_failures" if stored_status in FAILED_STATUSES and not search_interrupted else
                      "other_outcomes")
            accounting[bucket] += 1
            if guard is not None:
                guard.descriptions[source] += int(updated)
                if has_established_link(official):
                    from src.run_summary import board_name
                    # An unverified match has no official link yet; its page is where it was read.
                    page = getattr(official, "description_result", None)
                    guard.boards[board_name(official.official_job_url or getattr(page, "final_url", None)
                                            or getattr(page, "requested_url", None))] += 1
                guard.put_off[{"paid_search_deferred": "pending_paid_search",
                               "rate_limit_deferred": "host_cooldown"}.get(bucket, "")] += 1
            if coverage:
                if deferred_by_budget:
                    disposition = "pending_paid_search"
                elif host_paused or source_cooldown and not updated:
                    disposition = "host_cooldown"
                elif search_interrupted or (official and official.status == OFFICIAL_SEARCH_DEFERRED
                                            and not str(official.official_url_validation_reason).startswith(
                                                GUESSED_BOARD_OWED)):
                    disposition = "provider_deferred"
                elif saved and saved.pending_search_retained:
                    disposition = "pending_paid_search"
                elif saved and (updated or saved.newly_verified or saved.newly_matched):
                    disposition = "completed"
                elif stored_status == POLICY_SKIPPED:
                    disposition = "dispatch_policy"
                elif stored_status in FAILED_STATUSES or (
                        official and official.status in OFFICIAL_RETRY_STATUSES - {OFFICIAL_MATCHED_UNVERIFIED}):
                    disposition = "unsuccessful"
                else:
                    disposition = "completed"
                coverage.record(job, disposition, client.search_request_budget,
                                recovered=bool(saved and saved.newly_recovered_complete))
            if deferred_by_budget:
                log("Paid search deferred: search budget exhausted; pending, not failed "
                    + ("(repeated deferral with nothing new retrieved: nothing written)" if saved is None else
                       f"({'description updated, ' if updated else ''}no attempt counted, no cooldown)"))
            log(
                f"Status: {stored_status}; "
                f"words: {result.word_count}; "
                f"updated: {'yes' if updated else 'no'}"
            )
        run_journal_steps.enrichment_done(   # reporting only (J-07)
            job, processed, saved, stored_status, persistence_error=persistence_failure,
            deferred_by_budget=deferred_by_budget, host_paused=host_paused, source_cooldown=source_cooldown_seen,
            search_interrupted=search_interrupted)
        run_journal.clear_job(journal_job)
        processed_count += 1
        if guard is not None:
            guard.jobs_processed += 1
        processed_record_keys.append(job["record_key"])

        for row in guard.report() if guard is not None else ():
            if row["host"] not in paused_logged:
                paused_logged.add(row["host"])
                log(f"HTTP 429 from {row['host']} ({row['platform']}): {row['pause']}; other hosts continue")
        if rate_limit_guard is not None and rate_limit_guard.stopped:
            log("Stopping enrichment after excessive rate limiting: different hosts answered HTTP 429 "
                "close together; completed attempts are saved.")
            break

        if (
            index < len(jobs)
            and delay_seconds > 0
        ):
            time.sleep(delay_seconds)

    cooldown = getattr(client, "linkedin_cooldown", None)
    if cooldown is not None and (cooldown.rate_limited or cooldown.skipped):
        log(cooldown.summary() + f"; jobs deferred without a failed attempt: "
            f"{cooldown_deferrals}")
    if guard is not None:
        from src.workflow_diagnostics import emit_rate_limited_host
        from src.workflow_observability import observe
        for line in guard.lines():
            log(line)
        for row in guard.report():
            observe(emit_rate_limited_host, row)
    for source, counts in sorted(source_outcomes.items()):
        log(f"Source recovery outcomes for {source} "
            f"| processed {counts['jobs_processed']} "
            f"| descriptions updated {counts['descriptions_updated']} "
            f"| newly complete {counts['newly_recovered_complete']} "
            f"| newly verified {counts['newly_verified']} "
            f"| newly matched (not verified) {counts['newly_matched']}")
    if handled_skips:
        log("Automatic handled-posting skips before dispatch: "
            + str(handled_skip_diagnostics(handled_skips, route)))
    return EnrichmentBatchSummary(
        jobs_selected=len(jobs),
        jobs_processed=processed_count,
        descriptions_updated=updated_count,
        totals=totals,
        stopped_for_time_budget=stopped_for_time_budget,
        elapsed_seconds=time.monotonic() - started_at,
        log_lines=tuple(log_lines),
        persistence_error=totals["persistence_error"],
        source_outcomes=source_outcomes,
        processed_record_keys=tuple(processed_record_keys),
        accounting=accounting,
    )


def _official_resolution_verified_key_metadata(
    official_resolution: OfficialJobResolutionResult | None,
    ownership_validated: bool = False,
) -> tuple[str | None, str | None, float | None, datetime | None]:
    if (
        not official_resolution
        or official_resolution.status != OFFICIAL_FOUND_VERIFIED
        or not official_resolution.official_job_url
    ):
        return None, None, None, None

    key = verified_posting_key_from_url(
        official_resolution.official_job_url
    )

    if not key:
        return None, None, None, None

    source = VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED
    if str(official_resolution.official_url_source or "") == "source_redirect":
        source = VERIFIED_KEY_SOURCE_SOURCE_REDIRECT_VERIFIED
    if ownership_validated:
        # Only a claim re-checked at save time (ownership_validated_for_save)
        # produces an ownership-grade key. An attestation string alone does not.
        source = VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP

    return (
        key,
        source,
        official_resolution.official_url_confidence,
        official_resolution.official_url_resolved_at,
    )


def _direct_source_verified_key_metadata(
    job: dict[str, Any],
) -> tuple[str | None, str | None, float | None, datetime | None]:
    source = direct_source_verified_key_source(job)

    if not source:
        return None, None, None, None

    key = direct_source_url_verified_key(job)

    if not key:
        return None, None, None, None

    return (
        key,
        source,
        1.0,
        datetime.now(timezone.utc),
    )


def _accepted_result_verified_key_metadata(
    result: JobDescriptionResult,
    final_status: str,
    identity_validation: JobIdentityValidation | None,
) -> tuple[str | None, str | None, float | None, datetime | None]:
    if (
        final_status != "enriched"
        or not result.final_url
        or not is_known_official_or_ats_url(result.final_url)
    ):
        return None, None, None, None

    if identity_validation is None or not identity_validation.accepted:
        return None, None, None, None

    key = verified_posting_key_from_url(result.final_url)

    if not key:
        return None, None, None, None

    return (
        key,
        VERIFIED_KEY_SOURCE_ACCEPTED_DIRECT_CANDIDATE,
        identity_validation.confidence,
        datetime.now(timezone.utc),
    )


def verified_key_metadata_for_save(
    job: dict[str, Any],
    result: JobDescriptionResult,
    final_status: str,
    identity_validation: JobIdentityValidation | None,
    official_resolution: OfficialJobResolutionResult | None,
    ownership_validated: bool = False,
    preserved_record: dict[str, Any] | None = None,
) -> tuple[str | None, str | None, datetime | None, float | None, str | None]:
    """Return trusted key metadata that is safe to persist for reuse.

    ``preserved_record`` is the record's own PERSISTED verification of this same
    posting (prior_persisted_verification); its metadata is kept exactly.
    """
    stored_key = str(job.get("verified_posting_key") or "").strip()
    if preserved_record is not None:
        # Forward-only preservation: never upgraded or refreshed, and never
        # taken from the caller's dictionary.
        return (
            str(preserved_record.get("verified_posting_key") or "").strip(),
            str(preserved_record.get("verified_posting_key_source") or "").strip(),
            as_utc_datetime(preserved_record.get("verified_posting_key_verified_at")),
            preserved_record.get("verified_posting_key_confidence"),
            VERIFIED_KEY_TRUST_TRUSTED,
        )
    # A matched-but-ownership-unverified ATS posting FOUND BY DISCOVERY OR SEARCH
    # never yields key evidence, under any provenance label. The record's own
    # source link or its redirect (official_url_source == "source_redirect")
    # remains source-specific posting identity; it is never ownership evidence.
    matched = bool(official_resolution is not None
                   and official_resolution.status == OFFICIAL_MATCHED_UNVERIFIED
                   and official_resolution.official_url_source != "source_redirect")
    evidence_candidates = (
        _official_resolution_verified_key_metadata(official_resolution, ownership_validated),
        _direct_source_verified_key_metadata(job),
        (None, None, None, None) if matched else _accepted_result_verified_key_metadata(
            result=result,
            final_status=final_status,
            identity_validation=identity_validation,
        ),
    )

    for key, source, confidence, verified_at in evidence_candidates:
        compatible_key = _compatible_verified_key(
            stored_key,
            str(key or ""),
        )

        if compatible_key and source:
            return (
                compatible_key,
                source,
                verified_at or datetime.now(timezone.utc),
                confidence,
                VERIFIED_KEY_TRUST_TRUSTED,
            )

    if stored_key and stored_verified_key_is_trusted(job):
        return (
            stored_key,
            str(job.get("verified_posting_key_source") or "").strip(),
            as_utc_datetime(job.get("verified_posting_key_verified_at"))
            or datetime.now(timezone.utc),
            job.get("verified_posting_key_confidence"),
            VERIFIED_KEY_TRUST_TRUSTED,
        )

    return None, None, None, None, None


def _validate_official_identity_for_save(
    job: dict[str, Any],
    result: JobDescriptionResult,
    identity_validation: JobIdentityValidation | None,
    resolution: OfficialJobResolutionResult | None,
) -> JobIdentityValidation | None:
    """Check verified identity before opening a connection or replacing a row."""
    if resolution is not None and resolution.status == OFFICIAL_MATCHED_UNVERIFIED:
        return _validate_matched_posting_for_save(job, result, identity_validation, resolution)
    if resolution is None or resolution.status != OFFICIAL_FOUND_VERIFIED:
        return identity_validation

    from src.enrichment.verified_identity_recovery import supported_specific_posting_key

    url = resolution.official_job_url
    stored_url = str(job.get("official_job_url") or "").strip()
    # The preservation exception requires the ACTUAL persisted verification of
    # this same specific posting (re-checked again inside the save transaction).
    # Read lazily: only when that exception is actually being considered.
    _prior: list[bool] = []

    def stored_trusted_same_posting() -> bool:
        if not _prior:
            # Both are required: the caller's record claims this verification
            # (a stale dict can only refuse) AND the persisted record confirms it
            # (a dict alone never establishes or preserves anything).
            claimed = persisted_same_posting_verification(job, url)
            _prior.append(claimed and prior_persisted_verification(job, url) is not None)
        return _prior[0]

    allow_employer = resolution.official_url_source == "employer" or stored_trusted_same_posting()
    try:
        key = supported_specific_posting_key(url, allow_employer=allow_employer)
    except (TypeError, ValueError) as error:
        raise ValueError("Verified official posting URL is malformed") from error
    if not key:
        raise ValueError("Verified official identity requires a specific official posting URL")
    if verification_requires_registry(job, resolution):
        # Forward-only: a stored verification may re-save its OWN posting
        # (history is preserved, never upgraded); it cannot vouch for another.
        if not ownership_validated_for_save(job, resolution) and not stored_trusted_same_posting():
            raise OwnershipEvidenceError(
                "Employer ownership of this posting is not backed by current registry authority; "
                "FOUND_VERIFIED cannot be persisted")
    from src.verified_posting_identity import (
        EMPLOYER_POSTING_HOST_BASIS, employer_posting_path_id, fetched_posting_scope_valid,
    )
    from src.enrichment.employer_careers import remember_verified_careers
    proof = resolution.employer_provenance or job.get('employer_careers_provenance')
    if not proof and stored_trusted_same_posting():
        proof = remember_verified_careers(job)
    if result.status == 'enriched':
        # These employer candidates must retain their provenance. The shared
        # validator decides which proof requires the stricter host-scope check.
        missing_employer_proof = (resolution.official_url_source == 'employer'
                                  and employer_posting_path_id(url) and not ats_type_for_url(url)
                                  and not proof)
        if missing_employer_proof or not fetched_posting_scope_valid(url, result, proof):
            raise ValueError('Fetched posting requisition/tenant or employer provenance is missing or conflicting')
        if proof and proof.get('basis') == EMPLOYER_POSTING_HOST_BASIS:
            from src.enrichment.job_identity import compare_posting_evidence
            if compare_posting_evidence(job, result)['requisition_conflict']:
                raise ValueError('Verified employer posting conflicts with the original requisition')

    validations = (identity_validation, resolution.identity_validation)
    if any(validation is not None and not validation.accepted for validation in validations):
        raise ValueError("Rejected identity cannot persist FOUND_VERIFIED")

    stored_key = str(job.get("verified_posting_key") or "").strip()
    if ((stored_key and stored_key != key)
            or str(job.get("verified_posting_key_trust") or "").strip().casefold() == "conflict"):
        raise ValueError("Verified posting identity conflicts with existing metadata")

    if stored_url and official_status_value(job) == OFFICIAL_FOUND_VERIFIED:
        try:
            stored_url_key = verified_posting_key_from_url(stored_url)
        except (TypeError, ValueError) as error:
            raise ValueError("Stored official posting URL is malformed") from error
        if stored_url_key != key or not same_specific_posting(stored_url, url):
            raise ValueError("Verified posting identity conflicts with existing official URL")

    if result.status == "enriched" and result.final_url:
        result_key = verified_posting_key_from_url(result.final_url)
        if result_key and (result_key != key or not same_specific_posting(result.final_url, url)):
            raise ValueError("Verified posting identity conflicts with fetched posting URL")

    # A retrieval failure cannot revoke an independently established matching
    # identity. It also cannot establish one: the persisted record decides.
    if result.status != "enriched" and stored_trusted_same_posting():
        return None

    # Recompute only from resolved posting metadata, never discovery hints or
    # the original employer/title substituted for missing resolved fields.
    fetched = resolution.description_result or result
    validation = validate_job_identity(
        company_aliases=registry_alias_keys(job, resolution.resolved_company),
        original_title=job.get("title"),
        original_company=job.get("company_name"),
        original_location=job.get("location"),
        resolved_title=resolution.resolved_title,
        resolved_company=resolution.resolved_company,
        resolved_location=resolution.resolved_location,
        resolved_location_source=(
            result.resolved_location_source
            if result.resolved_location == resolution.resolved_location else None
        ),
        trusted_original_posting_key=scoped_original_identity_key(job, url),
        resolved_posting_key=key,
        resolved_description=fetched.description if fetched.status == "enriched" else None,
    )
    if not validation.accepted:
        raise ValueError("Verified official identity lacks acceptable independent evidence: "
                         + validation.reason)
    return validation


def _validate_matched_posting_for_save(
    job: dict[str, Any],
    result: JobDescriptionResult,
    identity_validation: JobIdentityValidation | None,
    resolution: OfficialJobResolutionResult,
) -> JobIdentityValidation | None:
    """A matched posting: same job on an ATS posting, ownership not attested."""
    from src.enrichment.verified_identity_recovery import supported_specific_posting_key
    from src.verified_posting_identity import (
        ats_company_agrees, fetched_posting_scope_valid, is_ats_hosted_posting,
    )
    fetched = resolution.description_result or result
    url = fetched.final_url or ""
    if resolution.official_job_url:
        raise ValueError("A matched-but-unverified posting cannot carry an official URL")
    from src.enrichment import named_website
    if resolution.official_url_source == named_website.SOURCE or resolution.named_website:
        # J-22: on the company website that JobRight names. Every check runs again on the page itself.
        accepted = resolution.identity_validation
        if resolution.employer_provenance or resolution.ownership_attestation or accepted is None or not accepted.accepted:
            raise ValueError("A posting on the website that JobRight names is matched only, on its own accepted identity")
        if reason := named_website.rejection(job, fetched, resolution.named_website):
            raise ValueError("The posting is not this job on the website that JobRight names: " + reason)
        return identity_validation or accepted
    if (not is_ats_hosted_posting(url) or not supported_specific_posting_key(url)
            or not fetched_posting_scope_valid(url, fetched, None)):
        raise ValueError("A matched posting requires a specific ATS-hosted posting URL")
    from src.enrichment import short_company_names
    if not registry_company_agrees(job, fetched) and not short_company_names.agrees(job, fetched, resolution.linked_board):
        raise ValueError("A matched posting requires exact agreement with the ATS-reported company")
    # Geography alone never establishes a match, but an explicit conflict with the
    # original, or contradictory evidence in the fetched posting itself, prevents one.
    geography, geography_reason = geographic_compatibility(
        job.get("location"), fetched.resolved_location, fetched.resolved_location_source,
        fetched.description)
    if geography == "mismatch":
        raise ValueError("A matched posting cannot conflict with the original posting geography: "
                         + geography_reason)
    if geography == "disputed":
        raise ValueError("A matched posting requires undisputed posting geography: " + geography_reason)
    validations = [v for v in (identity_validation, resolution.identity_validation) if v is not None]
    if not validations or any(not v.accepted for v in validations):
        raise ValueError("Rejected identity cannot persist a matched posting")
    return identity_validation or resolution.identity_validation


def matched_posting_invalidated(result, final_status, matched_url):
    """Credible evidence against a stored matched posting (not a transient failure).

    The same posting was refetched and rejected (identity/company), or the same
    posting is gone (HTTP 404/410). Search deferral, blocks, timeouts and
    'nothing found' are not invalidation.
    """
    if final_status == "resolution_rejected":
        return True
    same = bool(matched_url and result.final_url and same_specific_posting(result.final_url, matched_url))
    return same and result.http_status in {404, 410}


def save_enrichment_attempt(
    job: dict[str, Any],
    result: JobDescriptionResult,
    status: str | None = None,
    error_message: str | None = None,
    identity_validation: JobIdentityValidation | None = None,
    official_resolution: OfficialJobResolutionResult | None = None,
    description_update: JobDescriptionResult | None = None,
    description_update_trusted: bool = False,
) -> EnrichmentSaveOutcome | None:
    from src import closed_jobs
    closed_jobs.record_enrichment_pages(job, official_resolution)
    from src.enrichment import company_pages, readable_copies
    if job.get("paid_search_completed"):
        # Before anything can end this save early: an answered search is never paid for again.
        readable_copies.record_search(job["record_key"])
    company_pages.record_employer_page(job)     # J-40: also when the rest of this save ends early or fails
    final_status = status or result.status
    alert_withheld = bool(job.get("original_alert_withheld"))
    if official_resolution is None and (
            alert_withheld or (final_status == POLICY_SKIPPED and not job.get("employer_stages_ran")
                               and not job.get("alert_gate_observed"))):
        # No source request completed and no employer work ran.
        return None
    source_cooldown = final_status == RATE_LIMIT_DEFERRED
    if source_cooldown:
        if official_resolution is None or not (public_search_concluded(job, official_resolution)):
            # LinkedIn was not contacted: write nothing, so the job keeps its
            # prior state, attempt count and eligibility for a later run.
            return None
        # R-01: the employer stages and public search are finished and saved, so
        # they are not repeated (or paid for) again. Only the alert is owed: not
        # a failed description attempt. A stored rejection keeps protecting the
        # rejected text.
        previous = str(job.get("previous_status") or "")
        final_status = previous if previous in {"resolution_rejected", "enriched"} else ALERT_NOT_REQUESTED
    # P16: the paid-search budget, not retrieval, stopped this job. The free
    # stages' genuine results are saved; the attempt counter, any earlier
    # official outcome and its retry time are not changed.
    budget_deferred = bool(official_resolution) and paid_search_budget_deferral(
        getattr(official_resolution, "status", None),
        getattr(official_resolution, "official_url_validation_reason", None))
    # R-01: the original alert waits for public search, so any unfinished search
    # is owed work. When this run established no link it is stored exactly like a
    # budget deferral; a link found by a free stage is saved with the owed search.
    search_owed = budget_deferred or bool(job.get("public_search_owed"))
    budget_deferred = budget_deferred or (search_owed and official_resolution is not None
                                          and official_resolution.status not in {
                                              OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED})
    if budget_deferred and job.get("paid_search_redeferred") and description_update is None:
        # A resumed job found search still unaffordable and retrieved nothing
        # new: write nothing. The attempt row, pending_since, last_deferred_at,
        # deferral_count and both stage times stand (reported in the run log).
        return None
    identity_validation = _validate_official_identity_for_save(
        job, result, identity_validation, official_resolution,
    )
    found_verified = bool(official_resolution and official_resolution.status == OFFICIAL_FOUND_VERIFIED)
    # A transient failure (no fetched identity this time) only preserves; it
    # never writes or upgrades an ownership label.
    ownership_entry_id = (ownership_registry_entry_for_save(job, official_resolution)
                          if identity_validation is not None else None)
    ownership_validated = ownership_entry_id is not None
    ownership_link = ownership_entry_id
    # Preservation basis: FOUND_VERIFIED through a transient failure, or on an
    # registry-dependent posting without validated ownership. Only the record's own
    # persisted verification of this same posting may be preserved.
    preservation = bool(found_verified and (identity_validation is None or (
        not ownership_validated and verification_requires_registry(job, official_resolution))))
    preserved_record = (prior_persisted_verification(job, official_resolution.official_job_url)
                        if preservation else None)
    if preservation and preserved_record is None:
        raise OwnershipEvidenceError("No persisted verification of this same posting to preserve; "
                                     "FOUND_VERIFIED cannot be established here")
    if description_update is not None:
        description_update_trusted = validate_description_update(
            job, description_update, official_resolution, identity_validation, description_update_trusted)
    description_covered = description_update_covered(description_update, official_resolution)
    # The page that supplied the saved text. A description added by a later stage
    # keeps its own provenance; it never borrows the verified posting's label.
    linked = getattr(official_resolution, "description_result", None)
    supplement = bool(
        description_update is not None and official_resolution is not None
        and official_resolution.status in {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED}
        and not description_covered
        and not (linked is not None and linked.description == description_update.description))
    supplied = description_update if supplement else result
    previous_attempt_count = int(
        job.get("attempt_count") or 0
    )

    if (final_status == "enriched"
            and is_unsafe_linkedin_posting_redirect(
                job.get("apply_url") or supplied.requested_url, supplied.final_url
            )):
        raise ValueError(
            "Cannot persist an enriched description from an expired, generic, "
            "or different LinkedIn posting redirect"
        )

    final_error = redact_protected_urls_in_text(
        error_message
        if error_message is not None
        else result.error_message
    )
    if job.get("alert_gate"):
        # R-01: what the alert URL was seen to open outlives runs that do not read it.
        final_error = with_alert_gate(final_error, job["alert_gate"])

    (
        verified_posting_key,
        verified_posting_key_source,
        verified_posting_key_verified_at,
        verified_posting_key_confidence,
        verified_posting_key_trust,
    ) = verified_key_metadata_for_save(
        job=job,
        result=result,
        final_status=final_status,
        identity_validation=identity_validation,
        official_resolution=official_resolution,
        ownership_validated=ownership_validated,
        preserved_record=preserved_record,
    )
    if official_resolution and official_resolution.status == OFFICIAL_FOUND_VERIFIED:
        if (verified_posting_key != verified_posting_key_from_url(official_resolution.official_job_url)
                or not verified_key_metadata_is_trusted(
                    verified_posting_key_source, verified_posting_key_trust)):
            raise ValueError("FOUND_VERIFIED requires matching trusted posting identity metadata")
    stored_description_hash = (
        (None if supplement else job.get("description_hash"))
        or description_hash(supplied.description)
        or None
    )
    # An unsuccessful official search did not supply this description.
    # Keep the fetched source's extraction provenance instead of incorrectly
    # labelling a source-page JD as "search".
    if found_verified and (description_update is None or description_covered):
        # Preserve the explicit trusted provenance marker used by verified
        # direct refetches and other authoritative reuse paths.
        description_source = (
            job.get("description_source")
            or official_resolution.official_url_source
            or result.extraction_method
        )
    elif (official_resolution and official_resolution.status == OFFICIAL_MATCHED_UNVERIFIED
            and description_update is not None and not supplement):
        # Explicitly unverified provenance: never ranked as official evidence.
        description_source = DESCRIPTION_SOURCE_MATCHED_UNVERIFIED
    else:
        # A failed official search never supplied a newly saved source JD.
        description_source = (
            (supplied.extraction_method if final_status == "enriched" else None)
            or job.get("description_source")
            or supplied.extraction_method
        )
    posting_status = job.get("posting_status") or "unknown"
    reused_description = bool(job.get("reused_description"))

    from src.description_attachment import (
        ensure_attachment_table, supersede_attachment, unverified_write_guard_sql,
    )
    official_values = [
        getattr(official_resolution, field) if official_resolution else None
        for field in ("official_job_url", "status", "official_url_source", "official_url_resolved_at",
                      "official_url_confidence", "official_url_validation_reason", "resolved_title",
                      "resolved_company")
    ] + [location_to_save(official_resolution) if official_resolution else None]
    key_values = [verified_posting_key, verified_posting_key_source, verified_posting_key_verified_at,
                  verified_posting_key_confidence, verified_posting_key_trust]
    # Attempt columns that carry the matched posting's evidence (the matched URL
    # lives in final_url; the UI reads it as resolved_candidate_url).
    attempt_evidence = [
        result.final_url, result.resolved_title, result.resolved_company, location_to_save(result),
        identity_validation.confidence if identity_validation else None,
        identity_validation.title_similarity if identity_validation else None,
        identity_validation.company_similarity if identity_validation else None,
        identity_validation.reason if identity_validation else None,
    ]
    description_updated = newly_recovered_complete = saved_complete = False
    with get_connection() as connection:
        if description_update is not None:
            ensure_attachment_table(connection)
        ensure_pending_paid_search_table(connection)
        connection.execute("BEGIN TRANSACTION")
        try:
            _ensure_ownership_link_column(connection)
            previous_official = connection.execute(
                """SELECT official_url_status, official_job_url, official_url_source,
                          official_url_resolved_at, official_url_confidence,
                          official_url_validation_reason, official_resolved_title,
                          official_resolved_company, official_resolved_location,
                          verified_posting_key, verified_posting_key_source,
                          verified_posting_key_verified_at, verified_posting_key_confidence,
                          verified_posting_key_trust,
                          final_url, resolved_candidate_title, resolved_candidate_company,
                          resolved_candidate_location, identity_confidence, title_similarity,
                          company_similarity, identity_validation_reason, description_source,
                          ownership_registry_entry_id
                   FROM job_enrichment_attempts WHERE record_key = ?""",
                [job["record_key"]],
            ).fetchone()
            previous_official_status = previous_official[0] if previous_official else None
            attempt_count = previous_attempt_count + 1
            unfinished_lookup = getattr(official_resolution, "status", None) == OFFICIAL_SEARCH_DEFERRED
            if final_status == POLICY_SKIPPED or search_owed or source_cooldown or alert_withheld or unfinished_lookup:
                # A policy skip, an unfinished public search or a source cooldown
                # keeps the persisted counter (read in this transaction).
                prior_count = connection.execute(
                    "SELECT attempt_count FROM job_enrichment_attempts WHERE record_key = ?",
                    [job["record_key"]],
                ).fetchone()
                attempt_count = int(prior_count[0] or 0) if prior_count else 0
            if alert_withheld and previous_official and (official_resolution is None or official_resolution.status
                                                         not in {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED}):
                attempt_evidence = list(previous_official[14:22])   # no page was requested
            if budget_deferred:
                # P16: a budget deferral is not an official outcome. The earlier
                # outcome (none, NOT_FOUND, BLOCKED, MATCHED, FOUND_VERIFIED, ...),
                # its reason, time, identity and ownership evidence are kept as
                # persisted; pending_paid_search records the owed search. Genuine
                # evidence that invalidates a matched posting still applies.
                prior_status = official_status_value({"official_url_status": previous_official_status})
                invalidated = (prior_status == OFFICIAL_MATCHED_UNVERIFIED
                               and matched_posting_invalidated(result, final_status, previous_official[14]))
                if (official_resolution.status == OFFICIAL_AMBIGUOUS
                        and (invalidated or prior_status not in {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED})):
                    pass   # the employer stages' own finding, recorded beside the owed search
                elif prior_status and not invalidated:
                    official_values = [previous_official[1], previous_official[0], *previous_official[2:9]]
                    key_values = list(previous_official[9:14])
                    ownership_link = previous_official[23]
                    if prior_status == OFFICIAL_MATCHED_UNVERIFIED:
                        attempt_evidence = list(previous_official[14:22])
                        description_source = previous_official[22]
                else:
                    official_values = [None] * 9
            elif official_resolution is None and previous_official_status and job.get("official_outcome_unchanged"):
                # R-01: only the alert was read; the completed employer and search
                # outcome, its time and its evidence stand.
                official_values = [previous_official[1], previous_official[0], *previous_official[2:9]]
                key_values = list(previous_official[9:14])
                ownership_link = previous_official[23]
                if official_status_value({"official_url_status": previous_official_status}) == OFFICIAL_MATCHED_UNVERIFIED:
                    attempt_evidence = list(previous_official[14:22])
            elif (official_resolution is not None
                    and official_resolution.status == OFFICIAL_MATCHED_UNVERIFIED
                    and official_status_value({"official_url_status": previous_official_status})
                    == OFFICIAL_FOUND_VERIFIED):
                # Forward-only: never demote or rewrite a stored verification.
                # Read in this transaction, so a concurrent verification wins.
                official_values = [previous_official[1], previous_official[0], *previous_official[2:9]]
                key_values = list(previous_official[9:14])
                ownership_link = previous_official[23]
            elif preservation:
                # Re-check the prior state INSIDE the transaction: only the
                # record's own persisted verification of this same posting is
                # preserved, with its persisted provenance and timestamps.
                prior = dict(official_url_status=previous_official[0] if previous_official else None,
                             official_job_url=previous_official[1] if previous_official else None,
                             verified_posting_key=previous_official[9] if previous_official else None,
                             verified_posting_key_source=previous_official[10] if previous_official else None,
                             verified_posting_key_trust=previous_official[13] if previous_official else None)
                if not persisted_same_posting_verification(prior, official_resolution.official_job_url):
                    raise OwnershipEvidenceError("The persisted verification changed before this save")
                official_values = [previous_official[1], previous_official[0], *previous_official[2:9]]
                key_values = list(previous_official[9:14])
                # Historical same-record preservation keeps its own link; it
                # never renews or creates ownership evidence.
                ownership_link = previous_official[23]
            elif (official_status_value({"official_url_status": previous_official_status})
                    == OFFICIAL_MATCHED_UNVERIFIED
                    and (official_resolution is None
                         or official_resolution.status not in {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED})
                    and not matched_posting_invalidated(result, final_status, previous_official[14])):
                # A transient unsuccessful ownership retry (deferred search,
                # blocked/failed fetch, nothing found) does not erase the matched
                # posting, its description or its lowest-priority treatment. The
                # cooldown restarts from this attempt; budgets are unchanged.
                retried_at = (official_resolution.official_url_resolved_at
                              if official_resolution is not None else previous_official[3])
                official_values = [previous_official[1], previous_official[0], previous_official[2], retried_at,
                                   *previous_official[4:9]]
                key_values = list(previous_official[9:14])
                attempt_evidence = list(previous_official[14:22])
                description_source = previous_official[22]
                ownership_link = previous_official[23]
            source_page = company_pages.source_address(description_update) if description_update is not None else None
            if readable_copies.is_copy(description_update):
                description_source, source_page = company_pages.description_origin(job, description_update)   # whatever link is kept
            if ownership_entry_id is not None:
                # Re-check registry authority INSIDE the write transaction: an
                # entry that expired, was contradicted or quarantined since
                # selection cannot authorize this ownership label.
                if ownership_registry_entry_for_save(
                        job, official_resolution, connection=connection) != ownership_entry_id:
                    raise OwnershipEvidenceError("Registry ownership evidence is no longer authoritative")
            persisted_official_status = connection.execute(
                """
                INSERT OR REPLACE INTO job_enrichment_attempts (
                    record_key,
                    source,
                    requested_url,
                    final_url,
                    status,
                    http_status,
                    extraction_method,
                    description_word_count,
                    error_message,
                    resolved_candidate_title,
                    resolved_candidate_company,
                    resolved_candidate_location,
                    identity_confidence,
                    title_similarity,
                    company_similarity,
                    identity_validation_reason,
                    official_job_url,
                    official_url_status,
                    official_url_source,
                    official_url_resolved_at,
                    official_url_confidence,
                    official_url_validation_reason,
                    official_resolved_title,
                    official_resolved_company,
                    official_resolved_location,
                    verified_posting_key,
                    verified_posting_key_source,
                    verified_posting_key_verified_at,
                    verified_posting_key_confidence,
                    verified_posting_key_trust,
                    description_hash,
                    description_source,
                    posting_status,
                    matched_prior_record_key,
                    matched_prior_source,
                    reused_description,
                    attempt_count,
                    ownership_registry_entry_id,
                    last_attempted_at
                )
                VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?,
                    CURRENT_TIMESTAMP
                )
                RETURNING official_url_status
                """,
                [
                    job["record_key"],
                    job["source"],
                    redact_protected_url(result.requested_url),
                    redact_protected_url(attempt_evidence[0]),
                    final_status,
                    result.http_status,
                    supplied.extraction_method,
                    supplied.word_count,
                    final_error,
                    *attempt_evidence[1:],
                    *official_values,
                    *key_values,
                    stored_description_hash,
                    description_source,
                    posting_status,
                    job.get("matched_prior_record_key"),
                    job.get("matched_prior_source"),
                    reused_description,
                    attempt_count,
                    # Linkage only accompanies an ownership-grade label actually written.
                    ownership_link if key_values[1] == VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP else None,
                ],
            ).fetchone()[0]

            if description_update is not None:
                previous_description = connection.execute(
                    "SELECT description FROM raw_jobs WHERE record_key = ?", [job["record_key"]],
                ).fetchone()
                # Final write recheck: an active user paste is replaced only by
                # an identity-verified official description, even when this job
                # dict was loaded before the paste was saved.
                saved_description = connection.execute(
                    f"""
                    UPDATE raw_jobs SET
                        description = ?,
                        description_updated_at = CURRENT_TIMESTAMP
                    WHERE record_key = ?
                      AND {unverified_write_guard_sql()}
                    RETURNING description
                    """,
                    [description_update.description, job["record_key"],
                     bool(description_update_trusted)],
                ).fetchone()
                if saved_description is not None:
                    company_pages.save_link(connection, job["record_key"], source_page)     # J-40: every source
                    description_updated = previous_description[0] != saved_description[0]
                    saved_complete = assess_description_quality(saved_description[0]).full_jd
                    newly_recovered_complete = (
                        description_updated
                        and not assess_description_quality(previous_description[0]).full_jd
                        and saved_complete
                    )
                    if description_update_trusted:
                        supersede_attachment(connection, job["record_key"])
                else:
                    if previous_description is None:
                        raise ValueError("Cannot persist description for missing record")
                    # The paste was kept: record the true outcome, not a
                    # fabricated successful description update.
                    final_status = "not_improved"
                    connection.execute(
                        """UPDATE job_enrichment_attempts SET status = 'not_improved',
                               error_message = ? WHERE record_key = ?""",
                        [USER_PASTED_RETAINED, job["record_key"]])
            # P16: pending paid search, in the SAME transaction as the evidence.
            pending_retained = job.get("pending_paid_search_since") is not None
            if search_owed:
                _write_pending_paid_search_state(
                    connection, job["record_key"], deferred_at=datetime.now(timezone.utc),
                    stages=job.get("paid_search_stages_completed") or frozenset())
            elif _pending_paid_search_resolved(job, official_resolution, persisted_official_status):
                _write_pending_paid_search_state(connection, job["record_key"], clear=True)
                pending_retained = False
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

    # The transaction has committed. Count only recovery descriptions already
    # tied to the verified posting by the save checks above.
    if (newly_recovered_complete and description_covered and found_verified and not preservation
            and CURRENT.get() is not None):
        from src.workflow_diagnostics import record_recovery_identity
        from src.workflow_observability import observe
        observe(record_recovery_identity, official_resolution.official_job_url, verified_posting_key)

    return EnrichmentSaveOutcome(
        status=final_status,
        pending_search_retained=bool(pending_retained or search_owed),
        description_updated=description_updated,
        newly_recovered_complete=newly_recovered_complete,
        newly_verified=(
            persisted_official_status == OFFICIAL_FOUND_VERIFIED
            and official_status_value({"official_url_status": previous_official_status}) != OFFICIAL_FOUND_VERIFIED
        ),
        newly_matched=(
            persisted_official_status == OFFICIAL_MATCHED_UNVERIFIED
            and official_status_value({"official_url_status": previous_official_status})
            != OFFICIAL_MATCHED_UNVERIFIED
        ),
    )


def description_update_is_improvement(
    job: dict[str, Any], result: JobDescriptionResult, *, replace_incomplete: bool = False,
    trusted_official: bool = False,
) -> bool:
    """Share the same replacement decision between persistence and dry runs.

    An active user-pasted FULL_JD is replaced only by an identity-verified
    official FULL_JD (regardless of length), never by longer unverified text.
    """
    if job.get("manual_description_active"):
        return bool(trusted_official and result.word_count >= 80
                    and description_has_quality_signals(result.description))
    if trusted_official and description_state(job) == "FULL_JD" and not (
            result.word_count >= 80 and description_has_quality_signals(result.description)):
        return False
    if result.word_count > int(job.get("current_word_count") or 0):
        return True
    return bool(replace_incomplete and description_state(job) != "FULL_JD"
                and result.word_count >= 80
                and description_has_quality_signals(result.description))


def update_job_description(
    job: dict[str, Any],
    result: JobDescriptionResult,
    *,
    replace_incomplete: bool = False,
    trusted_official: bool = False,
    registry_resolution: OfficialJobResolutionResult | None = None,
) -> bool:
    if not description_update_is_improvement(job, result, replace_incomplete=replace_incomplete,
                                             trusted_official=trusted_official):
        return False

    from src.description_attachment import (
        ensure_attachment_table, supersede_attachment, unverified_write_guard_sql,
    )
    with get_connection() as connection:
        register_exact_posting_identity_function(connection)
        ensure_attachment_table(connection)
        connection.execute("BEGIN TRANSACTION")
        try:
            if verification_requires_registry(job, registry_resolution):
                url = registry_resolution.official_job_url
                if (not ownership_registry_entry_for_save(job, registry_resolution, connection=connection)
                        and not (persisted_same_posting_verification(job, url)
                                 and prior_persisted_verification(job, url, connection=connection))):
                    connection.execute("ROLLBACK")
                    return False
            # Recheck provenance at the write: a stale job dict (for example a
            # long-running drain) must not overwrite a newer user paste.
            changed = connection.execute(
                f"""
                UPDATE raw_jobs
                SET
                    description = ?,
                    description_updated_at =
                        CURRENT_TIMESTAMP
                WHERE record_key = ?
                  AND {unverified_write_guard_sql()}
                RETURNING record_key
                """,
                [
                    result.description,
                    job["record_key"],
                    bool(trusted_official),
                ],
            ).fetchall()
            if changed:
                from src.enrichment.company_pages import save_link, source_address
                save_link(connection, job["record_key"], source_address(result))
            if changed and trusted_official:
                supersede_attachment(connection, job["record_key"])
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise

        # description_updated_at makes older AI scores stale without deleting
        # historical scoring rows.

    return bool(changed)


def existing_description_result(
    job: dict[str, Any],
) -> JobDescriptionResult:
    return JobDescriptionResult(
        requested_url=job["apply_url"],
        final_url=None,
        status=(
            str(job.get("previous_status") or "").strip()
            or ALERT_NOT_REQUESTED
        ),
        http_status=None,
        extraction_method=None,
        description=str(job.get("description") or ""),
        word_count=int(job.get("current_word_count") or 0),
        error_message=(
            job.get("previous_error_message")
            or "Reused existing description while resolving official URL."
        ),
    )


def verify_known_official_candidate(
    job: dict[str, Any],
    source_result: JobDescriptionResult,
    identity_validation: JobIdentityValidation | None,
) -> KnownCandidateVerification:
    """Compare new source-derived identity with a fuzzy historical candidate."""
    if (
        job.get("known_official_candidate_status")
        != "single_candidate_needs_verification"
    ):
        return KnownCandidateVerification(
            state=KNOWN_CANDIDATE_NO_CANDIDATE,
        )

    candidate_key = str(job.get("known_official_candidate_key") or "").strip()

    if not candidate_key:
        return KnownCandidateVerification(
            state=KNOWN_CANDIDATE_NO_CANDIDATE,
        )

    if not source_result.resolved_company:
        proof = trusted_identity_proof(job, source_result)
        if not (proof["trusted_original_posting_key"] and
                proof["trusted_original_posting_key"] == proof["resolved_posting_key"]):
            return KnownCandidateVerification(state=KNOWN_CANDIDATE_UNVERIFIED)

    source_key = source_result_verified_key(
        job=job,
        source_result=source_result,
    )

    if not source_key:
        return KnownCandidateVerification(
            state=KNOWN_CANDIDATE_UNVERIFIED,
        )

    source_identity_accepted = (
        source_result.status == "enriched"
        and identity_validation is not None
        and identity_validation.accepted
    )

    # The historical candidate is the same posting only with the same tenant:
    # a bare key (e.g. icims:5774) on another tenant is a different posting.
    candidate_url = str(job.get("known_official_candidate_url") or "").strip()
    source_url = authoritative_key_url(job, source_key) or str(source_result.final_url or "").strip()
    if source_key == candidate_key and not (candidate_url and source_url
                                            and same_specific_posting(source_url, candidate_url)):
        candidate_key = ""

    if source_key != candidate_key:
        job["verified_posting_key"] = source_key
        job["description_source"] = "source_verified"
        job["reused_description"] = False

        if not source_identity_accepted:
            return KnownCandidateVerification(
                state=KNOWN_CANDIDATE_DIFFERENT_VERIFIED_POSTING,
                verified_key=source_key,
            )

        return KnownCandidateVerification(
            state=KNOWN_CANDIDATE_DIFFERENT_VERIFIED_POSTING,
            verified_key=source_key,
            official_resolution=_source_redirect_match(
                job, source_result, identity_validation,
                "source resolved to a different posting"),
        )

    job["verified_posting_key"] = source_key
    job["description_hash"] = description_hash(source_result.description)
    job["description_source"] = "source_verified_known_candidate"
    job["matched_prior_record_key"] = job.get(
        "known_official_candidate_record_key"
    )
    job["matched_prior_source"] = job.get("known_official_candidate_source")
    job["reused_description"] = False

    if not source_identity_accepted:
        return KnownCandidateVerification(
            state=KNOWN_CANDIDATE_MATCH_VERIFIED,
            verified_key=source_key,
        )

    return KnownCandidateVerification(
        state=KNOWN_CANDIDATE_MATCH_VERIFIED,
        verified_key=source_key,
        official_resolution=_source_redirect_match(
            job, source_result, identity_validation,
            "new source record independently resolved to known posting key"),
    )


def _source_redirect_match(job, source_result, identity_validation, reason):
    """A source link/redirect identifies the posting; it never proves ownership.

    P1c-1: an ATS-hosted destination with exact ATS-reported company agreement
    becomes a matched-but-unverified posting; anything else yields no official
    resolution (normal processing continues). Never FOUND_VERIFIED.
    """
    from src.enrichment.verified_identity_recovery import supported_specific_posting_key
    from src.verified_posting_identity import ats_company_agrees, is_ats_hosted_posting
    url = source_result.final_url or ""
    if not (is_ats_hosted_posting(url) and supported_specific_posting_key(url)
            and registry_company_agrees(job, source_result)):
        return None
    return OfficialJobResolutionResult(
        status=OFFICIAL_MATCHED_UNVERIFIED,
        official_job_url=None,
        official_url_source="source_redirect",
        official_url_resolved_at=datetime.now(timezone.utc),
        official_url_confidence=identity_validation.confidence,
        official_url_validation_reason=reason + "; employer ownership not independently established",
        resolved_title=source_result.resolved_title,
        resolved_company=source_result.resolved_company,
        resolved_location=source_result.resolved_location,
        stated_location=source_result.stated_location,
        description_result=source_result,
        identity_validation=identity_validation,
    )


def trusted_known_official_description_url(job: dict[str, Any]) -> bool:
    """Require exact URL identity plus PERSISTED verification provenance.

    Verification fields are read from the stored record, not the caller's
    dictionary; the URL to refresh must be that record's same specific posting.
    """
    url = str(job.get("official_job_url") or "").strip()
    persisted = load_ownership_record(job.get("record_key"))
    if not persisted or not url or not same_specific_posting(
            str(persisted.get("official_job_url") or ""), url):
        return False
    verification_fields = ("official_url_status", "official_job_url", "official_url_source",
                           "official_resolved_company", "official_resolved_title",
                           "official_url_validation_reason", "verified_posting_key",
                           "verified_posting_key_source", "verified_posting_key_trust")
    job = dict(job, **{field: persisted.get(field) for field in verification_fields})
    url = str(job.get("official_job_url") or "").strip()
    key = verified_posting_key_from_url(url)
    # R-01: a posting on the employer's own careers host qualifies on this record's
    # persisted, employer-owned verification of exactly this URL.
    return bool(official_status_value(job) == OFFICIAL_FOUND_VERIFIED
               and (is_known_official_or_ats_url(url) or ownership_grade_verified_key(job) == key)
               and (stored_verified_key_is_trusted(job)
                    or (job.get("official_url_source") == ats_type_for_url(url)
                        and ats_type_for_url(url)
                        and job.get("official_resolved_company")
                        and job.get("official_resolved_title")
                        and job.get("official_url_validation_reason") == "identity accepted"))
               and key and key == authoritative_verified_key_for_job(job))


def fetch_verified_official_description(
    job: dict[str, Any], client, *, persist: bool = True,
) -> EnrichmentProcessingResult:
    """Retrieve a known posting without discovery; recheck identity before saving.

    persist=False is a read-only diagnostic path using identical fetch/validation.
    A redirect must retain the exact trusted posting key, independently of text.
    """
    url = str(job.get("official_job_url") or "").strip()
    key = verified_posting_key_from_url(url)
    trusted = trusted_known_official_description_url(job)
    result = JobDescriptionResult(
        requested_url=url, final_url=url, status="resolution_rejected",
        http_status=None, extraction_method=None, description="", word_count=0,
        error_message="known official URL lacks trusted exact posting provenance",
    )
    validation = None
    updated = False
    pending_description = None
    exact = None
    if trusted:
        result = fetch_candidate_description(
            OfficialJobCandidate(url=url, label="", source="verified_official_direct"),
            client, require_full_jd=True,
        )
        job.setdefault("opened_job_pages", []).append((url, result))
        if result.status == "enriched":
            validation = validate_enrichment_identity(job, result)
            # Same specific posting: key AND tenant scope. iCIMS/Greenhouse keys
            # carry no tenant, so a redirect to another tenant is a conflict.
            exact = ((is_known_official_or_ats_url(result.final_url or "")
                      or not is_known_official_or_ats_url(url))   # same employer host: checked below
                     and verified_posting_key_from_url(result.final_url or "") == key
                     and same_specific_posting(result.final_url or "", url))
            if not exact:
                from dataclasses import replace
                validation = replace(validation, accepted=False, confidence=0.0,
                                     reason="trusted exact posting key conflict")
            if not validation.accepted:
                status, error = "resolution_rejected", validation.reason
            elif (result.word_count < 80
                  or not description_has_quality_signals(result.description)):
                status, error = "no_description", "verified page lacks FULL_JD quality"
            else:
                status, error = "enriched", None
                # Exact trusted posting key plus accepted fetched identity.
                if not description_update_is_improvement(job, result, replace_incomplete=True,
                                                         trusted_official=True):
                    status, error = "not_improved", "existing full description retained"
                elif persist:
                    updated = update_job_description(job, result, replace_incomplete=True,
                                                     trusted_official=True)
                    if updated:
                        job["description_hash"] = description_hash(result.description)
                        job["description_source"] = "verified_official_direct"
                        job["reused_description"] = False
                    else:
                        status, error = "not_improved", "existing description retained"
                else:
                    updated = True
                    pending_description = result
                    job["description_hash"] = description_hash(result.description)
                    job["description_source"] = "verified_official_direct"
                    job["reused_description"] = False
        else:
            status, error = result.status, result.error_message
    else:
        status, error = result.status, result.error_message
    from src.workflow_diagnostics import emit_retrieval_evaluation
    from src.workflow_observability import observe
    observe(emit_retrieval_evaluation, job, result, route="verified_official_direct",
            stage=("trusted_known_official_description_url" if not trusted else
                   "trusted_exact_posting" if exact is False else "validate_enrichment_identity"
                   if validation is not None else "fetch_candidate_description"),
            validation=validation, exact=exact, posting_key=key if trusted else None,
            reason=(validation.reason if validation is not None else "retrieval or trusted posting evidence unavailable"))
    # Preserve established URL provenance on transient retrieval failures.
    resolution = OfficialJobResolutionResult(
        status=(OFFICIAL_FOUND_VERIFIED if trusted and status != "resolution_rejected"
                else OFFICIAL_INSUFFICIENT_IDENTITY),
        official_job_url=url,
        official_url_source=job.get("official_url_source"),
        official_url_resolved_at=job.get("official_url_resolved_at"),
        official_url_confidence=job.get("official_url_confidence"),
        official_url_validation_reason=job.get("official_url_validation_reason"),
        resolved_title=result.resolved_title or job.get("official_resolved_title"),
        resolved_company=result.resolved_company or job.get("official_resolved_company"),
        resolved_location=result.resolved_location or job.get("official_resolved_location"),
        stated_location=result.stated_location,
        description_result=result, identity_validation=validation,
    )
    return EnrichmentProcessingResult(result=result, stored_status=status,
        stored_error=error, identity_validation=validation,
        official_resolution=resolution, updated=updated,
        pending_description=pending_description,
        pending_description_trusted=pending_description is not None)


def _official_resolution_stage(job, client, search_circuit, stages, deadline):
    """One resolver stage with the existing registry snapshot, persistence and reconciliation."""
    from src import employer_ownership_registry as registry
    options = {"search_circuit": search_circuit} if search_circuit is not None else {}
    started = time.monotonic()
    # P1c-2: read-only registry snapshot for discovery/selection (claims and
    # guidance only; the save boundary re-reads the registry itself).
    job["employer_registry_snapshot"] = registry.employer_snapshot(
        normalize_company_name(job.get("company_name")))
    try:
        resolution = resolve_official_job(job=job, client=client, stages=stages, deadline=deadline, **options)
    finally:
        timing = job["enrichment_timing"]
        timing["official_resolution_ms"] = round(
            timing.get("official_resolution_ms", 0) + 1000 * (time.monotonic() - started), 1)
        # Persist only what discovery itself observed: fresh qualifying chains
        # (admission/refresh), contradictions and transient failures. Each
        # observation is persisted once, so stages never repeat a write.
        outcome = registry.persist_discovery_outcomes(job)
        merged = job.get("employer_registry_outcome") or {}
        job["employer_registry_outcome"] = {
            key: [*merged.get(key, []), *values] for key, values in outcome.items()}
    if resolution is None:
        return None
    # The persisted registry outcome (admission, quarantine, contradiction) is
    # enforced BEFORE anything is staged or written for this resolution, and for
    # the ATS posting that may only supply its description.
    if resolution.ats_continuation is not None:
        resolution = replace(resolution, ats_continuation=reconcile_resolution_with_registry(
            job, resolution.ats_continuation))
    return reconcile_resolution_with_registry(job, resolution)


def _company_pauses(job, pauses, noted: set) -> tuple[str, ...]:
    """The paused hosts this job waits for. A paused site that is shown not to be the job's company's
    never puts the job off: it is noted once and the work goes on without it (J-14, user approval,
    December 30, 2026). ``host_pauses.possibly_the_companys`` decides from what the run already holds."""
    from src.enrichment.host_pauses import possibly_the_companys
    others = [host for host in pauses.needed() if not possibly_the_companys(job, host, pauses.asked(host))]
    if others:
        pauses.optional(others)
        from src import run_journal
        for host in others:
            if host not in noted:
                noted.add(host)
                run_journal.guarded(run_journal.note, (
                    f"Paused site {host} is not shown to be {job.get('company_name')}'s: its address does not carry "
                    "the company's name and it held no posting with this job's title. Noted; the work goes on "
                    "without it."), step=run_journal_steps.step_for_url(f"https://{host}/"), job=job)
    return pauses.needed()


def _deferred_for_hosts(job, pauses, trace_stage) -> EnrichmentProcessingResult:
    """Nothing was established and a paused host is still needed: nothing is saved, so
    the job keeps its stored state, attempt count and eligibility for a later run."""
    hosts = job["paused_hosts"] = pauses.needed()
    pauses.defer(job["record_key"], hosts)
    trace_stage("paused_hosts", ", ".join(hosts))
    error = "Deferred, no failed attempt: rate-limited host paused: " + ", ".join(hosts)
    return EnrichmentProcessingResult(
        result=replace(existing_description_result(job), status=RATE_LIMIT_DEFERRED, error_message=error),
        stored_status=RATE_LIMIT_DEFERRED, stored_error=error, identity_validation=None,
        official_resolution=None, updated=False)


def _second_search_postponed(job, client) -> bool:
    """No search is left in this run for a job that was due only for its one more search."""
    budget = getattr(client, "search_request_budget", None)
    return bool(job.get("second_search") and budget is not None
                and budget.attempted >= budget.maximum - int(budget.held_for is not None))


def process_enrichment_job(
    job: dict[str, Any],
    client,
    search_circuit=None,
    *,
    defer_description_write: bool = False,
) -> EnrichmentProcessingResult:
    """Fetch/validate a description, falling back to official pages if needed."""
    from src.enrichment.company_pages import settle
    # Run-local only: diagnostics never become identity evidence or AI input.
    job["enrichment_timing"] = {}
    job["public_search_diagnostics"] = []
    job["retrieval_diagnostics"] = []
    job["employer_discovery_trace"] = []
    run_journal_steps.watch(job)   # the same lists, also written to the run's step files (J-07)
    job["untrusted_ats_leads"] = []
    job["embedded_ats_leads"] = {}
    job["paid_search_redeferred"] = False
    job["paid_search_completed"] = False
    job["employer_pages"] = []                     # the company's own pages that are this job (company_pages.settle)
    job["description_page_unknown"] = False
    job["paid_search_stages_completed"] = frozenset()
    job["public_search_owed"] = job["original_alert_withheld"] = job["official_outcome_unchanged"] = False
    job["employer_stages_ran"] = False
    job["public_search_interruption"] = None   # why an owed search did not finish
    job["alert_gate"] = observed_alert_gate(job)   # earlier evidence stands until the alert is read again
    job["alert_gate_observed"] = False
    job["recovery_trace"] = []
    job["opened_job_pages"] = []   # (link, result): saved by closed_jobs before anything else
    job.pop("search_skipped_reason", None)
    job["ambiguous_direct_candidates"] = ()   # opened for the search stage below
    job["paused_hosts"] = ()   # rate-limited hosts this job still waits for
    job["skipped_guesses"] = ()   # rate-limited boards that were only guessed (ats.discover_ats_candidates)
    known_posting = None
    pauses = guard_of(client)
    if pauses is not None:
        pauses.begin_job()

    def trace_stage(stage: str, outcome) -> None:
        job["recovery_trace"].append((stage, str(outcome or "inconclusive")))
        run_journal_steps.trace(job, stage, str(outcome or "inconclusive"))   # reporting only (J-07)

    second_search = bool(job.get("second_search"))
    if _second_search_postponed(job, client):
        if job.get("second_search_only"):
            # Nothing is requested or saved: the job keeps its finished outcome and its turn.
            trace_stage("second_search", "waiting for the search limit")
            job["original_alert_withheld"] = True
            job["public_search_interruption"] = "budget"
            return EnrichmentProcessingResult(
                result=existing_description_result(job), stored_status=existing_description_result(job).status,
                stored_error=job.get("previous_error_message"), identity_validation=None,
                official_resolution=None, updated=False)
        second_search = False   # its ordinary work goes on
        job.update(job.get("ordinary_work") or {})

    # P16: a fresh paid-search budget deferral already completed these free
    # stages; only the search stage is still owed.
    # A verified link whose description still waits for that search counts too.
    reused_stages = (reusable_paid_search_stages(job) if job.get("needs_official_resolution")
                     or official_status_value(job) == OFFICIAL_FOUND_VERIFIED else frozenset())
    needs_description = bool(
        job.get(
            "needs_description_enrichment",
            True,
        )
    )
    if (official_status_value(job) == OFFICIAL_FOUND_VERIFIED
            and description_state(job) == "FULL_JD"):
        needs_description = False
    if (needs_description and official_status_value(job) == OFFICIAL_FOUND_VERIFIED
            and description_state(job) != "FULL_JD"):
        # The known posting is reused in its own tier. If it yields no complete
        # description, the later stages run for the description only: the
        # verified link, identity and ownership evidence stay as persisted.
        with run_journal_steps.step(run_journal_steps.step_for_url(job.get("official_job_url"))):
            known_posting = fetch_verified_official_description(
                job, client, persist=not defer_description_write
            )
        trace_stage("known_verified_posting", known_posting.stored_status)
        if (known_posting.updated or not incomplete_description(known_posting.result)
                or known_posting.result.page_state == "CLOSED"   # a closed job is not searched for
                or job.get("manual_description_active")
                or known_posting.official_resolution.status != OFFICIAL_FOUND_VERIFIED):
            if (pauses is not None and pauses.needed() and not known_posting.updated
                    and incomplete_description(known_posting.result)):
                return _deferred_for_hosts(job, pauses, trace_stage)
            return known_posting
    updated = False
    description_complete = False
    identity_validation: JobIdentityValidation | None = None
    official_resolution: OfficialJobResolutionResult | None = None
    pending_description: JobDescriptionResult | None = None
    pending_description_trusted = False

    def apply_or_stage(candidate: JobDescriptionResult, *, trusted_official: bool = False,
                       resolution: OfficialJobResolutionResult | None = None,
                       validation: JobIdentityValidation | None = None) -> bool:
        # trusted_official: an identity-verified (FOUND_VERIFIED) official
        # description; only it may replace an active user-pasted description.
        nonlocal pending_description, pending_description_trusted, description_complete
        complete = not incomplete_description(candidate)
        try:
            if (resolution is not None
                    and resolution.status in {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED}
                    and (not defer_description_write or verification_requires_registry(job, resolution))):
                validation = _validate_official_identity_for_save(job, candidate, validation, resolution)
            if not defer_description_write:
                trusted_official = validate_description_update(job, candidate, resolution, validation,
                                                               trusted_official)
        except ValueError:
            return False
        # A complete description may replace a longer incomplete one. An accepted
        # complete page that is still no improvement means the stored text already
        # meets this objective: no later stage is needed for it.
        if not description_update_is_improvement(job, candidate, replace_incomplete=True,
                                                 trusted_official=trusted_official):
            description_complete = description_complete or complete
            return False
        if defer_description_write:
            if (pending_description is None or (complete and not description_complete)
                    or (complete == description_complete and candidate.word_count > pending_description.word_count)
                    or (trusted_official and job.get("manual_description_active"))):
                pending_description = candidate
                pending_description_trusted = trusted_official
                run_journal_steps.description_found(job, candidate, resolution)   # reporting only (J-07)
            description_complete = description_complete or complete
            return True
        written = update_job_description(
            job, candidate, replace_incomplete=True, trusted_official=trusted_official,
            **({"registry_resolution": resolution} if verification_requires_registry(job, resolution) else {}))
        description_complete = description_complete or (written and complete)
        return written

    # R-01 retrieval order, for the description and the application link alike:
    # employer careers site, the company's ATS, public search, and only then the
    # original alert URL. A readable copy on another site comes after the alert, for
    # the description only (user decision, December 28, 2026). A later stage runs only
    # for an objective that is still incomplete, whatever the alert's source. Staffing
    # agencies keep their approved route: own listings, then the alert, then manual review (no search).
    agency = is_staffing_agency(job.get("company_name"))
    job["retrieval_order"] = "staffing_agency" if agency else "direct_employer"
    guard = guard_of(client)
    official_deadline = (time.monotonic() + OFFICIAL_RESOLUTION_BUDGET_SECONDS if guard is None else
                         WorkDeadline(OFFICIAL_RESOLUTION_BUDGET_SECONDS, guard))
    apply_url = str(job.get("apply_url") or "")
    links = {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED}
    lookup_allowed = job.get("needs_official_resolution") is not False
    # An earlier run finished this job's search and alert, but not a guessed board: only
    # the free employer and ATS stages run, until the search is due again anyway.
    searched_at = as_utc_datetime(job.get("official_url_resolved_at"))
    guess_only = bool(lookup_allowed and guessed_board_owed(job) and searched_at is not None
                      and searched_at > official_retry_cutoff() and not second_search)
    # One more search never asks the alert's own link again: its answer is still recent.
    source_reused = needs_description and (STAGE_SOURCE in reused_stages or (
        (guess_only or second_search) and job.get("previous_status") not in {None, "", ALERT_NOT_REQUESTED}))
    source_result = result = existing_description_result(job)
    if source_reused:
        # The stored outcome of the source fetch completed before the deferral.
        source_result = result = replace(result, http_status=job.get("previous_http_status"))
    stored_status, stored_error = result.status, result.error_message
    if known_posting is not None:
        official_resolution = known_posting.official_resolution
        result, identity_validation = known_posting.result, known_posting.identity_validation
        stored_status, stored_error = known_posting.stored_status, known_posting.stored_error
    # The alert URL itself is a specific posting on the company's ATS: a known
    # posting, read in the ATS tier. Never a second request for a posting the
    # verified refetch above already asked for.
    source_is_company_ats = (bool(ats_type_for_url(apply_url)) and looks_like_individual_posting_url(apply_url)
                             and not job.get("link_unproven"))
    source_already_read = known_posting is not None and source_is_company_ats and same_specific_posting(
        apply_url, str(job.get("official_job_url") or ""))
    source_fetched = False

    def has_link() -> bool:
        return official_resolution is not None and official_resolution.status in links

    def absorb(found: OfficialJobResolutionResult | None) -> None:
        """Keep what one employer stage established. Text never replaces a link."""
        nonlocal official_resolution, result, identity_validation, stored_status, stored_error, updated
        if found is None:
            return
        fetched = found.description_result
        if (official_resolution is not None and official_resolution.status == OFFICIAL_AMBIGUOUS
                and found.status not in links and found is search_outcome
                and not public_search_concluded(job, found)):
            return   # the employer's ambiguity stands; the unfinished search is owed separately
        if has_link() and not (found.status == OFFICIAL_FOUND_VERIFIED
                               and official_resolution.status == OFFICIAL_MATCHED_UNVERIFIED):
            linked = official_resolution.description_result
            if fetched is not None and linked is not None and conflicting_requisitions(linked, fetched):
                return   # another opening: its text never describes the linked posting
            # The same ownership boundary as any other resolution's text; a later
            # stage never gains the privilege to replace a user's own paste.
            if found.status in links and fetched is not None and apply_or_stage(
                    fetched, resolution=found, validation=found.identity_validation):
                updated, stored_status, stored_error = True, "enriched", None
            return
        official_resolution = found
        if found.status not in links or fetched is None:
            return
        # A matched description is retained under the ordinary improvement rule
        # only; it never gets the verified-official replacement privilege.
        result, identity_validation = fetched, found.identity_validation
        stored_status, stored_error = result.status, result.error_message
        applied = apply_or_stage(fetched, trusted_official=verified_official_description(
            found, identity_validation), resolution=found, validation=identity_validation)
        updated = updated or applied
        if not applied:
            stored_status = "not_improved"
            stored_error = (
                "The verified official description was not longer than the existing description."
                if found.status == OFFICIAL_FOUND_VERIFIED else
                USER_PASTED_RETAINED if job.get("manual_description_active") else
                "The matched posting description was not an improvement on the existing description.")

    def read_source(stage: str) -> None:
        """The alert's own page in 07-alert-link; a posting on the company's job site in 05-ats (J-07)."""
        with run_journal_steps.step(run_journal_steps.ATS if stage == "known_ats_posting"
                                    else run_journal_steps.ALERT):
            _read_source(stage)

    def _read_source(stage: str) -> None:
        """Request the alert URL once; its text is kept only on its own evidence."""
        nonlocal source_result, result, identity_validation, stored_status, stored_error, updated, source_fetched
        started = time.monotonic()
        source_result = fetch_job_description(url=job["apply_url"], client=client)
        source_fetched = True
        job["opened_job_pages"].append((job["apply_url"], source_result))
        gate = protected_alert_gate(job["apply_url"], source_result)
        if gate or 200 <= (source_result.http_status or 0) < 300:
            job["alert_gate"] = gate   # only an answer from the alert URL itself changes this
        job["alert_gate_observed"] = bool(gate)
        job["enrichment_timing"]["source_fetch_ms"] = round(1000 * (time.monotonic() - started), 1)
        validation, status, error, applied = None, source_result.status, source_result.error_message, False
        if source_result.status == "enriched":
            validation = validate_enrichment_identity(job=job, result=source_result)
            if not validation.accepted:
                status, error = "resolution_rejected", f"Resolved candidate rejected: {validation.reason}"
            elif is_ats_hosted_posting(source_result.final_url) and not registry_company_agrees(job, source_result):
                # The source link reached an ATS posting whose ownership is not
                # established: the same exact-company rule as every other recovery
                # path applies BEFORE anything is staged. A missing company is
                # insufficient; the alert's own company is not evidence.
                status = "resolution_rejected"
                error = ("Resolved candidate rejected: ownership unverified: "
                         "ATS-reported company evidence missing or not an exact match")
            else:
                applied = apply_or_stage(source_result, validation=validation)
                if not applied:
                    status = "not_improved"
                    error = (USER_PASTED_RETAINED if job.get("manual_description_active") else
                             "The extracted description was not longer than the existing description.")
        trace_stage(stage, status)
        from src.enrichment import retrieval_diagnostics
        retrieval_diagnostics.record(
            job, stage="source", url=job.get("apply_url"), result=source_result,
            method=("policy" if source_result.status == POLICY_SKIPPED else
                    "cooldown_skip" if source_result.status == RATE_LIMIT_DEFERRED else "http_get"),
            identity=(None if validation is None else
                      ("accepted: " if validation.accepted else "rejected: ") + str(validation.reason)))
        from src.workflow_diagnostics import emit_retrieval_evaluation
        from src.workflow_observability import observe
        observe(emit_retrieval_evaluation, job, source_result, route="source",
                stage="validate_enrichment_identity" if validation is not None else "fetch_job_description",
                validation=validation, reason="ownership company evidence rejected"
                if status == "resolution_rejected" and validation is not None and validation.accepted else None)
        if (pauses is not None and status == "blocked" and source_result.http_status == 429
                and host_of(source_result.final_url) in pauses.needed()):
            # The answer that paused the host is no more a failed attempt than the
            # requests it refuses from now on. LinkedIn keeps its own rule.
            status = RATE_LIMIT_DEFERRED
            source_result = replace(source_result, status=status)
        if status == RATE_LIMIT_DEFERRED and pauses is not None:
            job["paused_hosts"] = pauses.needed()
            pauses.defer(job["record_key"], job["paused_hosts"])
        if has_link():
            # The link and its evidence stand; the alert may only add the text.
            if applied:
                updated, stored_status, stored_error = True, "enriched", None
            elif status == RATE_LIMIT_DEFERRED:
                stored_status, stored_error = status, error
            return
        updated = updated or applied
        result, identity_validation, stored_status, stored_error = source_result, validation, status, error

    if needs_description and source_is_company_ats and not source_reused and not source_already_read:
        read_source("known_ats_posting")

    # Employer careers site, then the company's ATS, for whatever is still open. A
    # known careers posting already stands for the first tier; one hosted on the
    # company's ATS stands for both.
    def objectives_met() -> bool:
        return has_link() and (description_complete or not needs_description)

    known_searched = (known_posting is not None and job.get("previous_status") == ALERT_NOT_REQUESTED
                      and prior_public_search_concluded(job))
    if known_posting is not None:
        lookup_wanted = not known_searched
        employer_stage = None if ats_type_for_url(str(job.get("official_job_url") or "")) else ATS_STAGE
    else:
        lookup_wanted = lookup_allowed if (needs_description and not source_is_company_ats
                                           or STAGE_EMPLOYER_ATS in reused_stages) else (
            should_attempt_official_resolution(job=job, enrichment_result=source_result,
                                               identity_validation=identity_validation))
        employer_stage = DIRECT_STAGE
    direct_ran = bool(lookup_wanted and employer_stage and STAGE_EMPLOYER_ATS not in reused_stages)
    direct_deferred = direct_interrupted = False
    search_outcome = None
    if direct_ran:
        job["description_objective_open"] = needs_description and not description_complete
        found = _official_resolution_stage(job, client, search_circuit, (employer_stage,), official_deadline)
        job.pop("description_objective_open", None)
        outcomes = [found, getattr(found, "ats_continuation", None)]
        trace_stage("employer_ats" if employer_stage == ATS_STAGE else "employer_careers_and_ats",
                    getattr(found, "status", None))
        if outcomes[1] is not None:
            trace_stage("employer_ats", outcomes[1].status)
        direct_deferred = getattr(found, "status", None) == OFFICIAL_SEARCH_DEFERRED and not has_link()
        direct_interrupted = any(time_budget_deferral(outcome) for outcome in outcomes)
        for outcome in outcomes:
            if getattr(outcome, "status", None) in links | {OFFICIAL_AMBIGUOUS, OFFICIAL_SEARCH_DEFERRED}:
                absorb(outcome)   # anything else is inconclusive: public search follows

    other_company_pauses: set[str] = set()

    def waiting_for_hosts() -> tuple[str, ...]:
        """Paused hosts that leave this job's open work unfinished, not unsuccessful. A paused site
        shown not to be the company's is noted and never waited for (J-14)."""
        unfinished = (needs_description and not description_complete) or (lookup_wanted and not has_link())
        return _company_pauses(job, pauses, other_company_pauses) if pauses is not None and unfinished else ()

    # A stage that could not ask a paused host is not finished: no later stage
    # (a paid search, the alert) stands in for it.
    paused_hosts = direct_paused = waiting_for_hosts()

    # Public search. Applicable while the link or the description is incomplete.
    # A staffing agency is never searched for, employer-only work included.
    # A paid search is not spent on a posting whose own page says it is closed.
    from src.closed_jobs import reading
    search_wanted = bool(lookup_wanted and not agency and not direct_deferred and not paused_hosts
                         and not objectives_met() and not guess_only
                         and not (source_fetched and reading(job, source_result).state == "CLOSED"))
    if agency and lookup_wanted and not has_link():
        job["search_skipped_reason"] = "staffing_agency_manual_review"
    search_ready = agency or known_searched or guess_only or (not lookup_allowed and prior_public_search_concluded(job))
    if search_wanted:
        search_outcome = _official_resolution_stage(job, client, search_circuit, (SEARCH_STAGE,), official_deadline)
        trace_stage("public_search", getattr(search_outcome, "status", None))
        if public_search_concluded(job, search_outcome):
            search_ready = True
        elif not paid_search_budget_deferral(getattr(search_outcome, "status", None),
                                             getattr(search_outcome, "official_url_validation_reason", None)
                                             ) and not public_search_providers():
            # No provider is configured: the stage does not apply here. It is
            # recorded, never reported as a completed search.
            search_ready = True
            job["search_skipped_reason"] = "public_search_not_configured"
        absorb(search_outcome)
        paused_hosts = waiting_for_hosts()   # a posting that search found, for example
    skipped_guesses = job["skipped_guesses"]
    if skipped_guesses:
        trace_stage("guessed_boards_skipped", ", ".join(skipped_guesses))
        if not paused_hosts:
            pauses.skip_guess(job["record_key"], skipped_guesses)
    if guess_only and not has_link() and not paused_hosts and (
            official_resolution is None or official_resolution.status == OFFICIAL_SEARCH_DEFERRED):
        # No link from the free stages: the finished search stands, with its own time.
        official_resolution = OfficialJobResolutionResult(
            status=OFFICIAL_NOT_FOUND, official_job_url=None, official_url_source="search",
            official_url_resolved_at=searched_at, official_url_confidence=None,
            official_url_validation_reason="public search and every job board checked",
            resolved_title=None, resolved_company=None, resolved_location=None)
        if not direct_ran or direct_deferred or direct_interrupted:   # stopped before it could ask the board
            skipped_guesses = skipped_guesses or (
                str(job["official_url_validation_reason"]).removeprefix(GUESSED_BOARD_OWED + ": "),)
        if skipped_guesses:
            official_resolution = with_guessed_board_owed(official_resolution, skipped_guesses)
    elif skipped_guesses and not has_link() and search_outcome is not None and official_resolution is not None and (
            public_search_concluded(job, search_outcome)):
        official_resolution = with_guessed_board_owed(official_resolution, skipped_guesses)

    def use_text_only(page) -> bool:
        """The page is never a link of this job: only its text, and where it came from, are kept."""
        nonlocal result, identity_validation, stored_status, stored_error, updated
        if page is None or not apply_or_stage(page):
            return False
        updated, stored_status, stored_error = True, "enriched", None
        if not has_link():
            result, identity_validation = replace(page, final_url=None), None
        return True

    def read_company_page() -> None:
        from src.enrichment.company_pages import read_page
        with run_journal_steps.step(run_journal_steps.COMPANY):
            company_page = read_page(job)
            if use_text_only(company_page):
                trace_stage("company_page", "accepted")
            else:
                run_journal_steps.company_page_unused(job, company_page)

    if paused_hosts and needs_description and not description_complete and not agency:
        # A paused site that may be the company's leaves the link lookup owed, but a page of the
        # company's own site that this job already read may still give the description, by the
        # same rules as after a finished search (J-14). Nothing new is opened.
        read_company_page()
    if paused_hosts:
        search_ready = False
        if not updated and (known_posting is not None or not has_link()):
            job.pop("ambiguous_direct_candidates", None)
            settle(job, pending_description, wanted=not agency and not has_link())
            job["employer_stages_ran"] = direct_ran
            return _deferred_for_hosts(job, pauses, trace_stage)
        # What this run did establish is saved below; the rest stays owed.
        job["paused_hosts"] = paused_hosts
        pauses.defer(job["record_key"], paused_hosts)
        trace_stage("paused_hosts", ", ".join(paused_hosts))
        if not has_link():
            official_resolution = OfficialJobResolutionResult(
                status=OFFICIAL_SEARCH_DEFERRED, official_job_url=None, official_url_source="employer",
                official_url_resolved_at=datetime.now(timezone.utc), official_url_confidence=None,
                official_url_validation_reason="rate-limited host paused: " + ", ".join(paused_hosts),
                resolved_title=None, resolved_company=None, resolved_location=None)

    # The company's own page that could not be proven official, for the description only.
    other_pages_allowed = bool(not agency and not paused_hosts and search_outcome is not None
                               and public_search_concluded(job, search_outcome))
    if needs_description and not description_complete and other_pages_allowed:
        read_company_page()

    # The original alert URL: the last page that is this job's own.
    if needs_description and not description_complete and not source_reused and not source_is_company_ats:
        if job.get("link_unproven") and search_ready:
            # The stored link may open a different job, so nothing is read from it.
            trace_stage("original_alert", "skipped_unproven_link")
            if known_posting is None and not has_link():
                stored_status = "no_description"
                stored_error = "Original alert not requested: its link may open a different job"
        elif search_ready:
            read_source("original_alert")
        else:
            # An unfinished search is a deferral: the alert is not a way around it.
            job["original_alert_withheld"] = True
            job.setdefault("search_skipped_reason", "public_search_not_completed")
            trace_stage("original_alert", "withheld_public_search_not_completed")
            if known_posting is None and not has_link():
                # Nothing was requested: the stored response evidence stands.
                result = replace(result, http_status=job.get("previous_http_status"))
            if not has_link():
                stored_error = "Original alert not requested: public search has not completed" + (
                    f" ({search_outcome.official_url_validation_reason})"
                    if getattr(search_outcome, "official_url_validation_reason", None) else "")
            elif known_posting is None:
                stored_status = ALERT_NOT_REQUESTED   # the link is saved; the description is still owed
    if not source_fetched and not has_link():
        from src.enrichment import retrieval_diagnostics
        retrieval_diagnostics.record(
            job, stage="source", url=job.get("apply_url"), result=source_result,
            method=("stored_description" if not needs_description else
                    "reused_before_paid_search" if source_reused else "not_requested"))
    job["official_outcome_unchanged"] = official_resolution is None and not lookup_allowed
    job["employer_stages_ran"] = direct_ran

    known_candidate_verification = (
        verify_known_official_candidate(
            job=job,
            source_result=source_result,
            identity_validation=identity_validation,
        ) if source_fetched and not has_link() else None
    )

    if known_candidate_verification is not None and known_candidate_verification.official_resolution is not None:
        absorb(known_candidate_verification.official_resolution)

    # J-22: JobRight's page names the company's website, so the postings already read for this job
    # are checked once more with it. Nothing is requested, and the posting is at most matched.
    website = ""
    if (source_fetched and lookup_wanted and not agency and not has_link()
            and getattr(official_resolution, "status", None) != OFFICIAL_AMBIGUOUS
            and source_result.status == "enriched" and identity_validation is not None and identity_validation.accepted
            and reading(job, source_result).state != "CLOSED"):
        from src.enrichment import named_website
        website = named_website.company_website(source_result)
        if website:
            with run_journal_steps.step(run_journal_steps.COMPANY):
                on_website = named_website.matched_posting(job, website, source_result, client)
                trace_stage("named_website", getattr(on_website, "status", None) or "none")
            absorb(on_website)
            if not has_link():
                # Its careers page, in place of guessed company addresses: a job site it uses is only a lead.
                from src.enrichment import named_careers_page
                on_job_site = named_careers_page.matched_posting(job, client, website, deadline=official_deadline)
                trace_stage("named_careers_page", getattr(on_job_site, "status", None) or "none")
                absorb(on_job_site)

    # Last, a readable copy on Built In, Dice or another public page, for the description only. It
    # shows the same company, title and place, which can still be another job of that company, so
    # the alert's own page comes first. A job that its own page calls closed or gone needs no copy.
    if (needs_description and not description_complete and other_pages_allowed
            and source_result.http_status not in EXPIRED_HTTP_STATUSES
            and not (source_fetched and reading(job, source_result).state == "CLOSED")):
        from src.enrichment.readable_copies import read_copy
        with run_journal_steps.step(run_journal_steps.COPIES):
            copy = read_copy(job, client)
            copied = use_text_only(copy)
            trace_stage("readable_copy", copy.extraction_method if copied else "none")
        if copied and job["paused_hosts"]:
            # The rate-limited alert is no longer needed: the job is not deferred for it.
            pauses.undefer(job["record_key"], job["paused_hosts"])
            job["paused_hosts"] = ()

    if not search_ready and (search_wanted or paused_hosts or (
            direct_interrupted and not objectives_met() and public_search_providers())):
        # Search was reached and is still owed. Record only the free stages that
        # genuinely COMPLETED in this execution; reused stages keep their times.
        # Employer discovery that ran out of its page allowance or deadline
        # stopped early; an ambiguous result must be weighed again with the
        # search evidence; a refused or unanswered source request did not complete.
        direct_complete = (direct_ran and not direct_interrupted and not direct_paused and not skipped_guesses
                           and not job.get("ambiguous_direct_candidates") and not any(
            event.get("reason") == "public_request_budget_exhausted"
            for event in job.get("employer_discovery_trace", [])))
        source_complete = (source_fetched and source_result.http_status is not None
                           and source_result.status not in {POLICY_SKIPPED, RATE_LIMIT_DEFERRED})
        job["paid_search_stages_completed"] = frozenset(
            stage for stage, done in ((STAGE_EMPLOYER_ATS, direct_complete), (STAGE_SOURCE, source_complete))
            if done)
        # An outage, a refused request or a spent time limit is owed work exactly
        # like an exhausted request budget, whichever objective is waiting.
        unfinished = search_outcome if search_outcome is not None else official_resolution
        reason = str(getattr(unfinished, "official_url_validation_reason", None) or "")
        budget = paid_search_budget_deferral(getattr(unfinished, "status", None), reason)
        job["public_search_owed"] = True
        job["public_search_interruption"] = "budget" if budget else "interrupted"
        if not job["original_alert_withheld"] and not source_fetched and (
                not budget or str(stored_error or "").startswith(SEARCH_NOT_COMPLETED)):
            stored_error = f"{SEARCH_NOT_COMPLETED} ({reason})"
        # Nothing was retrieved this time: the earlier deferral stands as written.
        job["paid_search_redeferred"] = bool(reused_stages) and not (source_fetched or direct_ran)
    job.pop("ambiguous_direct_candidates", None)
    settle(job, pending_description, wanted=not agency and not has_link()
           and not (source_fetched and reading(job, source_result).state == "CLOSED"))

    return EnrichmentProcessingResult(
        result=result,
        stored_status=stored_status,
        stored_error=stored_error,
        identity_validation=identity_validation,
        official_resolution=official_resolution,
        updated=updated,
        pending_description=pending_description,
        pending_description_trusted=pending_description_trusted,
    )


def print_result(
    job: dict[str, Any],
    result: JobDescriptionResult,
    updated: bool,
) -> None:
    print(
        f"\n{job['title']} | "
        f"{job['company_name']}"
    )

    print(
        f"Source: {job['source']}"
    )

    print(
        "Existing description: "
        f"{job['current_word_count']} words"
    )

    print(
        f"Status: {result.status}"
    )

    if result.http_status is not None:
        print(
            f"HTTP status: "
            f"{result.http_status}"
        )

    if result.final_url:
        print(
            f"Final URL: {result.final_url}"
        )

    if result.extraction_method:
        print(
            "Extraction method: "
            f"{result.extraction_method}"
        )

    print(
        "Extracted description: "
        f"{result.word_count} words"
    )

    print(
        "Database updated: "
        f"{'yes' if updated else 'no'}"
    )

    if result.error_message:
        print(
            f"Details: {result.error_message}"
        )


@cli("enrichment")
@stage("enrichment")
def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Retrieve complete descriptions "
            "for stored jobs."
        )
    )

    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_ENRICHMENT_LIMIT,
        help=(
            "Maximum jobs to process. "
            f"Default: {DEFAULT_ENRICHMENT_LIMIT}."
        ),
    )

    parser.add_argument(
        "--min-words",
        type=int,
        default=80,
        help=(
            "Jobs with fewer words than this "
            "are considered incomplete. "
            "Default: 80."
        ),
    )

    parser.add_argument(
        "--source",
        type=str,
        default=None,
        help=(
            "Process one source only, such as "
            "indeed or glassdoor."
        ),
    )

    parser.add_argument(
        "--retry-failed",
        action="store_true",
        help=(
            "Retry jobs with previous failed "
            "enrichment attempts."
        ),
    )

    parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Process jobs even when already "
            "attempted or complete."
        ),
    )

    parser.add_argument(
        "--delay",
        type=float,
        default=2.0,
        help=(
            "Seconds between requests. "
            "Default: 2."
        ),
    )

    parser.add_argument(
        "--max-seconds",
        type=float,
        default=None,
        help=(
            "Optional wall-clock processing budget. "
            "The batch stops before starting another job when reached."
        ),
    )

    parser.add_argument(
        "--search-request-limit",
        type=int,
        default=None,
        help=(
            "Optional maximum paid search-provider requests for this run "
            "(failed requests included; cache hits excluded). Jobs that still "
            "need search afterwards are deferred, not failed. Default: no limit."
        ),
    )

    arguments = parser.parse_args()

    if arguments.limit < 1:
        print("--limit must be at least 1.")
        raise SystemExit(1)

    if arguments.min_words < 1:
        print("--min-words must be at least 1.")
        raise SystemExit(1)

    if arguments.delay < 0:
        print("--delay cannot be negative.")
        raise SystemExit(1)

    if (
        arguments.max_seconds is not None
        and arguments.max_seconds <= 0
    ):
        print("--max-seconds must be greater than 0.")
        raise SystemExit(1)

    if arguments.search_request_limit is not None and arguments.search_request_limit < 0:
        print("--search-request-limit cannot be negative.")
        raise SystemExit(1)

    handled_skips = {}
    route = "standalone retry" if arguments.retry_failed else "standalone enrichment"
    queue_jobs = load_jobs_to_enrich(
        limit=max(
            arguments.limit,
            ENRICHMENT_DIAGNOSTIC_QUEUE_LIMIT,
        ),
        minimum_words=arguments.min_words,
        source=arguments.source,
        retry_failed=arguments.retry_failed,
        force=arguments.force,
        lensa_cap=None if arguments.force or arguments.source else lensa_slot_cap("STANDALONE"),
        handled_skips=handled_skips,
    )
    if handled_skips:
        stage_counts("enrichment_batch", handled_selection_skips=len(handled_skips))
        print("Automatic handled-posting skips at selection: "
              + str(handled_skip_diagnostics(handled_skips, route)))
    jobs = queue_jobs[:arguments.limit]
    stage_counts("enrichment", jobs_selected=len(jobs))

    if not jobs:
        print(
            "No jobs currently require "
            "description enrichment."
        )
        return

    queue_summary = summarize_enrichment_queue(queue_jobs)

    print(
        f"Jobs selected for enrichment: "
        f"{len(jobs)}"
    )
    print(
        "Queue diagnostics: "
        f"eligible={queue_summary['eligible_for_enrichment']}; "
        f"never_attempted={queue_summary['never_attempted']}; "
        f"previously_attempted={queue_summary['previously_attempted']}; "
        f"needs_description={queue_summary['needs_description']}; "
        "needs_official_resolution="
        f"{queue_summary['needs_official_resolution']}"
    )

    with create_http_client() as client:
        if arguments.search_request_limit is not None:
            from src.enrichment.public_search import SearchRequestBudget
            client.search_request_budget = SearchRequestBudget(arguments.search_request_limit)
        batch_summary = process_enrichment_batch(
            jobs,
            client=client,
            delay_seconds=arguments.delay,
            max_seconds=arguments.max_seconds,
            emit=print,
            force=arguments.force,
            route=route,
        )

    print("\nEnrichment complete")
    print(
        f"Processed this run: "
        f"{batch_summary.jobs_processed}"
    )
    print(
        f"Descriptions updated: "
        f"{batch_summary.descriptions_updated}"
    )
    print(
        f"Elapsed seconds: "
        f"{batch_summary.elapsed_seconds:.1f}"
    )

    if batch_summary.stopped_for_time_budget:
        print("Stopped because max-seconds was reached.")

    for status, count in batch_summary.totals.items():
        if count:
            print(
                f"{status}: {count}"
            )
    for bucket, count in (getattr(batch_summary, "accounting", None) or {}).items():
        if count:
            print(f"{bucket}: {count}")

    if batch_summary.descriptions_updated:
        print(
            "\nDescriptions changed. "
            "Refresh rule scores with:"
        )

        print(
            "python -m src.score_jobs"
        )

        print(
            "\nThen rerun personalized "
            "AI scoring with:"
        )

        print(
            "python -m src.score_jobs_ai "
            '"src/HugoBatista_Resume.pdf" '
            "--limit 5"
        )


if __name__ == "__main__":
    main()
