from __future__ import annotations

import pytest
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from unittest.mock import patch

from src import database
from src import enrich_jobs
from src.enrichment import employer_careers, official_job_resolver
from src.enrich_jobs import (
    DEFAULT_ENRICHMENT_LIMIT,
    EnrichmentProcessingResult,
    authoritative_verified_key_for_job,
    initialize_enrichment_tables,
    load_jobs_to_enrich,
    needs_official_resolution,
    process_enrichment_batch,
    process_enrichment_job,
    save_enrichment_attempt,
)
from src.enrichment.job_description import (
    JobDescriptionResult, fetch_job_description, is_unsafe_linkedin_posting_redirect,
)
from src.enrichment.official_job_resolver import (
    OFFICIAL_FOUND_VERIFIED,
    OFFICIAL_MATCHED_UNVERIFIED,
    OFFICIAL_NOT_FOUND,
    OFFICIAL_BLOCKED,
    OfficialJobCandidate,
    OfficialJobResolutionResult,
    should_attempt_official_resolution,
)
from src.enrichment.job_identity import JobIdentityValidation
from src.ui.job_links import select_job_open_target
from src.verified_posting_identity import (
    VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP,
    VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED,
    verified_posting_key_from_url,
    VERIFIED_KEY_TRUST_TRUSTED,
    description_hash,
)


LENSA_MONZO_URL = (
    "https://lensa.com/senior-analytics-engineer-jobs-hiring-remote/"
    "tp-jobstop/8141a1ddf83b0c22d554b3c43f06d6d27967f69dbb8b80ec75b0a706f22fd7c6"
    "?tr=501992f9672d45a5933f256a8a4e7f92intc1"
    "&utm_source=jobalert&utm_medium=default_jobs&utm_campaign=8"
)
GREENHOUSE_MONZO_URL = "https://boards.greenhouse.io/monzo/jobs/123"
DESCRIPTION = " ".join(
    [
        "Responsibilities include analytics engineering, SQL modeling, dbt,"
        " stakeholder partnership, experimentation analysis, and reliable data products."
    ]
    * 12
)


GLASSDOOR_URL = (
    "https://www.glassdoor.com/job-listing/data-engineer-example-"
    "JV_IC1147341_KO0,13.htm?jobListingId=12345"
)


def job_posting_html(
    title: str = "Data Engineer",
    company: str = "Example Co",
    location: str = "Remote",
    description: str = DESCRIPTION,
) -> str:
    payload = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": title,
        "description": description,
        "hiringOrganization": {
            "@type": "Organization",
            "name": company,
        },
        "jobLocation": {
            "@type": "Place",
            "address": {
                "addressLocality": location,
            },
        },
    }

    return (
        "<html><head><script type='application/ld+json'>"
        f"{json.dumps(payload)}"
        "</script></head><body></body></html>"
    )


def mock_client(
    routes: dict[str, httpx.Response],
) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        response = routes.get(str(request.url))

        if response is None:
            return httpx.Response(
                404,
                request=request,
            )

        response.request = request
        return response

    return httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )


def with_temp_database(callback) -> None:
    old_data_dir = database.DATA_DIR
    old_database_path = database.DATABASE_PATH

    with TemporaryDirectory() as temp_dir:
        database.DATA_DIR = Path(temp_dir)
        database.DATABASE_PATH = Path(temp_dir) / "jobs.duckdb"

        try:
            initialize_enrichment_tables()
            create_supporting_tables()
            callback()
        finally:
            database.DATA_DIR = old_data_dir
            database.DATABASE_PATH = old_database_path


def create_supporting_tables() -> None:
    with database.get_connection() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS job_matches (
                record_key VARCHAR,
                match_score INTEGER,
                is_recommended BOOLEAN,
                needs_review BOOLEAN
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS resume_job_scores (
                record_key VARCHAR,
                overall_score INTEGER,
                description_complete BOOLEAN,
                scored_at TIMESTAMPTZ,
                resume_hash VARCHAR,
                prompt_version VARCHAR
            )
            """
        )


def insert_raw_job(
    record_key: str,
    source: str = "lensa",
    title: str = "Staff Analytics Engineer",
    company_name: str = "Monzo",
    location: str = "Remote",
    description: str | None = None,
    apply_url: str = LENSA_MONZO_URL,
) -> None:
    with database.get_connection() as connection:
        connection.execute(
            """
            INSERT INTO raw_jobs (
                record_key,
                job_fingerprint,
                source,
                title,
                company_name,
                location,
                description,
                apply_url
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                record_key,
                record_key,
                source,
                title,
                company_name,
                location,
                description,
                apply_url,
            ],
        )


def insert_attempt(
    record_key: str,
    source: str = "lensa",
    status: str = "no_description",
    official_status: str | None = None,
    official_url: str | None = None,
    official_resolved_at: datetime | None = None,
    attempted_at: datetime | None = None,
    attempt_count: int = 1,
    http_status: int | None = None,
    verified_posting_key: str | None = None,
    description_hash_value: str | None = None,
    official_resolved_title: str | None = None,
    official_resolved_company: str | None = None,
    official_resolved_location: str | None = None,
    trusted_verified_key: bool = True,
) -> None:
    timestamp = attempted_at or datetime.now(timezone.utc)
    verified_key_source = (
        VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED
        if verified_posting_key and trusted_verified_key
        else None
    )
    verified_key_trust = (
        VERIFIED_KEY_TRUST_TRUSTED
        if verified_posting_key and trusted_verified_key
        else None
    )

    with database.get_connection() as connection:
        connection.execute(
            """
            INSERT INTO job_enrichment_attempts (
                record_key,
                source,
                requested_url,
                final_url,
                status,
                http_status,
                extraction_method,
                description_word_count,
                error_message,
                attempt_count,
                last_attempted_at,
                official_job_url,
                official_url_status,
                official_url_source,
                official_url_resolved_at,
                official_resolved_title,
                official_resolved_company,
                official_resolved_location,
                verified_posting_key,
                verified_posting_key_source,
                verified_posting_key_verified_at,
                verified_posting_key_confidence,
                verified_posting_key_trust,
                description_hash
            )
            VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?
            )
            """,
            [
                record_key,
                source,
                LENSA_MONZO_URL,
                None,
                status,
                http_status,
                None,
                0,
                "No description found.",
                attempt_count,
                timestamp,
                official_url,
                official_status,
                "greenhouse" if official_url else None,
                official_resolved_at,
                official_resolved_title,
                official_resolved_company,
                official_resolved_location,
                verified_posting_key,
                verified_key_source,
                timestamp if verified_key_source else None,
                1.0 if verified_key_source else None,
                verified_key_trust,
                description_hash_value,
            ],
        )


def ownership_proof(company: str, careers_url: str, posting_url: str) -> dict:
    """Independently attested A -> B chain: generated root, published tenant link.

    ``company`` is the employer name; the chain carries its normalized key and a
    root generated from that name, exactly as discovery records them.
    """
    from src.enrichment.employer_careers import corporate_roots
    from src.enrichment.job_identity import normalize_company_name
    root = corporate_roots(company)[0]
    return {"company": normalize_company_name(company), "basis": "fetched_corporate_brand_and_published_careers_link",
            "root_source": "generated", "corporate_root": root, "corporate_url": root,
            "careers_url": careers_url, "inventory_url": careers_url, "posting_url": posting_url}


def admit_chain_to_registry(proof: dict, company: str) -> dict:
    """Admit an A -> B/C chain through the real discovery-observation path.

    P1c-2 review (approved 4C): a fresh chain grants ownership only after its
    relationship is admitted to the registry, as discovery does before any
    save. Fixtures that build chain resolutions by hand call this first.
    """
    from src import employer_ownership_registry as registry
    from src.enrichment.job_identity import normalize_company_name
    from src.verified_posting_identity import OWNERSHIP_CHAIN_BASIS
    key = normalize_company_name(company)
    observation = registry.open_observation(key, company)
    base = dict(company=key, company_name=company, corporate_root=proof["corporate_root"],
                corporate_url=proof["corporate_url"], root_source=proof["root_source"], corporate_basis="A_jsonld")
    registry.record_admission(observation, dict(base, kind=registry.KIND_CORPORATE_ROOT))
    registry.record_admission(observation, dict(
        base, kind=registry.KIND_RECRUITMENT, basis=OWNERSHIP_CHAIN_BASIS, careers_url=proof["careers_url"],
        published_destination=proof.get("published_destination") or proof["careers_url"]))
    return registry.persist_observations([observation])


def link_owner_to_registry(record_key: str, company: str, careers_url: str, posting_url: str) -> str:
    """Make an ownership-grade record TRANSFERABLE under P1c-2 (approved policy 4):
    admit its chain to the registry and store the durable link on the record."""
    from src import employer_ownership_registry as registry
    from src.enrichment.job_identity import normalize_company_name
    admit_chain_to_registry(ownership_proof(company, careers_url, posting_url), company)
    entry_id = registry.recruitment_entry_id(normalize_company_name(company),
                                             registry_root(company), posting_url)
    mark_ownership_verified(record_key)
    with database.get_connection() as connection:
        connection.execute("UPDATE job_enrichment_attempts SET ownership_registry_entry_id = ? WHERE record_key = ?",
                           [entry_id, record_key])
    return entry_id


def registry_root(company: str) -> str:
    from src.enrichment.employer_careers import corporate_roots
    return corporate_roots(company)[0]


def mark_ownership_verified(record_key: str) -> None:
    """A stored verification written with attested employer ownership (P1c-1)."""
    with database.get_connection() as connection:
        connection.execute(
            "UPDATE job_enrichment_attempts SET verified_posting_key_source = ?, official_url_source = 'employer' "
            "WHERE record_key = ?", [VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP, record_key])


def selected_record_keys() -> list[str]:
    jobs = load_jobs_to_enrich(
        limit=20,
        minimum_words=40,
        source=None,
        retry_failed=False,
        force=False,
    )

    return [
        job["record_key"]
        for job in jobs
    ]


def selected_jobs() -> list[dict]:
    return load_jobs_to_enrich(
        limit=20,
        minimum_words=40,
        source=None,
        retry_failed=False,
        force=False,
    )


def test_previous_failed_lensa_attempt_with_null_official_status_is_selected() -> None:
    def scenario() -> None:
        insert_raw_job("monzo-old")
        insert_attempt("monzo-old", official_status=None)

        assert selected_record_keys() == ["monzo-old"]

    with_temp_database(scenario)


def test_found_verified_is_not_selected_again_for_official_resolution() -> None:
    def scenario() -> None:
        insert_raw_job("monzo-verified")
        insert_attempt(
            "monzo-verified",
            official_status=OFFICIAL_FOUND_VERIFIED,
            official_url=GREENHOUSE_MONZO_URL,
        )

        assert selected_record_keys() == []

    with_temp_database(scenario)


def test_official_not_found_recently_is_in_cooldown() -> None:
    def scenario() -> None:
        insert_raw_job("monzo-recent")
        insert_attempt(
            "monzo-recent",
            official_status=OFFICIAL_NOT_FOUND,
            official_resolved_at=datetime.now(timezone.utc) - timedelta(days=1),
        )

        assert selected_record_keys() == []

    with_temp_database(scenario)


def test_official_not_found_after_cooldown_is_selected() -> None:
    def scenario() -> None:
        insert_raw_job("monzo-old-not-found")
        insert_attempt(
            "monzo-old-not-found",
            official_status=OFFICIAL_NOT_FOUND,
            official_resolved_at=datetime.now(timezone.utc) - timedelta(days=8),
        )

        assert selected_record_keys() == ["monzo-old-not-found"]

    with_temp_database(scenario)


def test_never_attempted_relevant_job_beats_repeated_failed_job() -> None:
    def scenario() -> None:
        now = datetime.now(timezone.utc)
        insert_raw_job(
            "robots-never",
            source="linkedin",
            title="Senior Data Engineer",
            company_name="Robots & Pencils",
            apply_url="https://www.linkedin.com/jobs/view/111",
        )
        insert_raw_job(
            "robots-repeated",
            source="linkedin",
            title="Senior Data Engineer",
            company_name="Robots & Pencils",
            apply_url="https://www.linkedin.com/jobs/view/222",
        )
        insert_attempt(
            "robots-repeated",
            source="linkedin",
            status="blocked",
            official_status=OFFICIAL_NOT_FOUND,
            official_resolved_at=now - timedelta(days=8),
            attempted_at=now - timedelta(days=8),
            attempt_count=6,
        )

        jobs = load_jobs_to_enrich(
            limit=2,
            minimum_words=40,
            source=None,
            retry_failed=False,
            force=False,
        )

        assert jobs[0]["record_key"] == "robots-never"
        assert jobs[0]["description_state"] == "NEEDS_ENRICHMENT"
        assert jobs[0]["needs_official_resolution"] is True

    with_temp_database(scenario)


def test_default_batch_can_select_more_than_five_jobs() -> None:
    def scenario() -> None:
        for index in range(6):
            insert_raw_job(
                f"batch-{index}",
                source="linkedin",
                title="Senior Data Engineer",
                company_name=f"Company {index}",
                apply_url=f"https://www.linkedin.com/jobs/view/{index}",
            )

        jobs = load_jobs_to_enrich(
            limit=DEFAULT_ENRICHMENT_LIMIT,
            minimum_words=40,
            source=None,
            retry_failed=False,
            force=False,
        )

        assert DEFAULT_ENRICHMENT_LIMIT == 25
        assert len(jobs) == 6

    with_temp_database(scenario)


def test_rank_21_linkedin_job_is_in_default_ui_enrichment_batch() -> None:
    def scenario() -> None:
        now = datetime.now(timezone.utc)

        for index in range(20):
            insert_raw_job(
                f"higher-priority-{index}",
                source="linkedin",
                title="Senior Data Engineer",
                company_name=f"Higher Priority {index}",
                apply_url=f"https://www.linkedin.com/jobs/view/higher-{index}",
            )

        insert_raw_job(
            "robots-pencils-rank-21",
            source="linkedin",
            title="Senior Data Engineer",
            company_name="Robots & Pencils",
            apply_url="https://www.linkedin.com/jobs/view/robots-rank-21",
        )
        insert_attempt(
            "robots-pencils-rank-21",
            source="linkedin",
            status="blocked",
            official_status=OFFICIAL_BLOCKED,
            official_resolved_at=now - timedelta(days=8),
            attempted_at=now - timedelta(days=8),
            attempt_count=5,
            http_status=429,
        )

        too_narrow_jobs = load_jobs_to_enrich(
            limit=20,
            minimum_words=40,
            source=None,
            retry_failed=False,
            force=False,
        )
        default_jobs = load_jobs_to_enrich(
            limit=DEFAULT_ENRICHMENT_LIMIT,
            minimum_words=40,
            source=None,
            retry_failed=False,
            force=False,
        )
        robots_job = next(
            job
            for job in default_jobs
            if job["record_key"] == "robots-pencils-rank-21"
        )

        assert "robots-pencils-rank-21" not in [
            job["record_key"]
            for job in too_narrow_jobs
        ]
        assert robots_job["enrichment_queue_rank"] == 21
        assert robots_job["description_state"] == "NEEDS_ENRICHMENT"
        assert robots_job["previous_status"] == "blocked"
        assert robots_job["needs_official_resolution"] is True

    with_temp_database(scenario)


def test_batch_continues_after_individual_enrichment_failure() -> None:
    def scenario() -> None:
        insert_raw_job(
            "batch-fail",
            source="linkedin",
            title="Senior Data Engineer",
            company_name="Failure Co",
            apply_url="https://www.linkedin.com/jobs/view/333",
        )
        insert_raw_job(
            "batch-continue",
            source="linkedin",
            title="Senior Data Engineer",
            company_name="Success Co",
            apply_url="https://www.linkedin.com/jobs/view/444",
        )
        jobs = load_jobs_to_enrich(
            limit=DEFAULT_ENRICHMENT_LIMIT,
            minimum_words=40,
            source=None,
            retry_failed=False,
            force=False,
        )
        original_processor = enrich_jobs.process_enrichment_job

        def fake_processor(job: dict, client, **kwargs) -> EnrichmentProcessingResult:
            if job["record_key"] == "batch-fail":
                raise RuntimeError("synthetic fetch failure")

            return EnrichmentProcessingResult(
                result=JobDescriptionResult(
                    requested_url=job["apply_url"],
                    final_url=job["apply_url"],
                    status="no_description",
                    http_status=200,
                    extraction_method="test",
                    description="",
                    word_count=0,
                    error_message="No description found.",
                ),
                stored_status="no_description",
                stored_error="No description found.",
                identity_validation=None,
                official_resolution=None,
                updated=False,
            )

        try:
            enrich_jobs.process_enrichment_job = fake_processor
            summary = process_enrichment_batch(
                jobs=jobs,
                client=object(),
                delay_seconds=0,
            )
        finally:
            enrich_jobs.process_enrichment_job = original_processor

        assert summary.jobs_processed == 2
        assert summary.totals["fetch_error"] == 1
        assert summary.totals["no_description"] == 1

        with database.get_connection() as connection:
            attempt_count = connection.execute(
                """
                SELECT COUNT(*)
                FROM job_enrichment_attempts
                """
            ).fetchone()[0]

        assert attempt_count == 2

    with_temp_database(scenario)


def test_full_description_lensa_without_official_url_is_selected() -> None:
    def scenario() -> None:
        insert_raw_job(
            "monzo-full",
            description=DESCRIPTION,
        )

        jobs = selected_jobs()

        assert [job["record_key"] for job in jobs] == ["monzo-full"]
        assert jobs[0]["needs_description_enrichment"] is False
        assert jobs[0]["needs_official_resolution"] is True

    with_temp_database(scenario)


def test_direct_greenhouse_full_description_is_not_selected() -> None:
    def scenario() -> None:
        insert_raw_job(
            record_key="greenhouse-full",
            source="greenhouse",
            title="Staff Analytics Engineer",
            company_name="Monzo",
            description=DESCRIPTION,
            apply_url=GREENHOUSE_MONZO_URL,
        )

        assert selected_record_keys() == []

    with_temp_database(scenario)


def test_enriched_aggregator_page_still_triggers_official_resolution_when_missing() -> None:
    validation = JobIdentityValidation(
        accepted=True,
        confidence=1.0,
        title_similarity=1.0,
        company_similarity=1.0,
        occupation_match=True,
        reason="identity accepted",
    )
    result = JobDescriptionResult(
        requested_url=LENSA_MONZO_URL,
        final_url=LENSA_MONZO_URL,
        status="enriched",
        http_status=200,
        extraction_method="json_ld",
        description=DESCRIPTION,
        word_count=len(DESCRIPTION.split()),
        error_message=None,
        resolved_title="Staff Analytics Engineer",
        resolved_company="Monzo",
        resolved_location="Remote",
    )

    assert should_attempt_official_resolution(
        job={
            "source": "lensa",
            "apply_url": LENSA_MONZO_URL,
            "official_url_status": None,
        },
        enrichment_result=result,
        identity_validation=validation,
    )
    assert not should_attempt_official_resolution(
        job={
            "source": "lensa",
            "apply_url": LENSA_MONZO_URL,
            "official_url_status": OFFICIAL_FOUND_VERIFIED,
        },
        enrichment_result=result,
        identity_validation=validation,
    )


def test_monzo_historical_lensa_record_resolves_official_url_without_refetching_lensa() -> None:
    original_fetch = enrich_jobs.fetch_job_description
    original_resolve = enrich_jobs.resolve_official_job

    def scenario() -> None:
        insert_raw_job("monzo-old")
        insert_attempt("monzo-old", official_status=None)
        job = selected_jobs()[0]

        def forbidden_fetch(*args, **kwargs):
            raise AssertionError("Lensa page should not be refetched")

        def fake_resolve(job: dict, client: httpx.Client, **kwargs):
            description_result = JobDescriptionResult(
                requested_url=GREENHOUSE_MONZO_URL,
                final_url=GREENHOUSE_MONZO_URL,
                status="enriched",
                http_status=200,
                extraction_method="json_ld",
                description=DESCRIPTION,
                word_count=len(DESCRIPTION.split()),
                error_message=None,
                resolved_title="Staff Analytics Engineer",
                resolved_company="Monzo",
                resolved_location="Remote",
            )
            identity_validation = JobIdentityValidation(
                accepted=True,
                confidence=1.0,
                title_similarity=1.0,
                company_similarity=1.0,
                occupation_match=True,
                reason="identity accepted",
            )

            # P1c-2 4C: the chain is admitted, as discovery does before a save.
            admit_chain_to_registry(ownership_proof("Monzo", "https://boards.greenhouse.io/monzo", GREENHOUSE_MONZO_URL), "Monzo")
            return OfficialJobResolutionResult(
                status=OFFICIAL_FOUND_VERIFIED,
                official_job_url=GREENHOUSE_MONZO_URL,
                official_url_source="employer",
                official_url_resolved_at=datetime.now(timezone.utc),
                official_url_confidence=1.0,
                official_url_validation_reason="identity accepted",
                resolved_title="Staff Analytics Engineer",
                resolved_company="Monzo",
                resolved_location="Remote",
                description_result=description_result,
                identity_validation=identity_validation,
                # P1c-1: verification requires independently attested ownership.
                employer_provenance=ownership_proof("Monzo", "https://boards.greenhouse.io/monzo",
                                                    GREENHOUSE_MONZO_URL),
                ownership_attestation="chain",
            )

        enrich_jobs.fetch_job_description = forbidden_fetch
        enrich_jobs.resolve_official_job = fake_resolve

        try:
            with httpx.Client() as client:
                processed = process_enrichment_job(job, client)

            save_enrichment_attempt(
                job=job,
                result=processed.result,
                status=processed.stored_status,
                error_message=processed.stored_error,
                identity_validation=processed.identity_validation,
                official_resolution=processed.official_resolution,
            )
        finally:
            enrich_jobs.fetch_job_description = original_fetch
            enrich_jobs.resolve_official_job = original_resolve

        with database.get_connection() as connection:
            row = connection.execute(
                """
                SELECT
                    raw_jobs.apply_url,
                    attempts.official_job_url,
                    attempts.official_url_status,
                    attempts.official_url_source,
                    attempts.official_url_confidence
                FROM raw_jobs
                INNER JOIN job_enrichment_attempts AS attempts
                    ON raw_jobs.record_key = attempts.record_key
                WHERE raw_jobs.record_key = 'monzo-old'
                """
            ).fetchone()

        assert row[0] == LENSA_MONZO_URL
        assert row[1] == GREENHOUSE_MONZO_URL
        assert row[2] == OFFICIAL_FOUND_VERIFIED
        assert row[3] == "employer"
        assert row[4] == 1.0

        target = select_job_open_target(
            {
                "apply_url": row[0],
                "official_job_url": row[1],
                "official_url_status": row[2],
            }
        )

        assert target.label == "Open official job"
        assert target.url == GREENHOUSE_MONZO_URL

    with_temp_database(scenario)


def test_needs_official_resolution_direct_function() -> None:
    now = datetime(2026, 10, 2, tzinfo=timezone.utc)

    assert needs_official_resolution(
        {
            "source": "lensa",
            "apply_url": LENSA_MONZO_URL,
            "official_url_status": None,
        },
        now=now,
    )
    assert not needs_official_resolution(
        {
            "source": "lensa",
            "apply_url": LENSA_MONZO_URL,
            "official_url_status": OFFICIAL_NOT_FOUND,
            "official_url_resolved_at": now - timedelta(days=1),
        },
        now=now,
    )
    assert needs_official_resolution(
        {
            "source": "lensa",
            "apply_url": LENSA_MONZO_URL,
            "official_url_status": OFFICIAL_NOT_FOUND,
            "official_url_resolved_at": now - timedelta(days=8),
        },
        now=now,
    )


def test_glassdoor_digest_without_description_is_selected_for_resolution() -> None:
    def scenario() -> None:
        insert_raw_job(
            "glassdoor-new",
            source="glassdoor",
            title="Data Engineer",
            company_name="Example Co",
            apply_url=GLASSDOOR_URL,
        )

        jobs = selected_jobs()

        assert [
            job["record_key"]
            for job in jobs
        ] == ["glassdoor-new"]
        assert jobs[0]["needs_official_resolution"] is True

    with_temp_database(scenario)


def test_linkedin_missing_description_is_selected_for_official_resolution() -> None:
    def scenario() -> None:
        insert_raw_job(
            "linkedin-machinify",
            source="linkedin",
            title="Senior Data Engineer - Analytics",
            company_name="Machinify",
            apply_url="https://www.linkedin.com/jobs/view/4469362702/",
        )

        jobs = selected_jobs()

        assert [job["record_key"] for job in jobs] == ["linkedin-machinify"]
        assert jobs[0]["needs_description_enrichment"] is True
        assert jobs[0]["needs_official_resolution"] is True

    with_temp_database(scenario)


def test_indeed_incomplete_description_is_selected_for_official_resolution() -> None:
    def scenario() -> None:
        insert_raw_job(
            "indeed-incomplete",
            source="indeed",
            title="Senior Analytics Engineer",
            company_name="Example Co",
            description="Short alert summary with no requirements.",
            apply_url="https://www.indeed.com/viewjob?jk=123",
        )

        jobs = selected_jobs()

        assert [job["record_key"] for job in jobs] == ["indeed-incomplete"]
        assert jobs[0]["needs_description_enrichment"] is True
        assert jobs[0]["needs_official_resolution"] is True

    with_temp_database(scenario)


def test_unknown_source_missing_description_can_use_official_resolution() -> None:
    def scenario() -> None:
        insert_raw_job(
            "unknown-source",
            source="newboard",
            title="Senior Data Engineer",
            company_name="Example Co",
            apply_url="https://jobs.example-board.test/job/123",
        )

        jobs = selected_jobs()

        assert [job["record_key"] for job in jobs] == ["unknown-source"]
        assert jobs[0]["needs_official_resolution"] is True

    with_temp_database(scenario)


def linkedin_related_jobs_response(title: str, company: str) -> httpx.Response:
    html = job_posting_html(title=title, company=company, description="").replace(
        "<body></body>",
        "<body><main><section class='related-jobs'><h2>Unrelated Product Manager</h2>"
        f"<p>{DESCRIPTION} {DESCRIPTION}</p></section></main></body>",
    )
    return httpx.Response(200, headers={"content-type": "text/html"}, text=html)


def test_linkedin_incomplete_direct_fetch_uses_official_fallback() -> None:
    def scenario() -> None:
        title = "Senior Data Engineer - Analytics"
        company = "Machinify"
        source_url = "https://www.linkedin.com/jobs/view/4469362702/"
        ats_url = "https://boards.greenhouse.io/machinify/jobs/123"
        insert_raw_job(
            "linkedin-fallback", source="linkedin", title=title, company_name=company, apply_url=source_url,
        )
        job = selected_jobs()[0]
        routes = {
            source_url: linkedin_related_jobs_response(title, company),
            ats_url: httpx.Response(200, headers={"content-type": "text/html"},
                                    text=job_posting_html(title=title, company=company)),
        }
        with (
            mock_client(routes) as client,
            patch.object(employer_careers, "discover_employer_candidates", return_value=[]),
            patch.object(official_job_resolver, "discover_ats_candidates",
                         return_value=[OfficialJobCandidate(url=ats_url, label=title, source="greenhouse")]),
        ):
            summary = process_enrichment_batch([job], client)
        assert summary.descriptions_updated == 1
        with database.get_connection() as connection:
            assert connection.execute("SELECT description FROM raw_jobs").fetchone() == (DESCRIPTION,)
            # P1c-1: the ATS tenant's ownership is not attested -> matched posting.
            assert connection.execute(
                "SELECT official_job_url, official_url_status, final_url FROM job_enrichment_attempts"
            ).fetchone() == (None, OFFICIAL_MATCHED_UNVERIFIED, ats_url)

    with_temp_database(scenario)


def test_linkedin_unowned_html_retains_existing_description_when_fallback_fails() -> None:
    def scenario() -> None:
        job = dict(record_key="linkedin-existing", source="linkedin", title="Staff Data Engineer",
                   company_name="Example Co", location="Remote",
                   apply_url="https://www.linkedin.com/jobs/view/4469362702/",
                   current_word_count=len(DESCRIPTION.split()), needs_description_enrichment=True)
        insert_raw_job(
            job["record_key"], source=job["source"], title=job["title"], company_name=job["company_name"],
            apply_url=job["apply_url"], description=DESCRIPTION,
        )
        routes = {job["apply_url"]: linkedin_related_jobs_response(job["title"], job["company_name"])}
        with (
            mock_client(routes) as client,
            patch.object(employer_careers, "discover_employer_candidates", return_value=[]),
            patch.object(official_job_resolver, "discover_ats_candidates", return_value=[]),
            patch.object(official_job_resolver, "search_candidates", return_value=[]) as search,
        ):
            summary = process_enrichment_batch([job], client)
        search.assert_called_once()
        assert summary.descriptions_updated == 0
        with database.get_connection() as connection:
            assert connection.execute(
                "SELECT description, description_updated_at FROM raw_jobs"
            ).fetchone() == (DESCRIPTION, None)
            assert connection.execute(
                "SELECT status, official_url_status FROM job_enrichment_attempts"
            ).fetchone() == ("no_description", OFFICIAL_NOT_FOUND)

    with_temp_database(scenario)


def test_linkedin_unowned_html_uses_verified_employer_fallback() -> None:
    from src.test_official_job_resolver import BASK_CAREERS, BASK_POST, bask_site

    def scenario() -> None:
        title, company = "Data Engineer", "Bask Health"
        source_url = "https://www.linkedin.com/jobs/view/4469362702/"
        insert_raw_job(
            "linkedin-employer", source="linkedin", title=title, company_name=company, apply_url=source_url,
        )
        job = selected_jobs()[0]
        pages = bask_site()
        routes = {url: httpx.Response(200, headers={"content-type": "text/html"}, text=page)
                  for url, page in pages.items()}
        routes[source_url] = linkedin_related_jobs_response(title, company)

        def search(searched_job, client):
            searched_job["public_search_trace"] = {"organic_results": [{"url": BASK_CAREERS}]}
            return []

        with (
            mock_client(routes) as client,
            patch.dict(employer_careers.CAREERS_CACHE, clear=True),
            patch.object(official_job_resolver, "discover_ats_candidates", return_value=[]),
            patch.object(official_job_resolver, "search_candidates", side_effect=search),
        ):
            summary = process_enrichment_batch([job], client)
        assert summary.descriptions_updated == 1
        with database.get_connection() as connection:
            assert connection.execute(
                "SELECT official_job_url, official_url_status, official_url_source FROM job_enrichment_attempts"
            ).fetchone() == (BASK_POST, OFFICIAL_FOUND_VERIFIED, "employer")
            saved_description, = connection.execute("SELECT description FROM raw_jobs").fetchone()
            assert "stakeholder-ready data products" in saved_description
            assert "Unrelated Product Manager" not in saved_description

    with_temp_database(scenario)


def test_direct_greenhouse_valid_description_skips_official_search() -> None:
    original_resolve = enrich_jobs.resolve_official_job

    def scenario() -> None:
        insert_raw_job(
            record_key="greenhouse-valid",
            source="greenhouse",
            title="Staff Analytics Engineer",
            company_name="Monzo",
            apply_url=GREENHOUSE_MONZO_URL,
        )
        job = selected_jobs()[0]

        def forbidden_resolve(*args, **kwargs):
            raise AssertionError("Official search should not run after a valid ATS fetch")

        enrich_jobs.resolve_official_job = forbidden_resolve

        try:
            with mock_client(
                {
                    GREENHOUSE_MONZO_URL: httpx.Response(
                        200,
                        text=job_posting_html(
                            title="Staff Analytics Engineer",
                            company="Monzo",
                        ),
                        headers={"content-type": "text/html"},
                    )
                }
            ) as client:
                result = process_enrichment_job(job, client)
        finally:
            enrich_jobs.resolve_official_job = original_resolve

        assert result.updated is True
        assert result.official_resolution is None

    with_temp_database(scenario)


def test_failed_official_resolution_cooldown_applies_to_linkedin() -> None:
    def scenario() -> None:
        insert_raw_job(
            "linkedin-recent-not-found",
            source="linkedin",
            title="Senior Data Engineer - Analytics",
            company_name="Machinify",
            apply_url="https://www.linkedin.com/jobs/view/4469362702/",
        )
        insert_attempt(
            "linkedin-recent-not-found",
            source="linkedin",
            official_status=OFFICIAL_NOT_FOUND,
            official_resolved_at=datetime.now(timezone.utc) - timedelta(days=1),
        )

        assert selected_record_keys() == []

    with_temp_database(scenario)


@pytest.mark.grouping_off
def test_same_duplicate_from_multiple_sources_is_selected_once() -> None:
    def scenario() -> None:
        insert_raw_job(
            "linkedin-copy",
            source="linkedin",
            title="Senior Data Engineer - Analytics",
            company_name="Machinify",
            apply_url="https://www.linkedin.com/jobs/view/4469362702/",
        )
        insert_raw_job(
            "lensa-copy",
            source="lensa",
            title="Senior Data Engineer - Analytics",
            company_name="Machinify",
            apply_url=LENSA_MONZO_URL,
        )

        with database.get_connection() as connection:
            connection.execute(
                """
                UPDATE raw_jobs
                SET job_fingerprint = 'machinify-senior-data-engineer'
                WHERE record_key IN ('linkedin-copy', 'lensa-copy')
                """
            )

        assert set(selected_record_keys()) == {"linkedin-copy", "lensa-copy"}

        posting_url = GREENHOUSE_MONZO_URL
        for record_key, source in (("linkedin-copy", "linkedin"), ("lensa-copy", "lensa")):
            insert_attempt(
                record_key, source=source, status="enriched",
                official_status=OFFICIAL_FOUND_VERIFIED, official_url=posting_url,
                verified_posting_key=verified_posting_key_from_url(posting_url),
            )
        assert len(selected_jobs()) == 1

    with_temp_database(scenario)


@patch.object(official_job_resolver, "search_candidates", return_value=[])  # R-01: search completes first
def test_glassdoor_full_description_is_saved(_search) -> None:
    def scenario() -> None:
        insert_raw_job(
            "glassdoor-description",
            source="glassdoor",
            title="Data Engineer",
            company_name="Example Co",
            apply_url=GLASSDOOR_URL,
        )
        job = selected_jobs()[0]

        with mock_client(
            {
                GLASSDOOR_URL: httpx.Response(
                    200,
                    text=job_posting_html(),
                    headers={"content-type": "text/html"},
                )
            }
        ) as client:
            result = process_enrichment_job(
                job,
                client,
            )

        with database.get_connection() as connection:
            stored_description = connection.execute(
                """
                SELECT description
                FROM raw_jobs
                WHERE record_key = 'glassdoor-description'
                """
            ).fetchone()[0]

        assert result.updated is True
        assert result.stored_status == "enriched"
        assert stored_description == DESCRIPTION

    with_temp_database(scenario)


def test_glassdoor_blocked_page_uses_verified_official_description() -> None:
    def scenario() -> None:
        insert_raw_job(
            "glassdoor-official",
            source="glassdoor",
            title="Data Engineer",
            company_name="Example Co",
            apply_url=GLASSDOOR_URL,
        )
        job = selected_jobs()[0]
        original_resolve = enrich_jobs.resolve_official_job

        def fake_resolve_official_job(job, client, **kwargs):
            # P1c-2 4C: the chain is admitted, as discovery does before a save.
            admit_chain_to_registry(ownership_proof("Example Co", "https://boards.greenhouse.io/example", "https://boards.greenhouse.io/example/jobs/123"), "Example Co")
            return OfficialJobResolutionResult(
                status=OFFICIAL_FOUND_VERIFIED,
                official_job_url="https://boards.greenhouse.io/example/jobs/123",
                official_url_source="greenhouse",
                official_url_resolved_at=datetime.now(timezone.utc),
                official_url_confidence=1.0,
                official_url_validation_reason="identity accepted",
                resolved_title="Data Engineer",
                resolved_company="Example Co",
                resolved_location="Remote",
                description_result=JobDescriptionResult(
                    requested_url="https://boards.greenhouse.io/example/jobs/123",
                    final_url="https://boards.greenhouse.io/example/jobs/123",
                    status="enriched",
                    http_status=200,
                    extraction_method="json_ld",
                    description=DESCRIPTION,
                    word_count=len(DESCRIPTION.split()),
                    error_message=None,
                    resolved_title="Data Engineer",
                    resolved_company="Example Co",
                    resolved_location="Remote",
                ),
                identity_validation=JobIdentityValidation(
                    accepted=True,
                    confidence=1.0,
                    title_similarity=1.0,
                    company_similarity=1.0,
                    occupation_match=True,
                    reason="accepted",
                ),
                # P1c-1: an ATS-hosted verification requires attested ownership
                # (here a chain bound to this employer and tenant).
                employer_provenance=ownership_proof(
                    "Example Co", "https://boards.greenhouse.io/example",
                    "https://boards.greenhouse.io/example/jobs/123"),
                ownership_attestation="chain",
            )

        enrich_jobs.resolve_official_job = fake_resolve_official_job

        try:
            with mock_client(
                {
                    GLASSDOOR_URL: httpx.Response(
                        403,
                        text="<html>captcha access denied</html>",
                    )
                }
            ) as client:
                result = process_enrichment_job(
                    job,
                    client,
                )
        finally:
            enrich_jobs.resolve_official_job = original_resolve

        assert result.updated is True
        assert result.official_resolution is not None
        assert result.official_resolution.status == OFFICIAL_FOUND_VERIFIED

    with_temp_database(scenario)


def test_glassdoor_blocked_without_official_match_stays_unscored() -> None:
    def scenario() -> None:
        insert_raw_job(
            "glassdoor-unresolved",
            source="glassdoor",
            title="Data Engineer",
            company_name="Example Co",
            apply_url=GLASSDOOR_URL,
        )
        job = selected_jobs()[0]
        original_resolve = enrich_jobs.resolve_official_job

        def fake_resolve_official_job(job, client, **kwargs):
            return OfficialJobResolutionResult(
                status=OFFICIAL_NOT_FOUND,
                official_job_url=None,
                official_url_source="search",
                official_url_resolved_at=datetime.now(timezone.utc),
                official_url_confidence=None,
                official_url_validation_reason="no verified match",
                resolved_title=None,
                resolved_company=None,
                resolved_location=None,
            )

        enrich_jobs.resolve_official_job = fake_resolve_official_job

        try:
            with mock_client(
                {
                    GLASSDOOR_URL: httpx.Response(
                        403,
                        text="<html>captcha access denied</html>",
                    )
                }
            ) as client:
                result = process_enrichment_job(
                    job,
                    client,
                )
        finally:
            enrich_jobs.resolve_official_job = original_resolve

        assert result.updated is False
        assert result.official_resolution is not None
        assert result.official_resolution.status == OFFICIAL_NOT_FOUND

    with_temp_database(scenario)


def test_glassdoor_failed_resolution_retries_after_cooldown() -> None:
    def scenario() -> None:
        insert_raw_job(
            "glassdoor-old",
            source="glassdoor",
            title="Data Engineer",
            company_name="Example Co",
            apply_url=GLASSDOOR_URL,
        )
        insert_attempt(
            "glassdoor-old",
            source="glassdoor",
            official_status=OFFICIAL_NOT_FOUND,
            official_resolved_at=datetime.now(timezone.utc) - timedelta(days=8),
        )

        assert selected_record_keys() == ["glassdoor-old"]

    with_temp_database(scenario)


@patch.object(official_job_resolver, "search_candidates", return_value=[])  # R-01: search completes first
def test_glassdoor_wrong_company_description_is_rejected(_search) -> None:
    def scenario() -> None:
        insert_raw_job(
            "glassdoor-wrong-company",
            source="glassdoor",
            title="Data Engineer",
            company_name="Example Co",
            apply_url=GLASSDOOR_URL,
        )
        job = selected_jobs()[0]

        with mock_client(
            {
                GLASSDOOR_URL: httpx.Response(
                    200,
                    text=job_posting_html(company="Wrong Co"),
                    headers={"content-type": "text/html"},
                )
            }
        ) as client:
            result = process_enrichment_job(
                job,
                client,
            )

        assert result.updated is False
        assert result.stored_status == "resolution_rejected"

    with_temp_database(scenario)


def test_fuzzy_historical_duplicate_does_not_reuse_before_verification() -> None:
    def scenario() -> None:
        verified_key = "greenhouse:123"
        official_url = "https://boards.greenhouse.io/robotsandpencils/jobs/123"
        full_description = " ".join(
            [
                "Responsibilities include Python SQL Snowflake AWS data "
                "pipelines and analytics engineering requirements."
            ] * 20
        )

        insert_raw_job(
            "linkedin-robots",
            source="linkedin",
            title="Senior Data Engineer",
            company_name="Robots & Pencils",
            location="United States (Remote)",
            description=full_description,
            apply_url="https://www.linkedin.com/jobs/view/111/",
        )
        insert_attempt(
            "linkedin-robots",
            source="linkedin",
            status="enriched",
            official_status=OFFICIAL_FOUND_VERIFIED,
            official_url=official_url,
            verified_posting_key=verified_key,
            description_hash_value=description_hash(full_description),
            official_resolved_title="Senior Data Engineer",
            official_resolved_company="Robots and Pencils",
            official_resolved_location="Remote only, United States",
        )
        insert_raw_job(
            "wellfound-robots",
            source="wellfound",
            title="Sr. Data Engineer",
            company_name="Robots and Pencils",
            location="Remote only, United States",
            description="short alert summary",
            apply_url=(
                "https://wellfound.com/jobs?"
                "job_listing_slug=222-sr-data-engineer"
            ),
        )

        jobs = load_jobs_to_enrich(
            limit=100,
            minimum_words=80,
            source=None,
            retry_failed=False,
            force=False,
        )

        selected_jobs_by_key = {
            job["record_key"]
            for job in jobs
        }

        assert "wellfound-robots" in selected_jobs_by_key

        selected = next(
            job
            for job in jobs
            if job["record_key"] == "wellfound-robots"
        )
        assert selected["known_official_candidate_status"] == (
            "single_candidate_needs_verification"
        )
        assert selected["known_official_candidate_key"] == verified_key

        with database.get_connection() as connection:
            raw = connection.execute(
                """
                SELECT description
                FROM raw_jobs
                WHERE record_key = 'wellfound-robots'
                """
            ).fetchone()
            attempt = connection.execute(
                """
                SELECT verified_posting_key
                FROM job_enrichment_attempts
                WHERE record_key = 'wellfound-robots'
                """
            ).fetchone()

        assert raw is not None
        assert raw[0] == "short alert summary"
        assert attempt is None

    with_temp_database(scenario)


@pytest.mark.grouping_off
def test_ambiguous_fuzzy_candidates_do_not_reuse_description() -> None:
    def scenario() -> None:
        full_description = " ".join(
            [
                "Responsibilities include Python SQL Snowflake AWS data "
                "pipelines and analytics engineering requirements."
            ] * 20
        )

        for record_key, verified_key, official_url in (
            (
                "linkedin-robots-111",
                "greenhouse:111",
                "https://boards.greenhouse.io/example/jobs/111",
            ),
            (
                "linkedin-robots-222",
                "greenhouse:222",
                "https://boards.greenhouse.io/example/jobs/222",
            ),
        ):
            insert_raw_job(
                record_key,
                source="linkedin",
                title="Senior Data Engineer",
                company_name="Example Co",
                location="Remote US",
                description=full_description,
                apply_url=f"https://www.linkedin.com/jobs/view/{record_key}/",
            )
            insert_attempt(
                record_key,
                source="linkedin",
                status="enriched",
                official_status=OFFICIAL_FOUND_VERIFIED,
                official_url=official_url,
                verified_posting_key=verified_key,
                description_hash_value=description_hash(full_description),
                official_resolved_title="Senior Data Engineer",
                official_resolved_company="Example Co",
                official_resolved_location="Remote US",
            )

        insert_raw_job(
            "wellfound-example",
            source="wellfound",
            title="Sr. Data Engineer",
            company_name="Example Co",
            location="United States (Remote)",
            description="short alert summary",
            apply_url=(
                "https://wellfound.com/jobs?"
                "job_listing_slug=999-sr-data-engineer"
            ),
        )

        jobs = load_jobs_to_enrich(
            limit=100,
            minimum_words=80,
            source=None,
            retry_failed=False,
            force=False,
        )
        selected = next(
            job
            for job in jobs
            if job["record_key"] == "wellfound-example"
        )

        assert selected["known_official_candidate_status"] == "ambiguous"
        assert selected["known_official_candidate_count"] == 2

        with database.get_connection() as connection:
            raw = connection.execute(
                """
                SELECT description
                FROM raw_jobs
                WHERE record_key = 'wellfound-example'
                """
            ).fetchone()
            attempt = connection.execute(
                """
                SELECT verified_posting_key
                FROM job_enrichment_attempts
                WHERE record_key = 'wellfound-example'
                """
            ).fetchone()

        assert raw is not None
        assert raw[0] == "short alert summary"
        assert attempt is None

    with_temp_database(scenario)


def test_authoritative_official_url_reuses_description_offline() -> None:
    def scenario() -> None:
        verified_key = "greenhouse:123"
        official_url = "https://boards.greenhouse.io/robotsandpencils/jobs/123"
        full_description = " ".join(
            [
                "Responsibilities include Python SQL Snowflake AWS data "
                "pipelines and analytics engineering requirements."
            ] * 20
        )

        insert_raw_job(
            "linkedin-robots",
            source="linkedin",
            title="Senior Data Engineer",
            company_name="Robots & Pencils",
            location="United States (Remote)",
            description=full_description,
            apply_url="https://www.linkedin.com/jobs/view/111/",
        )
        insert_attempt(
            "linkedin-robots",
            source="linkedin",
            status="enriched",
            official_status=OFFICIAL_FOUND_VERIFIED,
            official_url=official_url,
            verified_posting_key=verified_key,
            description_hash_value=description_hash(full_description),
            official_resolved_title="Senior Data Engineer",
            official_resolved_company="Robots and Pencils",
            official_resolved_location="Remote only, United States",
        )
        # P1c-1: only a stored verification with attested employer ownership may
        # confer verification by reuse (legacy rows: see the P1b reuse test).
        # P1c-2 review (approved policy 4): and only while it is linked to a
        # current registry entry for this employer and exact tenant.
        link_owner_to_registry("linkedin-robots", "Robots and Pencils",
                               "https://boards.greenhouse.io/robotsandpencils", official_url)
        insert_raw_job(
            "greenhouse-robots",
            source="greenhouse",
            title="Sr. Data Engineer",
            company_name="Robots and Pencils",
            location="Remote only, United States",
            description="short alert summary",
            apply_url=official_url,
        )

        jobs = load_jobs_to_enrich(
            limit=100,
            minimum_words=80,
            source=None,
            retry_failed=False,
            force=False,
        )

        assert "greenhouse-robots" not in [
            job["record_key"]
            for job in jobs
        ]

        with database.get_connection() as connection:
            raw = connection.execute(
                """
                SELECT description
                FROM raw_jobs
                WHERE record_key = 'greenhouse-robots'
                """
            ).fetchone()
            attempt = connection.execute(
                """
                SELECT
                    verified_posting_key,
                    description_hash,
                    matched_prior_record_key,
                    matched_prior_source,
                    reused_description
                FROM job_enrichment_attempts
                WHERE record_key = 'greenhouse-robots'
                """
            ).fetchone()

        assert raw is not None
        assert len(raw[0].split()) >= 80
        assert attempt == (
            verified_key,
            description_hash(full_description),
            "linkedin-robots",
            "linkedin",
            True,
        )

    with_temp_database(scenario)


def test_historical_candidate_page_alone_does_not_verify_source() -> None:
    def scenario() -> None:
        original_resolve = enrich_jobs.resolve_official_job
        verified_key = "greenhouse:123"
        official_url = "https://boards.greenhouse.io/robotsandpencils/jobs/123"
        full_description = " ".join(
            [
                "Responsibilities include Python SQL Snowflake AWS data "
                "pipelines and analytics engineering requirements."
            ] * 20
        )

        insert_raw_job(
            "linkedin-robots",
            source="linkedin",
            title="Senior Data Engineer",
            company_name="Robots & Pencils",
            location="United States (Remote)",
            description=full_description,
            apply_url="https://www.linkedin.com/jobs/view/111/",
        )
        insert_attempt(
            "linkedin-robots",
            source="linkedin",
            status="enriched",
            official_status=OFFICIAL_FOUND_VERIFIED,
            official_url=official_url,
            verified_posting_key=verified_key,
            description_hash_value=description_hash(full_description),
            official_resolved_title="Senior Data Engineer",
            official_resolved_company="Robots and Pencils",
            official_resolved_location="Remote only, United States",
        )
        insert_raw_job(
            "wellfound-robots",
            source="wellfound",
            title="Sr. Data Engineer",
            company_name="Robots and Pencils",
            location="Remote only, United States",
            description="short alert summary",
            apply_url=(
                "https://wellfound.com/jobs?"
                "job_listing_slug=222-sr-data-engineer"
            ),
        )

        jobs = load_jobs_to_enrich(
            limit=100,
            minimum_words=80,
            source=None,
            retry_failed=False,
            force=False,
        )
        job = next(
            job
            for job in jobs
            if job["record_key"] == "wellfound-robots"
        )

        assert job["known_official_candidate_status"] == (
            "single_candidate_needs_verification"
        )

        def fake_resolve(job: dict, client: httpx.Client, **kwargs):
            return OfficialJobResolutionResult(
                status=OFFICIAL_NOT_FOUND,
                official_job_url=None,
                official_url_source=None,
                official_url_resolved_at=datetime.now(timezone.utc),
                official_url_confidence=None,
                official_url_validation_reason="not found",
                resolved_title=None,
                resolved_company=None,
                resolved_location=None,
            )

        enrich_jobs.resolve_official_job = fake_resolve

        try:
            with mock_client(
                {
                    job["apply_url"]: httpx.Response(404),
                    official_url: httpx.Response(
                        200,
                        text=job_posting_html(
                            title="Senior Data Engineer",
                            company="Robots and Pencils",
                            location="Remote only, United States",
                            description=full_description,
                        ),
                        headers={"content-type": "text/html"},
                    ),
                }
            ) as client:
                summary = process_enrichment_batch(
                    [job],
                    client,
                )
        finally:
            enrich_jobs.resolve_official_job = original_resolve

        assert summary.descriptions_updated == 0

        with database.get_connection() as connection:
            attempt = connection.execute(
                """
                SELECT
                    verified_posting_key,
                    official_job_url,
                    reused_description,
                    matched_prior_record_key
                FROM job_enrichment_attempts
                WHERE record_key = 'wellfound-robots'
                """
            ).fetchone()

        assert attempt == (
            None,
            None,
            False,
            None,
        )

    with_temp_database(scenario)


@patch.object(official_job_resolver, "search_candidates", return_value=[])  # R-01: search completes first
def test_source_redirect_to_same_key_verifies_known_candidate(_search) -> None:
    def scenario() -> None:
        verified_key = "greenhouse:123"
        official_url = "https://boards.greenhouse.io/robotsandpencils/jobs/123"
        full_description = " ".join(
            [
                "Responsibilities include Python SQL Snowflake AWS data "
                "pipelines and analytics engineering requirements."
            ] * 20
        )

        insert_raw_job(
            "linkedin-robots",
            source="linkedin",
            title="Senior Data Engineer",
            company_name="Robots & Pencils",
            location="United States (Remote)",
            description=full_description,
            apply_url="https://www.linkedin.com/jobs/view/111/",
        )
        insert_attempt(
            "linkedin-robots",
            source="linkedin",
            status="enriched",
            official_status=OFFICIAL_FOUND_VERIFIED,
            official_url=official_url,
            verified_posting_key=verified_key,
            description_hash_value=description_hash(full_description),
            official_resolved_title="Senior Data Engineer",
            official_resolved_company="Robots and Pencils",
            official_resolved_location="Remote only, United States",
        )
        insert_raw_job(
            "wellfound-robots",
            source="wellfound",
            title="Sr. Data Engineer",
            company_name="Robots and Pencils",
            location="Remote only, United States",
            description="short alert summary",
            apply_url=(
                "https://wellfound.com/jobs?"
                "job_listing_slug=222-sr-data-engineer"
            ),
        )

        job = next(
            job
            for job in load_jobs_to_enrich(
                limit=100,
                minimum_words=80,
                source=None,
                retry_failed=False,
                force=False,
            )
            if job["record_key"] == "wellfound-robots"
        )

        with mock_client(
            {
                job["apply_url"]: httpx.Response(
                    302,
                    headers={"location": official_url},
                ),
                official_url: httpx.Response(
                    200,
                    text=job_posting_html(
                        title="Senior Data Engineer",
                        company="Robots and Pencils",
                        location="Remote only, United States",
                        description=full_description,
                    ),
                    headers={"content-type": "text/html"},
                ),
            }
        ) as client:
            summary = process_enrichment_batch(
                [job],
                client,
            )

        assert summary.descriptions_updated == 1

        with database.get_connection() as connection:
            attempt = connection.execute(
                """
                SELECT
                    verified_posting_key,
                    official_job_url,
                    reused_description,
                    matched_prior_record_key
                FROM job_enrichment_attempts
                WHERE record_key = 'wellfound-robots'
                """
            ).fetchone()

        # P1c-1: the record's own redirect identifies the posting (source-specific
        # key kept) but is not employer ownership: matched, no official URL.
        assert attempt == (
            verified_key,
            None,
            False,
            "linkedin-robots",
        )

    with_temp_database(scenario)


@pytest.mark.grouping_off
@patch.object(official_job_resolver, "search_candidates", return_value=[])  # R-01: search completes first
def test_source_redirect_to_different_key_overrides_fuzzy_candidate(_search) -> None:
    def scenario() -> None:
        historical_url = "https://boards.greenhouse.io/example/jobs/111"
        new_url = "https://boards.greenhouse.io/example/jobs/222"
        full_description = " ".join(
            [
                "Responsibilities include Python SQL Snowflake AWS data "
                "pipelines and analytics engineering requirements."
            ] * 20
        )

        insert_raw_job(
            "linkedin-example",
            source="linkedin",
            title="Senior Data Engineer",
            company_name="Example Co",
            location="Remote US",
            description=full_description,
            apply_url="https://www.linkedin.com/jobs/view/111/",
        )
        insert_attempt(
            "linkedin-example",
            source="linkedin",
            status="enriched",
            official_status=OFFICIAL_FOUND_VERIFIED,
            official_url=historical_url,
            verified_posting_key="greenhouse:111",
            description_hash_value=description_hash(full_description),
            official_resolved_title="Senior Data Engineer",
            official_resolved_company="Example Co",
            official_resolved_location="Remote US",
        )
        insert_raw_job(
            "wellfound-example",
            source="wellfound",
            title="Sr. Data Engineer",
            company_name="Example Co",
            location="United States (Remote)",
            description="short alert summary",
            apply_url=(
                "https://wellfound.com/jobs?"
                "job_listing_slug=222-sr-data-engineer"
            ),
        )

        job = next(
            job
            for job in load_jobs_to_enrich(
                limit=100,
                minimum_words=80,
                source=None,
                retry_failed=False,
                force=False,
            )
            if job["record_key"] == "wellfound-example"
        )

        with mock_client(
            {
                job["apply_url"]: httpx.Response(
                    302,
                    headers={"location": new_url},
                ),
                new_url: httpx.Response(
                    200,
                    text=job_posting_html(
                        title="Senior Data Engineer",
                        company="Example Co",
                        location="Remote US",
                        description=full_description,
                    ),
                    headers={"content-type": "text/html"},
                ),
            }
        ) as client:
            summary = process_enrichment_batch(
                [job],
                client,
            )

        assert summary.descriptions_updated == 1

        with database.get_connection() as connection:
            attempt = connection.execute(
                """
                SELECT
                    verified_posting_key,
                    official_job_url,
                    reused_description,
                    matched_prior_record_key
                FROM job_enrichment_attempts
                WHERE record_key = 'wellfound-example'
                """
            ).fetchone()

        # P1c-1: source-specific identity kept; matched, no official URL.
        assert attempt == (
            "greenhouse:222",
            None,
            False,
            None,
        )

    with_temp_database(scenario)


def test_authoritative_key_requires_verified_official_status() -> None:
    official_url = "https://boards.greenhouse.io/example/jobs/111"

    assert authoritative_verified_key_for_job(
        {
            "official_job_url": official_url,
            "official_url_status": OFFICIAL_FOUND_VERIFIED,
        }
    ) == "greenhouse:111"

    for status in (OFFICIAL_NOT_FOUND, OFFICIAL_BLOCKED, "AMBIGUOUS", None):
        assert authoritative_verified_key_for_job(
            {
                "official_job_url": official_url,
                "official_url_status": status,
            }
        ) == ""


def test_trusted_stored_key_is_authoritative() -> None:
    assert authoritative_verified_key_for_job(
        {
            "verified_posting_key": "greenhouse:123",
            "verified_posting_key_source": (
                VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED
            ),
            "verified_posting_key_trust": VERIFIED_KEY_TRUST_TRUSTED,
            "official_job_url": (
                "https://boards.greenhouse.io/example/jobs/123"
            ),
            "official_url_status": OFFICIAL_FOUND_VERIFIED,
        }
    ) == "greenhouse:123"


def test_legacy_stored_key_without_evidence_is_not_authoritative() -> None:
    assert authoritative_verified_key_for_job(
        {
            "verified_posting_key": "greenhouse:123",
        }
    ) == ""


def test_legacy_stored_key_can_be_reestablished_from_official_evidence() -> None:
    assert authoritative_verified_key_for_job(
        {
            "verified_posting_key": "greenhouse:123",
            "official_job_url": (
                "https://boards.greenhouse.io/example/jobs/123"
            ),
            "official_url_status": OFFICIAL_FOUND_VERIFIED,
        }
    ) == "greenhouse:123"


def test_conflicting_legacy_key_is_not_authoritative() -> None:
    assert authoritative_verified_key_for_job(
        {
            "verified_posting_key": "greenhouse:111",
            "official_job_url": (
                "https://boards.greenhouse.io/example/jobs/222"
            ),
            "official_url_status": OFFICIAL_FOUND_VERIFIED,
        }
    ) == ""


def test_authoritative_key_requires_accepted_resolved_candidate() -> None:
    official_url = "https://boards.greenhouse.io/example/jobs/111"

    assert authoritative_verified_key_for_job(
        {
            "resolved_candidate_url": official_url,
            "previous_status": "enriched",
            "identity_confidence": 0.91,
        }
    ) == "greenhouse:111"
    assert authoritative_verified_key_for_job(
        {
            "resolved_candidate_url": official_url,
            "previous_status": "enriched",
            "identity_confidence": None,
        }
    ) == ""
    assert authoritative_verified_key_for_job(
        {
            "resolved_candidate_url": official_url,
            "previous_status": "resolution_rejected",
            "identity_confidence": 0.91,
        }
    ) == ""
    # P1c-1: a matched-but-ownership-unverified ATS posting (found by discovery or
    # search) is never a source of cross-source identity, under any label.
    assert authoritative_verified_key_for_job(
        {
            "resolved_candidate_url": official_url,
            "previous_status": "enriched",
            "identity_confidence": 0.91,
            "official_url_status": OFFICIAL_MATCHED_UNVERIFIED,
        }
    ) == ""
    # Source identity is not ownership: no ownership-grade key either way.
    assert enrich_jobs.ownership_grade_verified_key(
        {"resolved_candidate_url": official_url, "previous_status": "enriched",
         "identity_confidence": 0.91}) == ""


def test_direct_ats_source_apply_url_is_authoritative() -> None:
    assert authoritative_verified_key_for_job(
        {
            "source": "greenhouse",
            "apply_url": "https://boards.greenhouse.io/example/jobs/111",
        }
    ) == "greenhouse:111"
    # P1c-1: the record's own ATS URL remains source-specific posting identity,
    # but it is not employer-ownership authority.
    assert enrich_jobs.ownership_grade_verified_key(
        {"source": "greenhouse", "apply_url": "https://boards.greenhouse.io/example/jobs/111"}) == ""


@pytest.mark.grouping_off
def test_legacy_untrusted_key_does_not_seed_offline_reuse() -> None:
    def scenario() -> None:
        verified_key = "greenhouse:123"
        official_url = "https://boards.greenhouse.io/example/jobs/123"
        full_description = " ".join(
            [
                "Responsibilities include Python SQL Snowflake AWS data "
                "pipelines and analytics engineering requirements."
            ] * 20
        )

        insert_raw_job(
            "legacy-linkedin",
            source="linkedin",
            title="Senior Data Engineer",
            company_name="Example Co",
            location="Remote US",
            description=full_description,
            apply_url="https://www.linkedin.com/jobs/view/111/",
        )
        insert_attempt(
            "legacy-linkedin",
            source="linkedin",
            status="enriched",
            official_status=OFFICIAL_FOUND_VERIFIED,
            official_url=official_url,
            verified_posting_key=verified_key,
            description_hash_value=description_hash(full_description),
            official_resolved_title="Senior Data Engineer",
            official_resolved_company="Example Co",
            official_resolved_location="Remote US",
            trusted_verified_key=False,
        )
        insert_raw_job(
            "direct-greenhouse",
            source="greenhouse",
            title="Senior Data Engineer",
            company_name="Example Co",
            location="Remote US",
            description="short alert summary",
            apply_url=official_url,
        )

        jobs = load_jobs_to_enrich(
            limit=100,
            minimum_words=80,
            source=None,
            retry_failed=False,
            force=False,
        )

        assert "direct-greenhouse" in {
            job["record_key"]
            for job in jobs
        }

        with database.get_connection() as connection:
            raw = connection.execute(
                """
                SELECT description
                FROM raw_jobs
                WHERE record_key = 'direct-greenhouse'
                """
            ).fetchone()
            attempt = connection.execute(
                """
                SELECT verified_posting_key
                FROM job_enrichment_attempts
                WHERE record_key = 'direct-greenhouse'
                """
            ).fetchone()

        assert raw is not None
        assert raw[0] == "short alert summary"
        assert attempt is None

    with_temp_database(scenario)


def test_targeted_retry_sql_scope_preserves_selected_records_and_status() -> None:
    def scenario() -> None:
        for key, status in [
            ("retry-deferred", "SEARCH_DEFERRED"),
            ("retry-insufficient", "INSUFFICIENT_IDENTITY"),
            ("not-targeted", "OFFICIAL_NOT_FOUND"),
        ]:
            insert_raw_job(
                key, source="lensa", title="Senior Analytics Engineer",
                company_name="Seismic",
                apply_url=f"https://lensa.com/jobs/{key}",
            )
            insert_attempt(key, source="lensa", official_status=status)
        kwargs = dict(
            limit=20, minimum_words=80, source=None, retry_failed=False,
            force=False, retry_official_search=True, deduplicate=False,
        )
        baseline = load_jobs_to_enrich(**kwargs)
        phases: dict[str, float] = {}
        scoped = load_jobs_to_enrich(
            **kwargs, targeted_retry_only=True, load_timing=phases
        )
        assert [job["record_key"] for job in scoped] == [
            job["record_key"] for job in baseline
        ]
        assert {job["record_key"] for job in scoped} == {
            "retry-deferred", "retry-insufficient"
        }
        assert all(job["needs_official_resolution"] for job in scoped)
        assert "load_sql_ms" in phases
        assert "admission_gate_ms" in phases

    with_temp_database(scenario)


def test_expired_linkedin_redirect_cannot_be_extracted_as_a_job() -> None:
    original = "https://www.linkedin.com/jobs/view/4470007344/"
    expired = ("https://www.linkedin.com/jobs/lead-data-analyst-jobs"
               "?trk=expired_jd_redirect")
    fake_html = job_posting_html(
        title="Lead Data Analyst", company="Unrelated Employer",
        description=DESCRIPTION,
    )
    with mock_client({
        original: httpx.Response(302, headers={"location": expired}),
        expired: httpx.Response(
            200, text=fake_html, headers={"content-type": "text/html"},
        ),
    }) as client:
        fetched = fetch_job_description(original, client)
    assert fetched.status == "no_description"
    assert fetched.word_count == 0
    assert fetched.description == ""
    assert fetched.final_url == expired
    assert "redirected" in str(fetched.error_message)

    assert is_unsafe_linkedin_posting_redirect(original, expired)
    assert is_unsafe_linkedin_posting_redirect(
        original, "https://www.linkedin.com/jobs/search/?keywords=data",
    )
    assert is_unsafe_linkedin_posting_redirect(
        original, "https://www.linkedin.com/jobs/view/1234567890/",
    )
    assert not is_unsafe_linkedin_posting_redirect(
        original, "https://www.linkedin.com/jobs/view/4470007344/?trk=email",
    )


def test_expired_linkedin_redirect_rejected_even_if_extractor_reports_enriched() -> None:
    original = "https://www.linkedin.com/jobs/view/4470007344/"
    expired = ("https://www.linkedin.com/jobs/lead-data-analyst-jobs"
               "?trk=expired_jd_redirect")
    fake_result = JobDescriptionResult(
        requested_url=original, final_url=expired,
        status="enriched", http_status=200,
        extraction_method="html_selector", description=DESCRIPTION,
        word_count=len(DESCRIPTION.split()), error_message=None,
    )
    job = {
        "record_key": "linkedin-expired-identity",
        "source": "linkedin",
        "title": "Sr Business Data Analyst",
        "company_name": "Point32Health",
        "location": "United States (Remote)",
        "apply_url": original,
        "current_word_count": 76,
        "needs_description_enrichment": True,
        "description": "Thin original alert",
    }
    not_found = OfficialJobResolutionResult(
        status=OFFICIAL_NOT_FOUND, official_job_url=None,
        official_url_source="search",
        official_url_resolved_at=datetime.now(timezone.utc),
        official_url_confidence=None,
        official_url_validation_reason="no matching official posting",
        resolved_title=None, resolved_company=None, resolved_location=None,
    )
    with (
        patch.object(enrich_jobs, "fetch_job_description", return_value=fake_result),
        patch.object(enrich_jobs, "resolve_official_job", return_value=not_found),
        patch.object(enrich_jobs, "update_job_description") as update,
    ):
        with httpx.Client() as client:
            result = process_enrichment_job(job, client)
    assert not result.updated
    assert result.stored_status == "resolution_rejected"
    assert result.identity_validation is not None
    assert not result.identity_validation.accepted
    assert "redirected" in result.identity_validation.reason
    update.assert_not_called()
    assert result.official_resolution.status == OFFICIAL_NOT_FOUND
    with patch.object(enrich_jobs, "get_connection") as connections:
        try:
            save_enrichment_attempt(
                job=job, result=fake_result, status="enriched",
            )
        except ValueError as error:
            assert "LinkedIn posting redirect" in str(error)
        else:
            raise AssertionError("Unsafe redirect must fail before persistence")
        connections.assert_not_called()


def test_valid_linkedin_posting_requires_fetched_identity() -> None:
    original = "https://www.linkedin.com/jobs/view/4470007344/"
    base = {
        "source": "linkedin", "title": "Sr Business Data Analyst",
        "company_name": "Point32Health", "location": "United States (Remote)",
        "apply_url": original,
    }
    missing_metadata = JobDescriptionResult(
        requested_url=original, final_url=original,
        status="enriched", http_status=200, extraction_method="html_selector",
        description=DESCRIPTION, word_count=len(DESCRIPTION.split()),
        error_message=None,
    )
    validation = enrich_jobs.validate_enrichment_identity(base, missing_metadata)
    assert not validation.accepted
    assert validation.reason == "resolved identity metadata unavailable"
    valid_metadata = JobDescriptionResult(
        **{**missing_metadata.__dict__,
           "resolved_title": "Sr Business Data Analyst",
           "resolved_company": "Point32Health",
           "resolved_location": "United States (Remote)",
           "resolved_location_source": "job_posting"},
    )
    assert enrich_jobs.validate_enrichment_identity(base, valid_metadata).accepted


def test_unverified_official_search_cannot_claim_source_description_provenance() -> None:
    def scenario() -> None:
        key = "description-source-from-linkedin"
        original = "https://www.linkedin.com/jobs/view/4470007344/"
        insert_raw_job(
            key, source="linkedin", title="Sr Business Data Analyst",
            company_name="Point32Health", apply_url=original,
        )
        source_result = JobDescriptionResult(
            requested_url=original, final_url=original,
            status="enriched", http_status=200,
            extraction_method="html_selector", description=DESCRIPTION,
            word_count=len(DESCRIPTION.split()), error_message=None,
            resolved_title="Sr Business Data Analyst",
            resolved_company="Point32Health",
        )
        job = {
            "record_key": key, "source": "linkedin", "apply_url": original,
            "title": "Sr Business Data Analyst",
            "company_name": "Point32Health",
        }
        validation = enrich_jobs.validate_enrichment_identity(job, source_result)
        assert validation.accepted
        unresolved = OfficialJobResolutionResult(
            status=OFFICIAL_NOT_FOUND, official_job_url=None,
            official_url_source="search",
            official_url_resolved_at=datetime.now(timezone.utc),
            official_url_confidence=None,
            official_url_validation_reason="official company mismatch",
            resolved_title=None, resolved_company=None, resolved_location=None,
        )
        save_enrichment_attempt(
            job=job, result=source_result, status="enriched",
            identity_validation=validation, official_resolution=unresolved,
        )
        with database.get_connection() as connection:
            row = connection.execute(
                "SELECT description_source, official_url_source, "
                "verified_posting_key FROM job_enrichment_attempts "
                "WHERE record_key = ?", [key],
            ).fetchone()
        assert row == ("html_selector", "search", None)

    with_temp_database(scenario)


# --------------------------------------------------------------------------
# P1b (approved P1a contract): save-time enforcement, alternate trust paths,
# description privileges and per-source counters. Real batch/save/reuse entry
# points over a temporary database and mocked HTTP; no live search.
# --------------------------------------------------------------------------
P1B_COMPANY = "Acme Analytics"
P1B_TITLE = "Senior Data Engineer"
P1B_GH = "https://job-boards.greenhouse.io/acmeanalytics/jobs/101"
P1B_GH_API = "https://boards-api.greenhouse.io/v1/boards/acmeanalytics/jobs?content=true"


def p1b_posting(company: str | None = P1B_COMPANY, title: str = P1B_TITLE, text: str = DESCRIPTION) -> str:
    node = {"@context": "https://schema.org", "@type": "JobPosting", "title": title,
            "jobLocation": {"@type": "Place", "address": {"addressLocality": "Remote", "addressCountry": "US"}},
            "description": text * 2}
    if company:
        node["hiringOrganization"] = {"@type": "Organization", "name": company}
    return f"<html><head><script type='application/ld+json'>{json.dumps(node)}</script></head></html>"


def p1b_guessed_routes(company_slug: str = "acmeanalytics", posting_id: int = 101,
                       ats_company: str = P1B_COMPANY) -> dict:
    url = f"https://job-boards.greenhouse.io/{company_slug}/jobs/{posting_id}"
    return {f"https://boards-api.greenhouse.io/v1/boards/{company_slug}/jobs?content=true":
            {"jobs": [{"id": posting_id, "title": P1B_TITLE, "absolute_url": url}]},
            url: p1b_posting(ats_company)}


def p1b_run_batch(record_keys, routes, redirects=None):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if redirects and url in redirects:
            return httpx.Response(302, headers={"location": redirects[url]}, request=request)
        body = routes.get(url)
        if body is None:
            return httpx.Response(404, request=request)
        if isinstance(body, str):
            return httpx.Response(200, text=body, headers={"content-type": "text/html"}, request=request)
        return httpx.Response(200, json=body, request=request)

    employer_careers.CAREERS_CACHE.clear()
    from src.enrichment.ats import ATS_DISCOVERY_CACHE
    ATS_DISCOVERY_CACHE.clear()
    jobs = [job for job in selected_jobs() if job["record_key"] in record_keys]
    assert [job["record_key"] for job in jobs] == list(record_keys)
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client, \
            patch.object(official_job_resolver, "search_candidates", return_value=[]), \
            patch.object(official_job_resolver, "fetch_dynamic_job_description", return_value=None):
        return process_enrichment_batch(jobs, client)


def p1b_attempt(record_key: str) -> dict:
    with database.get_connection() as connection:
        cursor = connection.execute("SELECT * FROM job_enrichment_attempts WHERE record_key = ?", [record_key])
        names = [column[0] for column in cursor.description]
        row = cursor.fetchone()
    return dict(zip(names, row)) if row else {}


def p1b_description(record_key: str) -> str:
    with database.get_connection() as connection:
        return connection.execute("SELECT description FROM raw_jobs WHERE record_key = ?",
                                  [record_key]).fetchone()[0] or ""


def p1b_assert_no_cross_source_authority(attempt: dict, label: str) -> None:
    """No ownership-grade key, and no identity key derivable from the matched URL,
    under any provenance label (the row as the enrichment loader would see it)."""
    from src.verified_posting_identity import TRUSTED_VERIFIED_KEY_SOURCES
    row = dict(attempt, resolved_candidate_url=attempt.get("final_url"),
               previous_status=attempt.get("status"))
    assert enrich_jobs.ownership_grade_verified_key(row) == "", f"{label}: ownership-grade key"
    assert authoritative_verified_key_for_job(row) == "", f"{label}: cross-source identity key"
    assert not (attempt.get("verified_posting_key_trust") == "trusted"
                and attempt.get("verified_posting_key_source") in TRUSTED_VERIFIED_KEY_SOURCES), (
        f"{label}: trusted key {attempt.get('verified_posting_key_source')}")


def p1b_assert_no_official_trust(attempt: dict, label: str) -> None:
    assert attempt.get("official_url_status") != OFFICIAL_FOUND_VERIFIED, (
        f"{label}: persisted FOUND_VERIFIED from {attempt.get('official_url_source')}")
    assert attempt.get("verified_posting_key_source") != VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED, (
        f"{label}: persisted official_found_verified trusted key {attempt.get('verified_posting_key')}")


def test_p1b_guessed_tenant_saves_matched_description_without_official_trust() -> None:
    def scenario() -> None:
        insert_raw_job("p1b-guessed", source="linkedin", title=P1B_TITLE, company_name=P1B_COMPANY,
                       location="Remote, US",  # a guessed board needs a confirmed location
                       apply_url="https://www.linkedin.com/jobs/view/4400000001/")
        summary = p1b_run_batch(["p1b-guessed"], p1b_guessed_routes())
        attempt = p1b_attempt("p1b-guessed")
        outcomes = summary.source_outcomes["linkedin"]
        # Retained under the approved matched-description policy.
        assert len(p1b_description("p1b-guessed").split()) >= 80
        assert (outcomes["descriptions_updated"], outcomes["newly_recovered_complete"]) == (1, 1)
        assert sum(o["descriptions_updated"] for o in summary.source_outcomes.values()) == summary.descriptions_updated
        # Not an ownership-verified official posting. Collect every violation.
        from src.actionability import trusted_key
        reusable = {row["record_key"] for row in enrich_jobs.load_verified_reuse_candidates(minimum_words=40)}
        violations = [message for failed, message in (
            (outcomes["newly_verified"] != 0, "counted as newly verified"),
            (attempt["official_url_status"] == OFFICIAL_FOUND_VERIFIED,
             f"persisted FOUND_VERIFIED (source={attempt['official_url_source']})"),
            (attempt["verified_posting_key_source"] == VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED,
             "persisted an official_found_verified trusted key"),
            (bool(trusted_key(attempt)), "actionability trusted_key() treats it as employer-verified"),
            ("p1b-guessed" in reusable, "became an authoritative cross-source reuse source"),
        ) if failed]
        assert not violations, "guessed Greenhouse tenant: " + "; ".join(violations)
        # P1c-1 positive: an explicitly matched (not verified) posting, counted once.
        assert attempt["official_url_status"] == OFFICIAL_MATCHED_UNVERIFIED
        assert attempt["official_job_url"] is None and attempt["final_url"] == P1B_GH
        assert attempt["description_source"] == enrich_jobs.DESCRIPTION_SOURCE_MATCHED_UNVERIFIED
        assert outcomes["newly_matched"] == 1
        p1b_assert_no_cross_source_authority(attempt, "guessed Greenhouse tenant")

    with_temp_database(scenario)


def test_p1b_vatica_vida_mismatch_keeps_existing_description_and_saves_nothing_trusted() -> None:
    existing = " ".join(["Partial source description for the Vatica Health data engineering role."] * 6)

    def scenario() -> None:
        insert_raw_job("p1b-vatica", source="linkedin", title=P1B_TITLE, company_name="Vatica Health",
                       description=existing, apply_url="https://www.linkedin.com/jobs/view/4400000002/")
        summary = p1b_run_batch(["p1b-vatica"], p1b_guessed_routes("vaticahealth", 7, "Vida Health"))
        attempt = p1b_attempt("p1b-vatica")
        assert p1b_description("p1b-vatica") == existing, "Vida Health description replaced the Vatica alert's"
        assert summary.source_outcomes["linkedin"]["newly_verified"] == 0
        p1b_assert_no_official_trust(attempt, "Vatica Health vs Vida Health")
        # P1c-1: not even a matched posting, and no key of any grade.
        assert attempt.get("official_url_status") != OFFICIAL_MATCHED_UNVERIFIED
        assert summary.source_outcomes["linkedin"]["newly_matched"] == 0
        assert attempt.get("final_url") != "https://job-boards.greenhouse.io/vaticahealth/jobs/7"
        p1b_assert_no_cross_source_authority(attempt, "Vatica Health vs Vida Health")

    with_temp_database(scenario)


def p1b_found(url: str = P1B_GH, source: str = "greenhouse", company: str = P1B_COMPANY, provenance=None):
    from src.enrichment.job_description import extract_job_description_from_html
    from src.enrichment.job_identity import validate_job_identity
    fetched = extract_job_description_from_html(url, url, 200, p1b_posting(company))
    identity = validate_job_identity(original_title=P1B_TITLE, original_company=P1B_COMPANY,
                                     resolved_title=fetched.resolved_title, resolved_company=fetched.resolved_company,
                                     original_location="Remote", resolved_location=fetched.resolved_location)
    assert identity.accepted
    resolution = OfficialJobResolutionResult(
        status=OFFICIAL_FOUND_VERIFIED, official_job_url=url, official_url_source=source,
        official_url_resolved_at=datetime.now(timezone.utc), official_url_confidence=identity.confidence,
        official_url_validation_reason=identity.reason, resolved_title=fetched.resolved_title,
        resolved_company=fetched.resolved_company, resolved_location=fetched.resolved_location,
        description_result=fetched, identity_validation=identity, employer_provenance=provenance)
    return fetched, identity, resolution


def p1b_save_found(record_key: str, resolution_source: str, *, provenance=None, attestation=None,
                   expect_ownership_rejection: bool = True) -> dict:
    from dataclasses import replace
    from src.verified_posting_identity import OwnershipEvidenceError
    insert_raw_job(record_key, source="glassdoor", title=P1B_TITLE, company_name=P1B_COMPANY,
                   apply_url=f"https://www.glassdoor.com/job-listing/index.htm?jl={record_key}")
    job = [job for job in selected_jobs() if job["record_key"] == record_key][0]
    fetched, identity, resolution = p1b_found(source=resolution_source, provenance=provenance)
    resolution = replace(resolution, ownership_attestation=attestation)
    raised = None
    try:
        save_enrichment_attempt(job=job, result=fetched, status="enriched", identity_validation=identity,
                                official_resolution=resolution, description_update=fetched)
    except ValueError as error:
        raised = error
    if expect_ownership_rejection:
        # P1c-1: refused specifically because ownership evidence is missing.
        assert isinstance(raised, OwnershipEvidenceError), f"unexpected outcome: {raised!r}"
    else:
        assert raised is None, f"attested save was refused: {raised!r}"
    return p1b_attempt(record_key)


def test_p1b_save_time_rejects_ats_labelled_verification_without_ownership() -> None:
    # Independent of the resolver: a resolution object claiming FOUND_VERIFIED
    # from an ATS-labelled candidate carries no ownership proof.
    def scenario() -> None:
        p1b_assert_no_official_trust(p1b_save_found("p1b-save-ats", "greenhouse"),
                                     "save path accepted ATS-labelled verification")

    with_temp_database(scenario)


def test_p1b_save_time_rejects_inherited_employer_label_without_provenance() -> None:
    def scenario() -> None:
        p1b_assert_no_official_trust(p1b_save_found("p1b-save-label", "employer"),
                                     "save path accepted an 'employer' label with no employer provenance")

    with_temp_database(scenario)


def test_p1c1_save_time_rejects_search_dependent_and_mismatched_tenant_proof() -> None:
    # A proof object alone is not attestation: search-dependent root, or a
    # chain for a different tenant, is still refused for ownership reasons.
    def scenario() -> None:
        search_root = ownership_proof("Acme Analytics", "https://job-boards.greenhouse.io/acmeanalytics", P1B_GH)
        search_root["root_source"] = "search_lead"
        p1b_assert_no_official_trust(p1b_save_found("p1c1-search-root", "employer", provenance=search_root,
                                                    attestation="chain"), "search-dependent root")
        other = ownership_proof("Acme Analytics", "https://job-boards.greenhouse.io/othertenant", P1B_GH)
        p1b_assert_no_official_trust(p1b_save_found("p1c1-other-tenant", "employer", provenance=other,
                                                    attestation="chain"), "chain for a different tenant")

    with_temp_database(scenario)


def test_p1c1_save_time_accepts_independently_attested_ownership() -> None:
    def scenario() -> None:
        proof = ownership_proof("Acme Analytics", "https://job-boards.greenhouse.io/acmeanalytics", P1B_GH)
        admit_chain_to_registry(proof, "Acme Analytics")   # P1c-2 4C: as discovery admits it
        attempt = p1b_save_found("p1c1-attested", "employer", provenance=proof, attestation="chain",
                                 expect_ownership_rejection=False)
        assert attempt["official_url_status"] == OFFICIAL_FOUND_VERIFIED
        assert attempt["official_job_url"] == P1B_GH
        assert (attempt["verified_posting_key"], attempt["verified_posting_key_source"],
                attempt["verified_posting_key_trust"]) == ("greenhouse:101", VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP,
                                                           "trusted")
        assert enrich_jobs.ownership_grade_verified_key(attempt) == "greenhouse:101"

    with_temp_database(scenario)


def p1b_insert_legacy_guessed_record(record_key: str = "p1b-legacy") -> None:
    # Historical row: FOUND_VERIFIED + trusted key from an ATS-labelled candidate.
    insert_raw_job(record_key, source="linkedin", title=P1B_TITLE, company_name=P1B_COMPANY,
                   description=DESCRIPTION, apply_url="https://www.linkedin.com/jobs/view/4400000003/")
    insert_attempt(record_key, source="linkedin", status="enriched", official_status=OFFICIAL_FOUND_VERIFIED,
                   official_url=P1B_GH, verified_posting_key="greenhouse:101", official_resolved_title=P1B_TITLE,
                   official_resolved_company=P1B_COMPANY, official_resolved_location="Remote")


def test_p1b_legacy_guessed_record_cannot_verify_another_alert_through_reuse() -> None:
    from urllib.parse import quote

    def scenario() -> None:
        p1b_insert_legacy_guessed_record()
        embedded = "https://www.glassdoor.com/partner/jobListing.htm?dest=" + quote(P1B_GH, safe="")
        insert_raw_job("p1b-reuse", source="glassdoor", title=P1B_TITLE, company_name=P1B_COMPANY,
                       apply_url=embedded)
        selected_jobs()  # the real queue loader runs authoritative offline reuse first
        assert p1b_attempt("p1b-legacy")["official_url_status"] == OFFICIAL_FOUND_VERIFIED  # history untouched
        p1b_assert_no_official_trust(p1b_attempt("p1b-reuse"), "reuse from a legacy guessed-origin record")

    with_temp_database(scenario)


def test_p1b_known_candidate_source_redirect_is_not_official_verification() -> None:
    from src.enrichment.job_identity import validate_job_identity
    job = {"record_key": "p1b-known", "source": "lensa", "title": P1B_TITLE, "company_name": P1B_COMPANY,
           "location": "Remote", "apply_url": "https://lensa.com/cgw/p1b",
           "known_official_candidate_status": "single_candidate_needs_verification",
           "known_official_candidate_key": "greenhouse:101", "known_official_candidate_record_key": "p1b-legacy",
           "known_official_candidate_source": "linkedin"}
    source_result = JobDescriptionResult(
        requested_url=job["apply_url"], final_url=P1B_GH, status="enriched", http_status=200,
        extraction_method="json_ld", description=DESCRIPTION, word_count=len(DESCRIPTION.split()),
        error_message=None, resolved_title=P1B_TITLE, resolved_company=P1B_COMPANY, resolved_location="Remote")
    identity = validate_job_identity(original_title=P1B_TITLE, original_company=P1B_COMPANY,
                                     resolved_title=P1B_TITLE, resolved_company=P1B_COMPANY)
    verification = enrich_jobs.verify_known_official_candidate(job, source_result, identity)
    official = verification.official_resolution
    assert official is None or official.status != OFFICIAL_FOUND_VERIFIED, (
        f"source redirect to an ATS posting produced {official.status} ({official.official_url_source})")


def test_p1b_source_specific_ats_identity_never_becomes_official_verification() -> None:
    # Direct ATS URL, embedded destination, aggregator redirect and accepted
    # direct candidate: source-specific identity only, never FOUND_VERIFIED.
    from urllib.parse import quote
    # A public Lensa posting path: protected campaign and tracker paths are never retrieved.
    lensa = "https://lensa.com/job-v1/acme/remote/data-engineer/p1b-redirect"
    cases = {
        "p1b-direct": ("greenhouse", P1B_GH, None),
        "p1b-builtin": ("builtin", P1B_GH, None),
        "p1b-embedded": ("linkedin", "https://www.linkedin.com/jobs/view/externalApply/1?url="
                         + quote(P1B_GH, safe=""), None),
        "p1b-redirect": ("lensa", lensa, {lensa: P1B_GH}),
    }
    for record_key, (source, apply_url, redirects) in cases.items():
        def scenario() -> None:
            insert_raw_job(record_key, source=source, title=P1B_TITLE, company_name=P1B_COMPANY,
                           apply_url=apply_url)
            summary = p1b_run_batch([record_key], {P1B_GH: p1b_posting(), apply_url: p1b_posting()}, redirects)
            assert len(p1b_description(record_key).split()) >= 80, record_key
            assert summary.source_outcomes[source]["newly_verified"] == 0, record_key
            p1b_assert_no_official_trust(p1b_attempt(record_key), record_key)

        with_temp_database(scenario)


def test_p1b_source_specific_identity_cannot_verify_another_alert_through_reuse() -> None:
    from urllib.parse import quote

    def scenario() -> None:
        insert_raw_job("p1b-builtin-src", source="builtin", title=P1B_TITLE, company_name=P1B_COMPANY,
                       apply_url=P1B_GH)
        p1b_run_batch(["p1b-builtin-src"], {P1B_GH: p1b_posting()})
        embedded = "https://www.glassdoor.com/partner/jobListing.htm?dest=" + quote(P1B_GH, safe="")
        insert_raw_job("p1b-builtin-reuse", source="glassdoor", title=P1B_TITLE, company_name=P1B_COMPANY,
                       apply_url=embedded)
        try:
            selected_jobs()
        except ValueError:
            pass  # rejecting the reuse at save time is acceptable
        p1b_assert_no_official_trust(p1b_attempt("p1b-builtin-reuse"), "reuse from source-specific identity")

    with_temp_database(scenario)


def test_p1b_batch_preload_does_not_seed_employer_proof_from_guessed_records() -> None:
    # Third remember_verified_careers call site (prepare_verified_candidate_metadata_before_queue).
    def scenario() -> None:
        p1b_insert_legacy_guessed_record()
        employer_careers.CAREERS_CACHE.clear()
        enrich_jobs.prepare_verified_candidate_metadata_before_queue([], 40)
        seeded = {company: proof.get("basis") for company, (_, proof) in employer_careers.CAREERS_CACHE.items()}
        assert "acme analytics" not in seeded, f"guessed-origin record seeded employer proof: {seeded}"

    with_temp_database(scenario)


def main() -> None:
    test_expired_linkedin_redirect_cannot_be_extracted_as_a_job()
    test_expired_linkedin_redirect_rejected_even_if_extractor_reports_enriched()
    test_valid_linkedin_posting_requires_fetched_identity()
    test_unverified_official_search_cannot_claim_source_description_provenance()
    test_targeted_retry_sql_scope_preserves_selected_records_and_status()
    test_previous_failed_lensa_attempt_with_null_official_status_is_selected()
    test_found_verified_is_not_selected_again_for_official_resolution()
    test_official_not_found_recently_is_in_cooldown()
    test_official_not_found_after_cooldown_is_selected()
    test_never_attempted_relevant_job_beats_repeated_failed_job()
    test_default_batch_can_select_more_than_five_jobs()
    test_rank_21_linkedin_job_is_in_default_ui_enrichment_batch()
    test_batch_continues_after_individual_enrichment_failure()
    test_full_description_lensa_without_official_url_is_selected()
    test_direct_greenhouse_full_description_is_not_selected()
    test_enriched_aggregator_page_still_triggers_official_resolution_when_missing()
    test_monzo_historical_lensa_record_resolves_official_url_without_refetching_lensa()
    test_needs_official_resolution_direct_function()
    test_glassdoor_digest_without_description_is_selected_for_resolution()
    test_linkedin_missing_description_is_selected_for_official_resolution()
    test_indeed_incomplete_description_is_selected_for_official_resolution()
    test_unknown_source_missing_description_can_use_official_resolution()
    test_linkedin_incomplete_direct_fetch_uses_official_fallback()
    test_linkedin_unowned_html_retains_existing_description_when_fallback_fails()
    test_linkedin_unowned_html_uses_verified_employer_fallback()
    test_direct_greenhouse_valid_description_skips_official_search()
    test_failed_official_resolution_cooldown_applies_to_linkedin()
    test_same_duplicate_from_multiple_sources_is_selected_once()
    test_glassdoor_full_description_is_saved()
    test_glassdoor_blocked_page_uses_verified_official_description()
    test_glassdoor_blocked_without_official_match_stays_unscored()
    test_glassdoor_failed_resolution_retries_after_cooldown()
    test_glassdoor_wrong_company_description_is_rejected()
    test_fuzzy_historical_duplicate_does_not_reuse_before_verification()
    test_ambiguous_fuzzy_candidates_do_not_reuse_description()
    test_authoritative_official_url_reuses_description_offline()
    test_historical_candidate_page_alone_does_not_verify_source()
    test_source_redirect_to_same_key_verifies_known_candidate()
    test_source_redirect_to_different_key_overrides_fuzzy_candidate()
    test_authoritative_key_requires_verified_official_status()
    test_trusted_stored_key_is_authoritative()
    test_legacy_stored_key_without_evidence_is_not_authoritative()
    test_legacy_stored_key_can_be_reestablished_from_official_evidence()
    test_conflicting_legacy_key_is_not_authoritative()
    test_authoritative_key_requires_accepted_resolved_candidate()
    test_direct_ats_source_apply_url_is_authoritative()
    test_legacy_untrusted_key_does_not_seed_offline_reuse()
    test_p1b_guessed_tenant_saves_matched_description_without_official_trust()
    test_p1b_vatica_vida_mismatch_keeps_existing_description_and_saves_nothing_trusted()
    test_p1b_save_time_rejects_ats_labelled_verification_without_ownership()
    test_p1b_save_time_rejects_inherited_employer_label_without_provenance()
    test_p1b_legacy_guessed_record_cannot_verify_another_alert_through_reuse()
    test_p1b_known_candidate_source_redirect_is_not_official_verification()
    test_p1b_source_specific_ats_identity_never_becomes_official_verification()
    test_p1b_source_specific_identity_cannot_verify_another_alert_through_reuse()
    test_p1b_batch_preload_does_not_seed_employer_proof_from_guessed_records()
    test_p1c1_save_time_rejects_search_dependent_and_mismatched_tenant_proof()
    test_p1c1_save_time_accepts_independently_attested_ownership()
    print("Official enrichment retry tests passed.")


if __name__ == "__main__":
    main()
