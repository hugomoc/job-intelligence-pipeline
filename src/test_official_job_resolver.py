from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import quote

import httpx

from src import database
from src.enrich_jobs import (
    initialize_enrichment_tables,
    save_enrichment_attempt,
)
from src.enrichment import official_job_resolver as official_resolver
from src.enrichment.job_description import JobDescriptionResult
from src.enrichment.official_job_resolver import (
    OFFICIAL_AMBIGUOUS,
    OFFICIAL_BLOCKED,
    OFFICIAL_FOUND_VERIFIED,
    OFFICIAL_MATCHED_UNVERIFIED,
    OFFICIAL_NOT_FOUND,
    OfficialJobResolutionResult,
    resolve_official_job,
    should_attempt_official_resolution,
)
from src.enrichment.job_identity import JobIdentityValidation
from src.ui.job_links import select_job_open_target


DESCRIPTION = " ".join(
    [
        "Responsibilities include building analytics models, SQL pipelines,"
        "dbt transformations, and stakeholder-ready data products."
    ]
    * 12
)


def job_posting_html(
    title: str,
    company: str,
    location: str = "Remote",
    description: str = DESCRIPTION,
) -> str:
    payload = {
        "@context": "https://schema.org",
        "@type": "JobPosting",
        "title": title,
        "hiringOrganization": {
            "@type": "Organization",
            "name": company,
        },
        "jobLocation": {
            "@type": "Place",
            "address": {
                "addressLocality": location,
                "addressCountry": "US",
            },
        },
        "description": description,
    }

    return (
        "<html><head>"
        "<script type='application/ld+json'>"
        f"{json.dumps(payload)}"
        "</script></head><body></body></html>"
    )


def search_html(*urls: str) -> str:
    anchors = []

    for url in urls:
        anchors.append(
            "<a class='result__a' "
            f"href='/l/?uddg={quote(url, safe='')}'>"
            "Senior Analytics Engineer - Seismic Careers"
            "</a>"
        )

    return "<html><body>" + "\n".join(anchors) + "</body></html>"


def mock_client(routes: dict[str, httpx.Response]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        key = str(request.url)

        if "duckduckgo.com/html" in key:
            key = "search"

        response = routes.get(key)

        if response is None:
            return httpx.Response(404, request=request)

        response.request = request
        return response

    return httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )


def lensa_job() -> dict:
    return {
        "record_key": "lensa-seismic",
        "source": "lensa",
        "title": "Senior Analytics Engineer",
        "company_name": "Seismic",
        "location": "Remote",
        "apply_url": "https://lensa.com/generic-alert",
        "current_word_count": 0,
        "attempt_count": 0,
    }


def generic_lensa_result() -> JobDescriptionResult:
    return JobDescriptionResult(
        requested_url="https://lensa.com/generic-alert",
        final_url="https://lensa.com/search?q=data",
        status="no_description",
        http_status=200,
        extraction_method=None,
        description="",
        word_count=0,
        error_message="No sufficiently complete job description was found.",
    )


def accepted_validation() -> JobIdentityValidation:
    return JobIdentityValidation(
        accepted=True,
        confidence=1.0,
        title_similarity=1.0,
        company_similarity=1.0,
        occupation_match=True,
        reason="identity accepted",
    )


def test_lensa_generic_page_falls_back_to_official_job() -> None:
    official_url = "https://boards.greenhouse.io/seismic/jobs/123"

    with mock_client(
        {
            "search": httpx.Response(200, text=search_html(official_url)),
            official_url: httpx.Response(
                200,
                text=job_posting_html(
                    "Senior Analytics Engineer",
                    "Seismic",
                ),
                headers={"content-type": "text/html"},
            ),
        }
    ) as client:
        resolution = resolve_official_job(lensa_job(), client)

    # P1c-1: a search-found Greenhouse posting matches the alert (exact
    # ATS-reported company) but its tenant ownership is not attested: the
    # description is retained as a matched posting, never an official URL.
    assert resolution.status == OFFICIAL_MATCHED_UNVERIFIED
    assert resolution.official_job_url is None
    assert resolution.description_result is not None
    assert resolution.description_result.final_url == official_url
    assert resolution.description_result.word_count >= 80


# Independently attested ownership (P1c-1): a generated corporate root with
# matching structured organization data publishes a link to this exact tenant.
SEISMIC_OWNERSHIP_PROOF = {
    "company": "seismic", "basis": "fetched_corporate_brand_and_published_careers_link",
    "root_source": "generated", "corporate_root": "https://seismic.com/",
    "corporate_url": "https://seismic.com/", "careers_url": "https://boards.greenhouse.io/seismic",
    "inventory_url": "https://boards.greenhouse.io/seismic",
    "posting_url": "https://boards.greenhouse.io/seismic/jobs/123",
}


def test_source_apply_url_is_preserved_when_official_url_is_stored() -> None:
    old_data_dir = database.DATA_DIR
    old_database_path = database.DATABASE_PATH

    with TemporaryDirectory() as temp_dir:
        database.DATA_DIR = Path(temp_dir)
        database.DATABASE_PATH = Path(temp_dir) / "jobs.duckdb"

        try:
            initialize_enrichment_tables()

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
                        apply_url
                    )
                    VALUES (
                        'lensa-seismic',
                        'lensa-seismic',
                        'lensa',
                        'Senior Analytics Engineer',
                        'Seismic',
                        'Remote',
                        'https://lensa.com/generic-alert'
                    )
                    """
                )

            result = JobDescriptionResult(
                requested_url="https://boards.greenhouse.io/seismic/jobs/123",
                final_url="https://boards.greenhouse.io/seismic/jobs/123",
                status="enriched",
                http_status=200,
                extraction_method="json_ld",
                description=DESCRIPTION,
                word_count=len(DESCRIPTION.split()),
                error_message=None,
                resolved_title="Senior Analytics Engineer",
                resolved_company="Seismic",
                resolved_location="Remote",
            )
            official = OfficialJobResolutionResult(
                status=OFFICIAL_FOUND_VERIFIED,
                official_job_url="https://boards.greenhouse.io/seismic/jobs/123",
                official_url_source="employer",
                official_url_resolved_at=datetime.now(timezone.utc),
                official_url_confidence=1.0,
                official_url_validation_reason="identity accepted",
                resolved_title="Senior Analytics Engineer",
                resolved_company="Seismic",
                resolved_location="Remote",
                description_result=result,
                identity_validation=accepted_validation(),
                employer_provenance=SEISMIC_OWNERSHIP_PROOF,
                ownership_attestation="chain",
            )

            from src.test_enrich_jobs_official_retry import admit_chain_to_registry
            admit_chain_to_registry(SEISMIC_OWNERSHIP_PROOF, "Seismic")   # P1c-2 4C
            save_enrichment_attempt(
                job=lensa_job(),
                result=result,
                status="enriched",
                identity_validation=accepted_validation(),
                official_resolution=official,
            )

            with database.get_connection() as connection:
                apply_url, official_url = connection.execute(
                    """
                    SELECT raw_jobs.apply_url, attempts.official_job_url
                    FROM raw_jobs
                    INNER JOIN job_enrichment_attempts AS attempts
                        ON raw_jobs.record_key = attempts.record_key
                    WHERE raw_jobs.record_key = 'lensa-seismic'
                    """
                ).fetchone()

            assert apply_url == "https://lensa.com/generic-alert"
            assert official_url == "https://boards.greenhouse.io/seismic/jobs/123"

        finally:
            database.DATA_DIR = old_data_dir
            database.DATABASE_PATH = old_database_path


def test_good_direct_url_does_not_trigger_official_discovery() -> None:
    validation = accepted_validation()
    direct_result = JobDescriptionResult(
        requested_url="https://boards.greenhouse.io/seismic/jobs/123",
        final_url="https://boards.greenhouse.io/seismic/jobs/123",
        status="enriched",
        http_status=200,
        extraction_method="json_ld",
        description=DESCRIPTION,
        word_count=len(DESCRIPTION.split()),
        error_message=None,
        resolved_title="Senior Analytics Engineer",
        resolved_company="Seismic",
        resolved_location="Remote",
    )

    assert not should_attempt_official_resolution(
        job={"source": "greenhouse", "apply_url": direct_result.final_url},
        enrichment_result=direct_result,
        identity_validation=validation,
    )


def test_valid_aggregator_job_still_triggers_until_official_url_verified() -> None:
    validation = accepted_validation()
    lensa_result = JobDescriptionResult(
        requested_url="https://lensa.com/job/123",
        final_url="https://lensa.com/job/123",
        status="enriched",
        http_status=200,
        extraction_method="json_ld",
        description=DESCRIPTION,
        word_count=len(DESCRIPTION.split()),
        error_message=None,
        resolved_title="Senior Analytics Engineer",
        resolved_company="Seismic",
        resolved_location="Remote",
    )

    assert should_attempt_official_resolution(
        job={
            **lensa_job(),
            "official_url_status": None,
        },
        enrichment_result=lensa_result,
        identity_validation=validation,
    )
    assert not should_attempt_official_resolution(
        job={
            **lensa_job(),
            "official_url_status": OFFICIAL_FOUND_VERIFIED,
        },
        enrichment_result=lensa_result,
        identity_validation=validation,
    )


def test_ambiguous_official_matches_are_not_guessed() -> None:
    first_url = "https://boards.greenhouse.io/seismic/jobs/123"
    second_url = "https://jobs.lever.co/seismic/456"

    with mock_client(
        {
            "search": httpx.Response(200, text=search_html(first_url, second_url)),
            first_url: httpx.Response(
                200,
                text=job_posting_html("Senior Analytics Engineer", "Seismic"),
                headers={"content-type": "text/html"},
            ),
            second_url: httpx.Response(
                200,
                text=job_posting_html("Senior Analytics Engineer", "Seismic"),
                headers={"content-type": "text/html"},
            ),
        }
    ) as client:
        resolution = resolve_official_job(lensa_job(), client)

    assert resolution.status == OFFICIAL_AMBIGUOUS
    assert resolution.official_job_url is None


def test_no_official_match_marks_not_found() -> None:
    with mock_client({"search": httpx.Response(200, text="<html></html>")}) as client:
        resolution = resolve_official_job(lensa_job(), client)

    assert resolution.status == OFFICIAL_NOT_FOUND
    assert resolution.official_job_url is None


def test_blocked_employer_site_marks_blocked() -> None:
    official_url = "https://boards.greenhouse.io/seismic/jobs/123"

    with mock_client(
        {
            "search": httpx.Response(200, text=search_html(official_url)),
            official_url: httpx.Response(403, text="blocked"),
        }
    ) as client:
        resolution = resolve_official_job(lensa_job(), client)

    assert resolution.status == OFFICIAL_BLOCKED
    assert resolution.official_job_url is None


def test_blocked_same_host_is_fetched_once_per_job() -> None:
    """BairesDev-style applicant links: avoid retrying a host after 403."""
    urls = [
        "https://applicants.seismic.com/job/339/243255/apply",
        "https://applicants.seismic.com/job/960/282675/apply",
        "https://applicants.seismic.com/job/339/162086/apply",
    ]
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.extensions["timeout"]["read"] == 8.0
        return httpx.Response(403, text="blocked")

    job = lensa_job()
    candidates = [
        official_resolver.OfficialJobCandidate(url=url, label="", source="search")
        for url in urls
    ]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        outcome = official_resolver.resolve_from_candidates(
            job, client, candidates, source="search"
        )

    assert outcome.status == OFFICIAL_BLOCKED
    assert outcome.official_job_url is None
    assert len(requests) == 1
    assert len(job["candidate_validation_trace"]) == 3
    assert sum(trace["fetch_status"] == "skipped_blocked_host"
               for trace in job["candidate_validation_trace"]) == 2
    assert job["enrichment_timing"]["blocked_host_skips"] == 2
    assert job["enrichment_timing"]["candidate_fetches"] == 1


def test_blocked_host_skip_cannot_create_false_verified_match() -> None:
    blocked_urls = [
        "https://applicants.seismic.com/job/1/apply",
        "https://applicants.seismic.com/job/2/apply",
    ]
    verified_url = "https://boards.greenhouse.io/seismic/jobs/123"
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        if request.url.host == "applicants.seismic.com":
            return httpx.Response(403, text="blocked")
        return httpx.Response(
            200, text=job_posting_html("Senior Analytics Engineer", "Seismic"),
            headers={"content-type": "text/html"},
        )

    job = lensa_job()
    candidates = [
        official_resolver.OfficialJobCandidate(url=url, label="", source="search")
        for url in [*blocked_urls, verified_url]
    ]
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        outcome = official_resolver.resolve_from_candidates(
            job, client, candidates, source="search"
        )

    assert outcome.status == official_resolver.OFFICIAL_SEARCH_DEFERRED
    assert outcome.official_job_url is None
    assert len(requests) == 2


def test_budget_expiry_does_not_promote_partial_verified_candidates() -> None:
    """Never resolve to FOUND when a competing candidate was not inspected."""
    urls = [
        "https://boards.greenhouse.io/seismic/jobs/123",
        "https://boards.greenhouse.io/seismic/jobs/456",
    ]
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(
            200,
            text=job_posting_html("Senior Analytics Engineer", "Seismic"),
            headers={"content-type": "text/html"},
        )

    job = lensa_job()
    candidates = [
        official_resolver.OfficialJobCandidate(
            url=url, label="", source="search"
        ) for url in urls
    ]
    # Simulate time expiring immediately after evaluating the first candidate.
    moments = iter((10.0, 10.0, 10.2, 16.0))
    with patch.object(
        official_resolver, "time",
        SimpleNamespace(monotonic=lambda: next(moments))
    ):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            outcome = official_resolver.resolve_from_candidates(
                job, client, candidates, source="search", deadline=15.0
            )

    assert outcome.status == official_resolver.OFFICIAL_SEARCH_DEFERRED
    assert outcome.official_job_url is None
    assert len(requests) == 1


def test_identity_mismatch_rejects_official_candidate() -> None:
    official_url = "https://boards.greenhouse.io/other/jobs/123"

    with mock_client(
        {
            "search": httpx.Response(200, text=search_html(official_url)),
            official_url: httpx.Response(
                200,
                text=job_posting_html("Software Engineer", "Other Company"),
                headers={"content-type": "text/html"},
            ),
        }
    ) as client:
        resolution = resolve_official_job(lensa_job(), client)

    assert resolution.status == OFFICIAL_NOT_FOUND
    assert resolution.official_job_url is None
    assert "company mismatch" in (resolution.official_url_validation_reason or "")


def test_dynamic_candidate_fetch_can_verify_official_job() -> None:
    official_url = "https://boards.greenhouse.io/seismic/jobs/123"
    original_dynamic_fetch = official_resolver.fetch_dynamic_job_description

    def fake_dynamic_fetch(url: str) -> JobDescriptionResult | None:
        assert url == official_url

        return JobDescriptionResult(
            requested_url=url,
            final_url=url,
            status="enriched",
            http_status=200,
            extraction_method="playwright_json_ld",
            description=DESCRIPTION,
            word_count=len(DESCRIPTION.split()),
            error_message=None,
            resolved_title="Senior Analytics Engineer",
            resolved_company="Seismic",
            # As the production browser extraction reports for JobPosting JSON-LD.
            resolved_company_source="jobposting_json_ld",
            # A board found by search follows the guessed-board rules: a confirmed location.
            resolved_location="Remote, US",
            resolved_location_source="jobposting_json_ld",
        )

    official_resolver.fetch_dynamic_job_description = fake_dynamic_fetch

    try:
        with mock_client(
            {
                "search": httpx.Response(200, text=search_html(official_url)),
                official_url: httpx.Response(
                    200,
                    text=job_posting_html(
                        "Senior Analytics Engineer",
                        "Seismic",
                        description="short",
                    ),
                    headers={"content-type": "text/html"},
                ),
            }
        ) as client:
            resolution = resolve_official_job(lensa_job(), client)
    finally:
        official_resolver.fetch_dynamic_job_description = original_dynamic_fetch

    # P1c-1: the browser fetch still recovers the description; the search-found
    # tenant is ownership-unverified, so the result is matched, not verified.
    assert resolution.status == OFFICIAL_MATCHED_UNVERIFIED
    assert resolution.description_result is not None
    assert resolution.description_result.extraction_method == "playwright_json_ld"


def test_ui_open_link_prefers_verified_official_url() -> None:
    target = select_job_open_target(
        {
            "apply_url": "https://lensa.com/generic-alert",
            "official_url_status": OFFICIAL_FOUND_VERIFIED,
            "official_job_url": "https://boards.greenhouse.io/seismic/jobs/123",
        }
    )

    assert target.label == "Open official job"
    assert target.url == "https://boards.greenhouse.io/seismic/jobs/123"


def test_ui_open_link_labels_unverified_aggregator_source_page() -> None:
    target = select_job_open_target(
        {
            "apply_url": "https://lensa.com/generic-alert",
            "official_url_status": OFFICIAL_NOT_FOUND,
        }
    )

    # The source listing stays reachable, but is never presented as official.
    assert target.label == "Open original source listing — unverified"
    assert target.url == "https://lensa.com/generic-alert"
    assert "not verified" in target.note
    unsafe = select_job_open_target({"apply_url": "https://user:pw@lensa.com/x",
                                     "official_url_status": OFFICIAL_NOT_FOUND})
    assert unsafe.url is None


# S2 R1 correction: a search copy of a posting is replaced only by the same
# exact URL after the employer chain independently proves it. Mocked HTTP only.
BASK_APEX = "https://bask.health/"
BASK_CAREERS = "https://jobs.bask.health/careers"
BASK_POST = "https://jobs.bask.health/careers/905C5C2826"
BASK_OTHER = "https://jobs.bask.health/careers/77AA11BB22"


def bask_posting(company="Bask Health", title="Data Engineer", canonical=BASK_POST,
                 identifier="905C5C2826") -> str:
    node = {"@type": "JobPosting", "title": title, "hiringOrganization": {"name": company},
            "identifier": {"value": identifier}, "jobLocation": {"name": "Remote"},
            "description": DESCRIPTION * 3}
    return (f"<title>{title}</title><link rel='canonical' href='{canonical}'>"
            f"<script type='application/ld+json'>{json.dumps(node)}</script>")


def bask_site(*, org_name="Bask Health", org_url=BASK_APEX, inventory=(BASK_POST,),
              posting=None) -> dict[str, str]:
    org = {"@type": "Organization", "name": org_name, "url": org_url}
    anchors = "".join(f"<a href='{url}'>Data Engineer</a>" for url in inventory)
    return {
        BASK_APEX: f"<script type='application/ld+json'>{json.dumps(org)}</script>"
                   f"<a href='{BASK_CAREERS}'>Careers</a>",
        BASK_CAREERS: f"<title>Bask Health Careers</title><a href='{BASK_APEX}'>Home</a>{anchors}",
        BASK_POST: posting or bask_posting(),
    }


def resolve_bask(pages: dict[str, str], search_urls: list[str], **job_fields):
    from src.enrichment import employer_careers
    from src.enrichment.ats import ATS_DISCOVERY_CACHE
    from src.enrichment.ats.base import OfficialJobCandidate
    employer_careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        body = pages.get(str(request.url))
        return httpx.Response(200 if body is not None else 404, text=body or "",
                              headers={"content-type": "text/html"})

    job = {"title": "Data Engineer", "company_name": "Bask Health", "location": "Remote",
           "source": "builtin", "record_key": "s2-bask", **job_fields}

    def fake_search(searched_job, _client, provider=None):
        searched_job["public_search_trace"] = {"organic_results": [{"url": BASK_CAREERS}]}
        return [OfficialJobCandidate(url, "Data Engineer", "search") for url in search_urls]

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client, \
         patch.object(official_resolver, "discover_ats_candidates", return_value=[]), \
         patch.object(official_resolver, "search_candidates", side_effect=fake_search), \
         patch.object(official_resolver, "fetch_dynamic_job_description", return_value=None):
        result = resolve_official_job(job, client)
    return result, job, requests


def test_s2_bask_employer_proof_replaces_search_copy_of_same_posting() -> None:
    result, job, requests = resolve_bask(bask_site(), [BASK_POST])

    assert result.status == OFFICIAL_FOUND_VERIFIED, result.official_url_validation_reason
    assert result.official_url_source == "employer"
    assert result.official_job_url == BASK_POST
    # The chain's own evidence, unchanged: fetched brand, careers link, inventory.
    assert result.employer_provenance == {
        "company": "bask health", "corporate_root": BASK_APEX, "corporate_url": BASK_APEX,
        "root_source": "search_parent", "careers_url": BASK_CAREERS,
        "basis": "fetched_corporate_brand_and_published_careers_link",
        "platforms": [], "inventory_url": BASK_CAREERS, "posting_url": BASK_POST}
    # One effective candidate: fetched once, no artificial ambiguity.
    assert requests.count(BASK_POST) == 1
    traces = [t for t in job["candidate_validation_trace"] if t["url"] == BASK_POST]
    assert [(t["official_url_source"], t["accepted"]) for t in traces] == [("employer", True)]


def test_s2_bask_corporate_brand_failure_keeps_search_copy_untrusted() -> None:
    for org in ({"org_name": "Bask Health Partners"}, {"org_url": "https://elsewhere.com/"}):
        result, job, _ = resolve_bask(bask_site(**org), [BASK_POST])
        assert result.status != OFFICIAL_FOUND_VERIFIED
        assert result.official_job_url is None
        assert result.employer_provenance is None
        traces = [t for t in job["candidate_validation_trace"] if t["url"] == BASK_POST]
        assert [(t["official_url_source"], t["accepted"]) for t in traces] == [("search", False)]
        assert traces[0]["reason"] == "fetched URL lacks supported specific posting identity/provenance"
    pages = bask_site()
    pages[BASK_APEX] = f"<title>Bask Health</title><a href='{BASK_CAREERS}'>Careers</a>"
    result, _, _ = resolve_bask(pages, [BASK_POST])
    assert result.status != OFFICIAL_FOUND_VERIFIED and result.employer_provenance is None


def test_s2_unauthorized_external_posting_never_gains_employer_provenance() -> None:
    external = "https://unrelated-careers.com/jobs/data-engineer/905C5C2826"
    pages = bask_site(inventory=(external,))
    pages[external] = bask_posting(canonical=external)
    result, job, _ = resolve_bask(pages, [external])
    assert result.status != OFFICIAL_FOUND_VERIFIED
    assert result.employer_provenance is None
    assert all(t["official_url_source"] != "employer" for t in job["candidate_validation_trace"])


def test_s2_search_only_posting_stays_untrusted_when_chain_never_reaches_it() -> None:
    # Brand and careers link verify, but the inventory lists a different posting.
    result, job, _ = resolve_bask(bask_site(inventory=(BASK_OTHER,)), [BASK_POST])
    assert result.status != OFFICIAL_FOUND_VERIFIED
    assert result.official_job_url is None and result.employer_provenance is None
    traces = [t for t in job["candidate_validation_trace"] if t["url"] == BASK_POST]
    assert [(t["official_url_source"], t["accepted"]) for t in traces] == [("search", False)]


def test_s2_employer_proven_posting_still_fails_conflicting_identity() -> None:
    cases = {
        "company": ({"posting": bask_posting(company="Other Company")}, {}),
        "title": ({"posting": bask_posting(title="Registered Nurse")}, {}),
        "canonical": ({"posting": bask_posting(canonical=BASK_OTHER)}, {}),
        "requisition": ({}, {"original_requisition_id": "REQ-OTHER-1"}),
    }
    for name, (site, fields) in cases.items():
        result, job, _ = resolve_bask(bask_site(**site), [BASK_POST], **fields)
        assert result.status != OFFICIAL_FOUND_VERIFIED, name
        assert result.official_job_url is None, name
        traces = [t for t in job["candidate_validation_trace"] if t["url"] == BASK_POST]
        # The proven candidate was the one checked, and it was still rejected.
        assert [(t["official_url_source"], t["accepted"]) for t in traces] == [("employer", False)], name


def test_s2_duplicate_discovery_yields_one_candidate_and_keeps_unrelated_distinct() -> None:
    unrelated = "https://jobs.bask.health/careers/31CC44DD55"
    pages = bask_site()
    pages[unrelated] = bask_posting(title="Registered Nurse", canonical=unrelated, identifier="31CC44DD55")
    result, job, requests = resolve_bask(pages, [BASK_POST, unrelated])
    assert result.status == OFFICIAL_FOUND_VERIFIED
    assert result.official_url_source == "employer"
    assert requests.count(BASK_POST) == 1 and requests.count(unrelated) == 1
    sources = {t["url"]: t["official_url_source"] for t in job["candidate_validation_trace"]}
    assert sources == {BASK_POST: "employer", unrelated: "search"}


def test_s2_bask_verifies_via_employer_chain_when_search_returns_nothing() -> None:
    result, _, requests = resolve_bask(bask_site(), [])
    assert result.status == OFFICIAL_FOUND_VERIFIED
    assert result.official_url_source == "employer"
    assert requests.count(BASK_POST) == 1


# P1b (approved P1a contract): employer ownership and posting identity are
# separate decisions. These run the real resolver, ATS adapters, fetch and
# identity code over mocked HTTP; only live search and browser fetches are
# replaced. "Matched" postings may pass identity, but without independent
# ownership proof they must not become FOUND_VERIFIED official postings.
P1B_COMPANY = "Acme Analytics"
P1B_TITLE = "Senior Data Engineer"
P1B_SLUG = "acmeanalytics"  # first company_slug_candidates() guess for the company
P1B_ROOT = "https://acmeanalytics.com/"  # generated corporate root for the company
P1B_GH_BOARD = f"https://job-boards.greenhouse.io/{P1B_SLUG}"
P1B_GH_API = f"https://boards-api.greenhouse.io/v1/boards/{P1B_SLUG}/jobs?content=true"
P1B_GH_POST = f"{P1B_GH_BOARD}/jobs/101"
P1B_LEVER_POST = f"https://jobs.lever.co/{P1B_SLUG}/aaaaaaaa-0000-4000-8000-000000000001"
P1B_ASHBY_POST = f"https://jobs.ashbyhq.com/{P1B_SLUG}/bbbbbbbb-0000-4000-8000-000000000002"
P1B_SR_POST = f"https://jobs.smartrecruiters.com/{P1B_SLUG}/744000012345678"
P1B_WORKDAY_POST = ("https://acme.wd5.myworkdayjobs.com/en-US/External/job/Remote-USA/"
                    "Senior-Data-Engineer_R12345")


def p1b_posting_html(title: str = P1B_TITLE, company: str | None = P1B_COMPANY) -> str:
    """ATS-hosted posting whose structured data is the ATS-reported company."""
    node = {"@context": "https://schema.org", "@type": "JobPosting", "title": title,
            "jobLocation": {"@type": "Place", "address": {"addressLocality": "Remote", "addressCountry": "US"}},
            "description": DESCRIPTION * 2}
    if company is not None:
        node["hiringOrganization"] = {"@type": "Organization", "name": company}
    return f"<html><head><script type='application/ld+json'>{json.dumps(node)}</script></head></html>"


def p1b_guessed_tenant_routes(provider: str, post_html: str | None = None) -> dict:
    """Public list API for the slug the adapter guesses, plus the posting page."""
    post_html = post_html or p1b_posting_html()
    apis = {
        "greenhouse": (P1B_GH_API, {"jobs": [{"id": 101, "title": P1B_TITLE, "absolute_url": P1B_GH_POST,
                                              "location": {"name": "Remote"}}]}, P1B_GH_POST),
        "lever": (f"https://api.lever.co/v0/postings/{P1B_SLUG}?mode=json",
                  [{"id": P1B_LEVER_POST.rsplit("/", 1)[1], "text": P1B_TITLE, "hostedUrl": P1B_LEVER_POST,
                    "categories": {"location": "Remote"}}], P1B_LEVER_POST),
        "ashby": (f"https://api.ashbyhq.com/posting-api/job-board/{P1B_SLUG}",
                  {"jobs": [{"id": P1B_ASHBY_POST.rsplit("/", 1)[1], "title": P1B_TITLE, "jobUrl": P1B_ASHBY_POST,
                             "location": "Remote"}]}, P1B_ASHBY_POST),
        "smartrecruiters": (f"https://api.smartrecruiters.com/v1/companies/{P1B_SLUG}/postings",
                            {"content": [{"id": "744000012345678", "name": P1B_TITLE,
                                          "location": {"city": "Remote"}}]}, P1B_SR_POST),
    }
    api, payload, post = apis[provider]
    return {api: payload, post: post_html}


def p1b_job(**fields) -> dict:
    # "Remote, US": a guessed board needs a confirmed location (December 23, 2026).
    return {"record_key": "p1b", "source": "linkedin", "title": P1B_TITLE, "company_name": P1B_COMPANY,
            "location": "Remote, US", "apply_url": "https://www.linkedin.com/jobs/view/4400000001/", **fields}


def p1b_resolve(routes: dict, *, search_urls=(), **job_fields) -> tuple[OfficialJobResolutionResult, dict, list]:
    from src.enrichment import employer_careers
    from src.enrichment.ats import ATS_DISCOVERY_CACHE
    from src.enrichment.ats.base import OfficialJobCandidate
    employer_careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        body = routes.get(str(request.url))
        if body is None:
            return httpx.Response(404, request=request)
        if isinstance(body, str):
            return httpx.Response(200, text=body, headers={"content-type": "text/html"}, request=request)
        return httpx.Response(200, json=body, request=request)

    def fake_search(searched_job, _client, provider=None):
        # Same labelling as the real search path: ATS hosts carry the provider name.
        return [OfficialJobCandidate(url, P1B_TITLE, official_resolver.ats_type_for_url(url) or "search")
                for url in search_urls]

    job = p1b_job(**job_fields)
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client, \
            patch.object(official_resolver, "search_candidates", side_effect=fake_search), \
            patch.object(official_resolver, "fetch_dynamic_job_description", return_value=None):
        result = resolve_official_job(job, client)
    return result, job, requests


def p1b_assert_not_verified_official(result: OfficialJobResolutionResult, label: str) -> None:
    assert result.status != OFFICIAL_FOUND_VERIFIED, (
        f"{label}: ownership-unverified ATS posting became FOUND_VERIFIED "
        f"(source={result.official_url_source}, url={result.official_job_url})")


def p1b_assert_matched_description(result: OfficialJobResolutionResult, url: str, label: str) -> None:
    """P1c-1 positive: a usable description retained as a matched posting.

    Company evidence here is the ATS-hosted JobPosting.hiringOrganization, which
    the existing extraction already reports for these providers (observed on
    retained verified rows: Greenhouse, Lever, Ashby, SmartRecruiters, Workday,
    iCIMS). No provider response field is invented.
    """
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED, f"{label}: {result.status}"
    assert result.official_job_url is None, label
    assert result.description_result is not None and result.description_result.final_url == url, label
    assert result.description_result.word_count >= 80, label
    assert result.description_result.resolved_company_source == "jobposting_json_ld", label


def test_p1b_guessed_greenhouse_tenant_is_not_verified_official() -> None:
    result, _, requests = p1b_resolve(p1b_guessed_tenant_routes("greenhouse"))
    assert P1B_GH_API in requests  # the adapter guessed the tenant from the company name
    p1b_assert_not_verified_official(result, "guessed Greenhouse tenant")
    p1b_assert_matched_description(result, P1B_GH_POST, "guessed Greenhouse tenant")


def test_p1b_guessed_lever_tenant_is_not_verified_official() -> None:
    result, _, _ = p1b_resolve(p1b_guessed_tenant_routes("lever"))
    p1b_assert_not_verified_official(result, "guessed Lever tenant")
    p1b_assert_matched_description(result, P1B_LEVER_POST, "guessed Lever tenant")


def test_p1b_guessed_ashby_tenant_is_not_verified_official() -> None:
    result, _, _ = p1b_resolve(p1b_guessed_tenant_routes("ashby"))
    p1b_assert_not_verified_official(result, "guessed Ashby tenant")
    p1b_assert_matched_description(result, P1B_ASHBY_POST, "guessed Ashby tenant")


def test_p1b_guessed_smartrecruiters_tenant_is_not_verified_official() -> None:
    result, _, _ = p1b_resolve(p1b_guessed_tenant_routes("smartrecruiters"))
    p1b_assert_not_verified_official(result, "guessed SmartRecruiters tenant")
    p1b_assert_matched_description(result, P1B_SR_POST, "guessed SmartRecruiters tenant")


def test_p1b_search_discovered_ats_tenant_is_not_verified_official() -> None:
    other = "https://job-boards.greenhouse.io/unrelatedtenant/jobs/555"
    result, job, _ = p1b_resolve({other: p1b_posting_html()}, search_urls=[other])
    traces = [t for t in job["candidate_validation_trace"] if t["url"] == other]
    assert traces and traces[0]["official_url_source"] == "greenhouse"  # search hit labelled by provider
    p1b_assert_not_verified_official(result, "search-discovered Greenhouse tenant")
    p1b_assert_matched_description(result, other, "search-discovered Greenhouse tenant")


def test_p1b_search_discovered_workday_tenant_is_not_verified_official() -> None:
    result, _, _ = p1b_resolve({P1B_WORKDAY_POST: p1b_posting_html()}, search_urls=[P1B_WORKDAY_POST])
    p1b_assert_not_verified_official(result, "search-discovered Workday tenant")
    p1b_assert_matched_description(result, P1B_WORKDAY_POST, "search-discovered Workday tenant")


def p1b_corporate_root(careers_link: str, *, org_name: str = P1B_COMPANY) -> str:
    org = {"@type": "Organization", "name": org_name, "url": P1B_ROOT}
    return (f"<script type='application/ld+json'>{json.dumps(org)}</script>"
            f"<a href='{careers_link}'>Careers</a>")


def test_p1b_confirmed_root_linked_to_exact_tenant_verifies_with_employer_provenance() -> None:
    # A (structured organization on the generated root) + B (published link to the exact tenant).
    routes = {P1B_ROOT: p1b_corporate_root(P1B_GH_BOARD), P1B_GH_BOARD: "<title>Jobs</title>",
              **p1b_guessed_tenant_routes("greenhouse")}
    result, _, _ = p1b_resolve(routes)
    assert result.status == OFFICIAL_FOUND_VERIFIED, result.official_url_validation_reason
    assert result.official_job_url == P1B_GH_POST
    assert result.official_url_source == "employer"
    assert result.employer_provenance["basis"] == "fetched_corporate_brand_and_published_careers_link"
    assert result.employer_provenance["careers_url"] == P1B_GH_BOARD


def test_p1b_confirmed_root_linked_to_different_tenant_does_not_verify_other_tenant() -> None:
    linked = "https://job-boards.greenhouse.io/acmecareers"
    routes = {P1B_ROOT: p1b_corporate_root(linked), linked: "<title>Jobs</title>",
              "https://boards-api.greenhouse.io/v1/boards/acmecareers/jobs?content=true": {"jobs": []},
              P1B_GH_POST: p1b_posting_html()}
    result, _, _ = p1b_resolve(routes, search_urls=[P1B_GH_POST])
    p1b_assert_not_verified_official(result, "posting on a tenant other than the published one")


def test_p1b_owned_tenant_with_incorrect_posting_identity_is_rejected() -> None:
    routes = {P1B_ROOT: p1b_corporate_root(P1B_GH_BOARD), P1B_GH_BOARD: "<title>Jobs</title>",
              **p1b_guessed_tenant_routes("greenhouse", p1b_posting_html(title="Registered Nurse"))}
    result, _, _ = p1b_resolve(routes)
    assert result.status != OFFICIAL_FOUND_VERIFIED
    assert result.official_job_url is None


# P1b section 2: an ownership-unverified ATS tenant needs EXACT normalized
# agreement between the alert company and the ATS-reported company. A company
# copied from the alert onto the adapter candidate is never evidence.
def p1b_validate(alert_company: str, ats_company: str | None, *, candidate_company: str | None = None):
    from src.enrichment.ats.base import OfficialJobCandidate
    from src.enrichment.job_description import extract_job_description_from_html
    fetched = extract_job_description_from_html(P1B_GH_POST, P1B_GH_POST, 200,
                                                p1b_posting_html(company=ats_company))
    candidate = OfficialJobCandidate(P1B_GH_POST, P1B_TITLE, "greenhouse", title=P1B_TITLE,
                                     company=candidate_company or alert_company, location="Remote", job_id="101")
    return official_resolver.validate_candidate_result(p1b_job(company_name=alert_company), candidate, fetched)


def test_p1b_vatica_health_is_not_matched_to_vida_health() -> None:
    # Previously accepted: similarity 0.833 >= the 0.82 global threshold.
    assert p1b_validate("Vatica Health", "Vida Health") is None, "fuzzy company match accepted"
    routes = {"https://boards-api.greenhouse.io/v1/boards/vaticahealth/jobs?content=true":
              {"jobs": [{"id": 7, "title": P1B_TITLE,
                         "absolute_url": "https://job-boards.greenhouse.io/vaticahealth/jobs/7"}]},
              "https://job-boards.greenhouse.io/vaticahealth/jobs/7": p1b_posting_html(company="Vida Health")}
    result, job, _ = p1b_resolve(routes, company_name="Vatica Health")
    assert result.status != OFFICIAL_FOUND_VERIFIED
    # P1c-1: not accepted as a matched posting either; no description carried,
    # and the candidate is rejected specifically by the exact-company rule.
    assert result.status != OFFICIAL_MATCHED_UNVERIFIED
    assert result.description_result is None
    trace = [t for t in job["candidate_validation_trace"] if "vaticahealth/jobs/7" in t["url"]]
    assert trace and not trace[0]["accepted"]
    assert trace[0]["reason"] == "ownership unverified: ATS-reported company does not exactly match"


def test_p1b_alert_copied_candidate_company_cannot_make_a_mismatch_pass() -> None:
    assert p1b_validate("Vatica Health", "Vida Health", candidate_company="Vatica Health") is None


def test_p1b_missing_ats_reported_company_is_insufficient() -> None:
    assert p1b_validate(P1B_COMPANY, None, candidate_company=P1B_COMPANY) is None
    result, _, _ = p1b_resolve(p1b_guessed_tenant_routes("greenhouse", p1b_posting_html(company=None)))
    assert result.status != OFFICIAL_FOUND_VERIFIED


def test_p1b_exact_and_legal_suffix_company_agreement_still_passes_identity() -> None:
    # Identity acceptance remains possible (matched description); ownership is separate.
    assert p1b_validate(P1B_COMPANY, P1B_COMPANY) is not None
    assert p1b_validate("Acme Analytics, Inc.", P1B_COMPANY) is not None
    assert p1b_validate(P1B_COMPANY, "Acme Analytics LLC") is not None


def test_p1b_guessed_alias_is_not_company_agreement() -> None:
    # A former/brand name inferred from a tenant slug is not an established alias.
    assert p1b_validate("Rocket Money", "Truebill", candidate_company="Rocket Money") is None


def test_p1b_global_company_threshold_is_unchanged() -> None:
    from src.enrichment import job_identity
    assert (job_identity.COMPANY_MATCH_THRESHOLD, job_identity.ACCEPT_WITH_COMPANY_THRESHOLD) == (0.82, 0.78)


def main() -> None:
    test_lensa_generic_page_falls_back_to_official_job()
    test_source_apply_url_is_preserved_when_official_url_is_stored()
    test_good_direct_url_does_not_trigger_official_discovery()
    test_valid_aggregator_job_still_triggers_until_official_url_verified()
    test_ambiguous_official_matches_are_not_guessed()
    test_no_official_match_marks_not_found()
    test_blocked_employer_site_marks_blocked()
    test_blocked_same_host_is_fetched_once_per_job()
    test_blocked_host_skip_cannot_create_false_verified_match()
    test_budget_expiry_does_not_promote_partial_verified_candidates()
    test_identity_mismatch_rejects_official_candidate()
    test_dynamic_candidate_fetch_can_verify_official_job()
    test_ui_open_link_prefers_verified_official_url()
    test_ui_open_link_labels_unverified_aggregator_source_page()
    test_s2_bask_employer_proof_replaces_search_copy_of_same_posting()
    test_s2_bask_corporate_brand_failure_keeps_search_copy_untrusted()
    test_s2_unauthorized_external_posting_never_gains_employer_provenance()
    test_s2_search_only_posting_stays_untrusted_when_chain_never_reaches_it()
    test_s2_employer_proven_posting_still_fails_conflicting_identity()
    test_s2_duplicate_discovery_yields_one_candidate_and_keeps_unrelated_distinct()
    test_s2_bask_verifies_via_employer_chain_when_search_returns_nothing()
    test_p1b_guessed_greenhouse_tenant_is_not_verified_official()
    test_p1b_guessed_lever_tenant_is_not_verified_official()
    test_p1b_guessed_ashby_tenant_is_not_verified_official()
    test_p1b_guessed_smartrecruiters_tenant_is_not_verified_official()
    test_p1b_search_discovered_ats_tenant_is_not_verified_official()
    test_p1b_search_discovered_workday_tenant_is_not_verified_official()
    test_p1b_confirmed_root_linked_to_exact_tenant_verifies_with_employer_provenance()
    test_p1b_confirmed_root_linked_to_different_tenant_does_not_verify_other_tenant()
    test_p1b_owned_tenant_with_incorrect_posting_identity_is_rejected()
    test_p1b_vatica_health_is_not_matched_to_vida_health()
    test_p1b_alert_copied_candidate_company_cannot_make_a_mismatch_pass()
    test_p1b_missing_ats_reported_company_is_insufficient()
    test_p1b_exact_and_legal_suffix_company_agreement_still_passes_identity()
    test_p1b_guessed_alias_is_not_company_agreement()
    test_p1b_global_company_threshold_is_unchanged()
    print("Official job resolver tests passed.")


if __name__ == "__main__":
    main()
