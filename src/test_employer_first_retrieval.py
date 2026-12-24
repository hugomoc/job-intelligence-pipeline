"""Employer-first description retrieval (offline; fixtures and disposable databases only)."""

import json

import httpx
import pytest

from src.enrichment import employer_careers, official_job_resolver as resolver
from src.enrichment.ats import ATS_DISCOVERY_CACHE, discover_ats_candidates
from src.enrichment.company_search_name import search_company_name
from src.enrichment.public_search import SearchResponse
from src.test_enrich_jobs_official_retry import with_temp_database


@pytest.fixture(autouse=True)
def _clear_discovery_caches():
    ATS_DISCOVERY_CACHE.clear()
    employer_careers.CAREERS_CACHE.clear()
    yield
    ATS_DISCOVERY_CACHE.clear()
    employer_careers.CAREERS_CACHE.clear()


def _recording_client(pages=None):
    requested = []

    def handler(request):
        url = str(request.url)
        requested.append(url)
        body = (pages or {}).get(url)
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, headers={"content-type": "text/html"}, text=body)

    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True), requested


# Part 1: company name normalization (discovery only).
@pytest.mark.parametrize("stored, expected", [
    ("Acme™, a Kelly Company", "Acme"),
    ("Beta Labs, an Inc 5000 company", "Beta Labs"),
    ("Gamma® Health (a Delta company)", "Gamma Health"),
    ("Omega — part of Sigma Group", "Omega"),
    ("Acme, a Kelly Company (an Inc 5000 company)", "Acme"),
    ("Zeta Corp (TM)", "Zeta Corp"),
    ("Ｆｕｌｌｗｉｄｔｈ Corp", "Fullwidth Corp"),
    ("★Star Tech★", "Star Tech"),
    ("AT&T", "AT&T"),
    ("Procter & Gamble", "Procter & Gamble"),
    ("Hewlett-Packard", "Hewlett-Packard"),
    ("A Company Inc", "A Company Inc"),
    ("Kelly Services", "Kelly Services"),
    ("", ""),
    (None, ""),
])
def test_search_name_normalization(stored, expected):
    assert search_company_name(stored) == expected


def test_search_queries_and_result_filtering_use_the_search_name(monkeypatch):
    queries = []

    def fake_serper(query, client):
        queries.append(query)
        return SearchResponse(("https://careers.acme.com/jobs/123-data-engineer",
                               "https://careers.kellyservices.com/jobs/456-data-engineer"), 2,
                              ({"url": "https://careers.acme.com/jobs/123-data-engineer", "title": ""},
                               {"url": "https://careers.kellyservices.com/jobs/456-data-engineer", "title": ""}))

    monkeypatch.setattr(resolver, "serper_search", fake_serper)
    job = {"record_key": "q", "title": "Data Engineer", "company_name": "Acme™, a Kelly Company"}
    client, _ = _recording_client()
    with client:
        candidates = resolver.search_candidates(job, client, provider="serper")
    assert queries == ["Acme Data Engineer jobs"]
    assert [c.url for c in candidates] == ["https://careers.acme.com/jobs/123-data-engineer"]
    assert job["company_name"] == "Acme™, a Kelly Company"  # stored name unchanged


def test_ats_slug_guesses_use_the_search_name():
    job = {"record_key": "s", "title": "Data Engineer", "company_name": "Acme™, a Kelly Company"}
    client, requested = _recording_client()
    with client:
        assert discover_ats_candidates(job, client) == []
    assert "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true" in requested
    assert not any("kelly" in url for url in requested)
    assert job["company_name"] == "Acme™, a Kelly Company"


def _organization_page(name):
    org = {"@context": "https://schema.org", "@type": "Organization", "name": name,
           "url": "https://acme.com/"}
    return (f"<html><script type='application/ld+json'>{json.dumps(org)}</script>"
            "<a href='https://acme.com/careers'>Careers</a></html>")


def test_search_name_roots_are_probed_first_but_never_confirm_against_another_name():
    def scenario():
        job = {"record_key": "r", "title": "Data Engineer", "company_name": "Acme, a Kelly Company"}
        client, requested = _recording_client({"https://acme.com/": _organization_page("Acme")})
        with client:
            assert employer_careers.discover_employer_candidates(job, client) == []
        roots = [url for url in requested if url.endswith(".com/")]
        assert roots[0] == "https://acme.com/"  # the search-name guess leads
        assert any("kelly" in url for url in roots)  # stored-name guesses still run
        reasons = {entry.get("reason") for entry in job["employer_discovery_trace"]
                   if entry.get("url") == "https://acme.com/"}
        # Brand confirmation still compares the stored name: nothing is confirmed.
        assert "corporate_brand_unconfirmed" in reasons
        assert not any(entry.get("reason") == "corporate_brand_confirmed"
                       for entry in job["employer_discovery_trace"])
    with_temp_database(scenario)


def test_unchanged_names_add_no_extra_roots():
    def scenario():
        job = {"record_key": "u", "title": "Data Engineer", "company_name": "Acme"}
        client, requested = _recording_client()
        with client:
            employer_careers.discover_employer_candidates(job, client)
        assert [url for url in requested if url.endswith(".com/")] == ["https://acme.com/"]
    with_temp_database(scenario)


def test_stored_name_generation_overrides_a_search_name_label_for_the_same_root():
    def scenario():
        # "Acme (TM)" normalizes to "Acme", whose root equals the stored-name root.
        job = {"record_key": "g", "title": "Data Engineer", "company_name": "Acme (TM)"}
        client, requested = _recording_client()
        with client:
            employer_careers.discover_employer_candidates(job, client)
        assert requested.count("https://acme.com/") == 1  # probed once, not once per label
    with_temp_database(scenario)


# Part 2: Workable, JazzHR and Avature readers with tenant-scoped posting keys.
from src.enrichment.ats import avature, jazzhr, workable  # noqa: E402
from src.enrichment.verified_identity_recovery import supported_specific_posting_key  # noqa: E402
from src.verified_posting_identity import (  # noqa: E402
    additive_ats_posting_scope, recruitment_scope, verified_posting_key_from_url,
)

WORKABLE_POST = "https://apply.workable.com/acme/j/ABC1234567/"
JAZZHR_POST = "https://acme.applytojob.com/apply/AbC123xyZ9/Data-Engineer"
AVATURE_POST = "https://acme.avature.net/careers/JobDetail/Data-Engineer/1234"


@pytest.mark.parametrize("url, key, scope", [
    (WORKABLE_POST, "workable:acme:ABC1234567", ("workable", "acme")),
    (WORKABLE_POST + "apply", "workable:acme:ABC1234567", ("workable", "acme")),
    (JAZZHR_POST, "jazzhr:acme.applytojob.com:AbC123xyZ9", ("jazzhr", "acme.applytojob.com")),
    (AVATURE_POST, "avature:acme.avature.net:1234", ("avature", "acme.avature.net")),
    ("https://acme.avature.net/careers/JobDetail?jobId=55", "avature:acme.avature.net:55",
     ("avature", "acme.avature.net")),
])
def test_supported_postings_get_tenant_scoped_keys(url, key, scope):
    assert verified_posting_key_from_url(url) == key
    assert supported_specific_posting_key(url) == key
    assert recruitment_scope(url) == scope
    assert resolver.looks_like_official_or_ats_url(url, "Acme")


@pytest.mark.parametrize("url", [
    "https://apply.workable.com/acme/",                      # board, not a posting
    "https://apply.workable.com/j/ABC1234567",               # tenantless short link
    "https://jobs.workable.com/view/abc/data-engineer",      # Workable's cross-employer board
    "https://acme.applytojob.com/apply",
    "https://acme.avature.net/careers/SearchJobs",
    "https://acme.applytojob.com.evil.example/apply/AbC123xyZ9/x",
    "https://apply.workable.com.evil.example/acme/j/ABC1234567/",
    "http://apply.workable.com/acme/j/ABC1234567/",          # not https
])
def test_listings_short_links_and_lookalikes_get_no_key(url):
    assert additive_ats_posting_scope(url) is None
    # Admission is the gate: even with employer opt-in, nothing here is keyed.
    assert supported_specific_posting_key(url) == ""
    assert supported_specific_posting_key(url, allow_employer=True) == ""
    assert not resolver.looks_like_official_or_ats_url(url, "Acme")
    if ".evil.example" not in url:
        assert verified_posting_key_from_url(url) == ""


def test_tenant_boundaries_do_not_span_accounts_or_the_shared_host():
    assert recruitment_scope(WORKABLE_POST) != recruitment_scope("https://apply.workable.com/other/j/ABC1234567/")
    assert recruitment_scope("https://apply.workable.com/j/ABC1234567") == ("workable", "")
    assert recruitment_scope(JAZZHR_POST) != recruitment_scope("https://other.applytojob.com/apply/AbC123xyZ9/x")


def test_existing_platform_keys_are_unchanged():
    assert verified_posting_key_from_url("https://boards.greenhouse.io/acme/jobs/123") == "greenhouse:123"
    assert verified_posting_key_from_url("https://jobs.lever.co/acme/abc-def") == "lever:abc-def"
    assert recruitment_scope("https://recruiting.ultipro.com/ACM1000/JobBoard/x/OpportunityDetail") == (
        "shared_platform", "")


def _feed_client(routes):
    requested = []

    def handler(request):
        url = str(request.url)
        requested.append(url)
        if url in routes:
            body = routes[url]
            return (httpx.Response(200, json=body) if isinstance(body, dict)
                    else httpx.Response(200, headers={"content-type": "text/html"}, text=body))
        return httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(handler)), requested


def test_workable_reader_builds_tenant_qualified_postings():
    job = {"title": "Data Engineer", "company_name": "Acme"}
    feed = {"jobs": [{"title": "Data Engineer", "shortcode": "ABC1234567", "city": "Austin",
                      "country": "United States", "url": "https://apply.workable.com/j/ABC1234567"},
                     {"title": "Office Manager", "shortcode": "ZZZ9999999"}]}
    client, requested = _feed_client({"https://apply.workable.com/api/v1/widget/accounts/acme": feed})
    with client:
        candidates = workable.discover_candidates(job, client)
    assert [c.url for c in candidates] == [WORKABLE_POST]
    assert requested == ["https://apply.workable.com/api/v1/widget/accounts/acme"]


def test_jazzhr_reader_keeps_only_this_tenants_postings():
    job = {"title": "Data Engineer", "company_name": "Acme"}
    listing = ("<a href='/apply/AbC123xyZ9/Data-Engineer'>Data Engineer</a>"
               "<a href='https://other.applytojob.com/apply/QqQ123xyZ9/Data-Engineer'>Data Engineer</a>"
               "<a href='/apply'>All jobs</a>")
    client, _ = _feed_client({"https://acme.applytojob.com/apply": listing})
    with client:
        candidates = jazzhr.discover_candidates(job, client)
    assert [c.url for c in candidates] == [JAZZHR_POST]


def test_avature_reader_keeps_only_this_tenants_job_details():
    job = {"title": "Data Engineer", "company_name": "Acme"}
    listing = ("<a href='/careers/JobDetail/Data-Engineer/1234'>Data Engineer</a>"
               "<a href='https://other.avature.net/careers/JobDetail/Data-Engineer/9'>Data Engineer</a>"
               "<a href='/careers/SearchJobs?page=2'>Next</a>")
    client, _ = _feed_client({"https://acme.avature.net/careers/SearchJobs": listing})
    with client:
        candidates = avature.discover_candidates(job, client)
    assert [c.url for c in candidates] == [AVATURE_POST]


@pytest.mark.parametrize("reader, marker", [
    (workable, "apply.workable.com/api"), (jazzhr, ".applytojob.com"), (avature, ".avature.net"),
])
def test_new_readers_make_at_most_two_guesses(reader, marker):
    job = {"title": "Data Engineer", "company_name": "Acme Data Platform Group"}
    client, requested = _feed_client({})
    with client:
        assert reader.discover_candidates(job, client) == []
    assert 1 <= sum(marker in url for url in requested) <= 2


def test_search_results_on_supported_ats_postings_become_candidates(monkeypatch):
    urls = (WORKABLE_POST, "https://apply.workable.com/acme/", "https://jobs.workable.com/view/x/y")
    monkeypatch.setattr(resolver, "serper_search", lambda query, client: SearchResponse(
        urls, len(urls), tuple({"url": u, "title": ""} for u in urls)))
    job = {"record_key": "w", "title": "Data Engineer", "company_name": "Acme"}
    client, _ = _recording_client()
    with client:
        candidates = resolver.search_candidates(job, client, provider="serper")
    assert [(c.url, c.source) for c in candidates] == [(WORKABLE_POST, "workable")]


def test_unattested_workable_posting_is_matched_only():
    from src.test_enrich_jobs_official_retry import job_posting_html

    job = {"record_key": "m", "source": "linkedin", "title": "Data Engineer", "company_name": "Example Co",
           "location": "Remote", "apply_url": "https://www.linkedin.com/jobs/view/1/"}
    client, _ = _recording_client({WORKABLE_POST: job_posting_html()})
    with client:
        result = resolver._resolve_from_candidates(
            job, client, [resolver.OfficialJobCandidate(WORKABLE_POST, "Data Engineer", "workable")],
            "ats", attempts=[])
    assert result.status == resolver.OFFICIAL_MATCHED_UNVERIFIED
    assert result.official_job_url is None and result.ownership_attestation is None
    assert result.description_result.final_url == WORKABLE_POST


# Part 3: retrieval order.
from src import enrich_jobs  # noqa: E402
from src.enrichment.staffing_agencies import is_staffing_agency  # noqa: E402

EMAIL_URL = "https://www.linkedin.com/jobs/view/123/"
GH_POST = "https://boards.greenhouse.io/example/jobs/123"


def _order_job(company="Example Co", **fields):
    return {"record_key": "order", "source": "linkedin", "title": "Data Engineer", "company_name": company,
            "location": "Remote", "apply_url": EMAIL_URL, "description": "", "current_word_count": 0,
            "description_state": "NEEDS_ENRICHMENT", "needs_description_enrichment": True, **fields}


def _run_order(monkeypatch, job, *, ats=(), email_ok=False, search=()):
    from src.test_enrich_jobs_official_retry import job_posting_html

    events = []

    def careers(job_arg, client, **kwargs):
        if not kwargs.get("corporate_leads") and not kwargs.get("search_postings"):
            events.append("careers")
        return []

    def ats_guesses(job=None, client=None):
        events.append("ats")
        return [resolver.OfficialJobCandidate(url, "Data Engineer", "greenhouse") for url in ats]

    def searching(job_arg, client, provider=None):
        events.append("search")
        job_arg["public_search_trace"] = {"organic_results": []}
        return [resolver.OfficialJobCandidate(url, "Data Engineer", "greenhouse") for url in search]

    monkeypatch.setattr(employer_careers, "discover_employer_candidates", careers)
    monkeypatch.setattr(resolver, "discover_ats_candidates", ats_guesses)
    monkeypatch.setattr(resolver, "search_candidates", searching)
    monkeypatch.setattr(resolver, "fetch_dynamic_job_description", lambda url: None)

    def handler(request):
        url = str(request.url)
        if url == EMAIL_URL:
            events.append("email")
            return (httpx.Response(200, headers={"content-type": "text/html"}, text=job_posting_html())
                    if email_ok else httpx.Response(404))
        if url == GH_POST:
            events.append("candidate")
            return httpx.Response(200, headers={"content-type": "text/html"}, text=job_posting_html())
        return httpx.Response(404)

    outcome = {}

    def scenario():
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
            outcome["result"] = enrich_jobs.process_enrichment_job(job, client, defer_description_write=True)
    with_temp_database(scenario)
    return events, outcome["result"]


def test_employer_stage_recovers_the_description_before_the_email_url(monkeypatch):
    job = _order_job()
    events, result = _run_order(monkeypatch, job, ats=[GH_POST])
    assert events == ["careers", "ats", "candidate"]  # no email URL, no search
    assert result.pending_description is not None and result.pending_description.final_url == GH_POST
    assert result.official_resolution.status == resolver.OFFICIAL_MATCHED_UNVERIFIED
    assert job["retrieval_order"] == "direct_employer"


def test_email_url_is_read_last_and_only_after_public_search(monkeypatch):
    # R-01 replaces the PR #95 expectation (email before search).
    job = _order_job()
    events, result = _run_order(monkeypatch, job, email_ok=True)
    assert events == ["careers", "ats", "search", "email"]
    assert result.pending_description is not None
    assert result.official_resolution.status == resolver.OFFICIAL_NOT_FOUND
    assert "search_skipped_reason" not in job


def test_public_search_precedes_the_email_url_for_direct_employers(monkeypatch):
    # R-01 replaces the PR #95 expectation (search as the last resort).
    job = _order_job()
    events, result = _run_order(monkeypatch, job, search=[GH_POST])
    assert events == ["careers", "ats", "search", "candidate"]
    assert result.pending_description is not None and result.pending_description.final_url == GH_POST


def test_staffing_agencies_go_to_manual_review_instead_of_search(monkeypatch):
    assert is_staffing_agency("Robert Half International Inc.")
    job = _order_job(company="Robert Half")
    events, result = _run_order(monkeypatch, job, search=[GH_POST])
    assert events == ["careers", "ats", "email"]
    assert result.pending_description is None and result.official_resolution is None
    assert job["retrieval_order"] == "staffing_agency"
    assert job["search_skipped_reason"] == "staffing_agency_manual_review"


def test_employer_only_work_keeps_the_existing_single_resolution(monkeypatch):
    job = _order_job(needs_description_enrichment=False, needs_official_resolution=True,
                     requires_trusted_posting_key=True)
    events, _ = _run_order(monkeypatch, job)
    assert events == ["careers", "ats", "search"]  # no email fetch for employer-only work


def test_official_cooldown_skips_the_employer_stage(monkeypatch):
    # The cooldown follows a completed search, so only the email URL is left.
    job = _order_job(needs_official_resolution=False, official_url_status=resolver.OFFICIAL_NOT_FOUND)
    events, _ = _run_order(monkeypatch, job, email_ok=True)
    assert events == ["email"]
    # R-01: a cooldown with no completed search on record never opens the email URL.
    events, _ = _run_order(monkeypatch, _order_job(needs_official_resolution=False), email_ok=True)
    assert events == []


def test_protected_email_urls_stay_guarded_after_the_employer_stage(monkeypatch):
    job = _order_job(apply_url="https://sg3email.lensa.com/ls/click/private-path?upn=private-query", source="lensa")
    events, result = _run_order(monkeypatch, job, search=[GH_POST])
    assert "email" not in events
    assert result.result.status in {"policy_skipped", "enriched"}
    assert events == ["careers", "ats", "search", "candidate"]


def test_an_email_url_that_is_an_ats_posting_is_the_company_ats_step(monkeypatch):
    job = _order_job(apply_url=GH_POST)
    events, result = _run_order(monkeypatch, job)
    assert events[0] == "candidate"  # fetched first, no careers or ATS guessing before it
    assert "careers" not in events and "ats" not in events and "search" not in events
    assert result.pending_description is not None


# Part 4: scheduling tiers and confirmed-expired exclusion.
from datetime import datetime, timedelta, timezone  # noqa: E402

from src.targeted_enrichment import plan_daily_enrichment  # noqa: E402
from src.test_enrichment_recovery import job as plan_job  # noqa: E402

PLAN_NOW = datetime(2026, 12, 9, 12, tzinfo=timezone.utc)


def _plan_job(key, discovered_days, *, attempted_days=None, **fields):
    base = dict(discovered_at=PLAN_NOW - timedelta(days=discovered_days), source="linkedin",
                apply_url=f"https://www.linkedin.com/jobs/view/{key}/")
    if attempted_days is not None:
        base.update(attempt_count=1, previous_status="blocked", official_url_status="SEARCH_DEFERRED",
                    official_url_source="search", previous_attempted_at=PLAN_NOW - timedelta(days=attempted_days),
                    official_url_resolved_at=PLAN_NOW - timedelta(days=attempted_days))
    base.update(fields)
    return plan_job(key, **base)


def _tiered_inventory():
    return [
        _plan_job("historical-new", 30),
        _plan_job("historical-retry", 40, attempted_days=10),
        _plan_job("recent-retry", 6, attempted_days=8),
        _plan_job("recent-unresolved", 5),
        _plan_job("new", 0.5),
    ]


def test_priority_tiers_order_the_daily_queue():
    selected, stats = plan_daily_enrichment(_tiered_inventory(), 25, now=PLAN_NOW)
    assert [j["record_key"] for j in selected] == [
        "new", "recent-unresolved", "recent-retry", "historical-new", "historical-retry"]
    assert [j["daily_queue_tier"] for j in selected] == [1, 2, 3, 4, 4]
    assert stats["selected_by_tier"] == {1: 1, 2: 1, 3: 1, 4: 2}


def test_higher_tiers_fill_the_unchanged_limit_first():
    selected, stats = plan_daily_enrichment(_tiered_inventory(), 2, now=PLAN_NOW)
    assert [j["record_key"] for j in selected] == ["new", "recent-unresolved"]
    assert stats["runnable"] == 5 and stats["selected"] == 2


def _expired_cases():
    official = "https://boards.greenhouse.io/example/jobs/9"
    return {
        "source-404": dict(previous_http_status=404, previous_requested_url="https://www.linkedin.com/jobs/view/source-404/"),
        "source-410": dict(previous_http_status=410, previous_requested_url="https://www.linkedin.com/jobs/view/source-410/"),
        "official-404": dict(previous_http_status=404, previous_requested_url=official, official_job_url=official,
                             official_url_status="FOUND_VERIFIED"),
        "closed": dict(_verified_fields(), actionability_status="INACTIVE",
                       actionability_posting_key="greenhouse:123",
                       actionability_official_url=_verified_fields()["official_job_url"]),
    }


def _verified_fields():
    from src.test_actionability import job as actionable_job
    verified = actionable_job()
    return {key: verified[key] for key in ("official_url_status", "official_job_url", "verified_posting_key",
                                           "verified_posting_key_source", "verified_posting_key_trust")}


@pytest.mark.parametrize("case", list(_expired_cases()))
def test_confirmed_expired_postings_are_excluded_from_automatic_retry(case):
    expired = _plan_job(case, 6, attempted_days=8, **_expired_cases()[case])
    selected, stats = plan_daily_enrichment([expired], 25, now=PLAN_NOW)
    assert selected == [] and stats["expired"] == 1
    assert enrich_jobs.confirmed_expired(expired)


@pytest.mark.parametrize("fields", [
    dict(previous_http_status=404, previous_requested_url="https://boards.greenhouse.io/other/jobs/1"),  # search candidate
    dict(previous_http_status=404, previous_requested_url="https://boards.greenhouse.io/example/jobs/9",
         official_job_url="https://boards.greenhouse.io/example/jobs/9", official_url_status="MATCHED_UNVERIFIED"),
    dict(previous_http_status=403, previous_requested_url="https://www.linkedin.com/jobs/view/x/"),
    dict(actionability_status="UNKNOWN"),
    # Stale: closed state recorded for another posting than the one now verified.
    dict(_verified_fields(), actionability_status="INACTIVE", actionability_posting_key="greenhouse:999",
         actionability_official_url="https://boards.greenhouse.io/acme/jobs/999"),
    dict(_verified_fields(), actionability_status="INACTIVE", actionability_posting_key="greenhouse:123",
         actionability_official_url="https://boards.greenhouse.io/acme/jobs/999"),
    # No trusted posting at all: a closed state cannot be bound to anything.
    dict(actionability_status="INACTIVE", actionability_posting_key="greenhouse:123"),
])
def test_other_failures_are_not_expiry(fields):
    retry = _plan_job("x", 6, attempted_days=8, **fields)
    assert not enrich_jobs.confirmed_expired(retry)
    selected, stats = plan_daily_enrichment([retry], 25, now=PLAN_NOW)
    assert len(selected) == 1 and stats["expired"] == 0


def test_queue_loader_skips_expired_postings_unless_forced():
    from src import database
    from src.test_enrich_jobs_official_retry import insert_attempt, insert_raw_job

    def scenario():
        url = "https://www.linkedin.com/jobs/view/gone/"
        old = datetime.now(timezone.utc) - timedelta(days=30)
        insert_raw_job("gone", source="linkedin", title="Senior Data Engineer", company_name="Acme",
                       description="Short alert", apply_url=url)
        insert_attempt("gone", source="linkedin", status="fetch_error", official_status="OFFICIAL_NOT_FOUND",
                       official_resolved_at=old, attempted_at=old, http_status=404)
        with database.get_connection() as connection:
            connection.execute("UPDATE job_enrichment_attempts SET requested_url = ? WHERE record_key = 'gone'", [url])
        load = lambda force: [j["record_key"] for j in enrich_jobs.load_jobs_to_enrich(  # noqa: E731
            limit=10, minimum_words=40, source=None, retry_failed=True, force=force)]
        assert load(False) == []
        assert load(True) == ["gone"]
    with_temp_database(scenario)


# Part 5: a job without a description stays visible for manual review, with its link.
# R-01: an opaque email tracker is never offered as the link.
@pytest.mark.parametrize("source, company, url, offered", [
    ("linkedin", "Acme", "https://www.linkedin.com/jobs/view/555/", True),
    ("glassdoor", "Robert Half", "https://www.glassdoor.com/job-listing/index.htm?jl=7", True),
    ("lensa", "Acme", "https://sg3email.lensa.com/ls/click?upn=manual-use", False),
])
def test_jobs_without_a_description_stay_visible_for_manual_review(source, company, url, offered):
    from src import database
    from src.repositories import recommendation_repository as repo
    from src.test_enrich_jobs_official_retry import insert_attempt
    from src.test_main_jobs_visibility import insert, run_db
    from src.ui import job_visibility as vis
    from src.ui.job_links import select_job_open_target

    def body():
        enrich_jobs.initialize_enrichment_tables()
        with database.get_connection() as connection:
            insert(connection, "manual", source, "Senior Data Engineer", url, company=company)
        insert_attempt("manual", source=source, status="blocked", official_status="OFFICIAL_NOT_FOUND",
                       attempt_count=3)
        jobs = {job["record_key"]: job for job in repo.load_all_jobs(resume_hash="")}
        job = jobs["manual"]
        assert vis.is_visible_for_review_filter(job, vis.REVIEW_FILTER_ALL_RELEVANT)
        assert vis.classify_job_review_bucket(job) == vis.REVIEW_BUCKET_NEEDS_REVIEW
        assert vis.job_card_state(job) == vis.JOB_STATE_UNVERIFIED_NEEDS_DESCRIPTION
        assert select_job_open_target(job).url == (url if offered else None)
        assert job["apply_url"] == url
    run_db(body)


# Part 6: a recovered description is scored in the same run.
def test_a_description_recovered_by_enrichment_is_scored_in_the_same_run():
    from dataclasses import replace

    from src import database
    from src.test_candidate_assessments import JD, NEW
    from src.test_recommendation_repository import with_temp_review_database
    from src.test_scoring_queue_guards import ProviderFakes, candidate_with_jobs, no_enrichment, run_service
    from src.ui import daily_workflow_service as svc

    def run():
        candidate_with_jobs(1)
        with database.get_connection() as connection:
            connection.execute("UPDATE raw_jobs SET description = 'Short alert' WHERE record_key = 'job-0'")
        assert svc.load_scoring_backlog_status(NEW, 0).unscored_candidates == 0

        def enrichment(**kwargs):
            with database.get_connection() as connection:  # the run recovers the description
                connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = 'job-0'", [JD])
            return replace(no_enrichment(), jobs_selected=1, jobs_processed=1, descriptions_updated=1)

        fakes = ProviderFakes()
        result = run_service(None, fakes, enrichment=enrichment)
        assert fakes.saved == ["job-0"]
        assert (result.scores_saved, result.remaining_eligible) == (1, 0)
    with_temp_review_database(run)


# Part 7: per-run reporting.
from zoneinfo import ZoneInfo  # noqa: E402

from src.run_report import FreshCoverage, RunReport, fresh_coverage  # noqa: E402


def test_run_report_rate_and_lines():
    report = RunReport(attempts=20, descriptions_recovered=5, newly_scored=4, policy_skipped=3,
                       fresh=FreshCoverage(new_relevant=6, attempted=5, scored=2))
    assert report.recovery_rate == 0.25
    assert report.lines() == (
        "Run report", "Attempts: 20", "Descriptions recovered: 5", "Recovery rate: 25%",
        "Newly scored jobs (any verdict): 4",
        "Fresh coverage: 6 new relevant today; attempted 5; scored 2", "Policy-skipped: 3")
    empty = RunReport(attempts=0, descriptions_recovered=0, newly_scored=0, policy_skipped=0, fresh=None)
    assert empty.recovery_rate is None
    assert "Recovery rate: n/a" in empty.lines() and "Fresh coverage: unavailable" in empty.lines()
    assert report.as_dict()["recovery_rate"] == 0.25


PACIFIC = ZoneInfo("America/Los_Angeles")
COHORT_NOW = datetime(2026, 12, 9, 18, tzinfo=PACIFIC)


def _inventory_job(key, discovered, *, exact=None, title="Senior Data Engineer", status="new", **fields):
    return dict(record_key=key, exact_posting_key=exact or key, title=title, application_status=status,
                discovered_at=discovered, source="linkedin", **fields)


def test_fresh_cohort_uses_pacific_days_exact_postings_and_earliest_discovery():
    from src.targeted_enrichment import fresh_cohort
    utc = timezone.utc
    jobs = [
        _inventory_job("pt-after-midnight", datetime(2026, 12, 9, 8, 30, tzinfo=utc)),   # 00:30 PT Dec 9
        _inventory_job("pt-before-midnight", datetime(2026, 12, 9, 7, 30, tzinfo=utc)),  # 23:30 PT Dec 8
        _inventory_job("alias-a", datetime(2026, 12, 9, 17, tzinfo=PACIFIC), exact="exact:shared"),
        _inventory_job("alias-b", datetime(2026, 12, 9, 9, tzinfo=PACIFIC), exact="exact:shared"),
        _inventory_job("old-alias", datetime(2026, 12, 8, 9, tzinfo=PACIFIC), exact="exact:reposted"),
        _inventory_job("new-alias", datetime(2026, 12, 9, 9, tzinfo=PACIFIC), exact="exact:reposted"),
        _inventory_job("applied-alias", datetime(2026, 12, 9, 9, tzinfo=PACIFIC), exact="exact:handled",
                       status="applied"),
        _inventory_job("new-handled-alias", datetime(2026, 12, 9, 9, tzinfo=PACIFIC), exact="exact:handled"),
        _inventory_job("off-target", datetime(2026, 12, 9, 9, tzinfo=PACIFIC), title="Registered Nurse"),
        _inventory_job("skill-gap", datetime(2026, 12, 9, 9, tzinfo=PACIFIC), critical_skill_gaps=["Rust"]),
        _inventory_job("unknown-date", None),
    ]
    cohort = fresh_cohort(jobs, now=COHORT_NOW)
    assert cohort == {"pt-after-midnight": ("pt-after-midnight",), "exact:shared": ("alias-a", "alias-b")}


def test_fresh_coverage_counts_postings_attempted_and_scored_in_this_run():
    from src.run_report import fresh_coverage
    cohort = {"exact:one": ("a1", "a2"), "exact:two": ("b1",), "exact:three": ("c1",)}
    coverage = fresh_coverage(cohort, processed_record_keys=("a2", "b1", "elsewhere"), scored_record_keys=("a1",))
    assert coverage == FreshCoverage(new_relevant=3, attempted=2, scored=1)
    assert fresh_coverage(None, (), ()) is None
    assert fresh_coverage({}, ("x",), ("y",)) == FreshCoverage(0, 0, 0)


def test_daily_workflow_reports_the_run():
    from dataclasses import replace

    from src import database
    from src.test_candidate_assessments import JD
    from src.test_recommendation_repository import with_temp_review_database
    from src.test_scoring_queue_guards import ProviderFakes, candidate_with_jobs, no_enrichment, run_service

    def run():
        candidate_with_jobs(1)
        with database.get_connection() as connection:
            connection.execute("UPDATE raw_jobs SET description = 'Short alert' WHERE record_key = 'job-0'")

        # The cohort is fixed when the plan loads: three fresh postings, one of
        # them (exact:old) scored before this run and not attempted in it.
        cohort = {"exact:job-0": ("job-0",), "exact:other": ("other-1",), "exact:old": ("old-1",)}

        def enrichment(**kwargs):
            with database.get_connection() as connection:
                connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = 'job-0'", [JD])
            return replace(no_enrichment(), jobs_selected=4, jobs_processed=4, descriptions_updated=1,
                           policy_skipped=2, fresh_cohort=cohort,
                           processed_record_keys=("job-0", "other-1", "not-fresh-1", "not-fresh-2"))

        result = run_service(None, ProviderFakes(), enrichment=enrichment)
        report = result.run_report
        assert (report["attempts"], report["descriptions_recovered"], report["recovery_rate"]) == (4, 1, 0.25)
        assert (report["newly_scored"], report["policy_skipped"]) == (1, 2)
        assert report["fresh"] == {"new_relevant": 3, "attempted": 2, "scored": 1}
        assert "Run report" in result.log_lines and "Recovery rate: 25%" in result.log_lines
        assert "Fresh coverage: 3 new relevant today; attempted 2; scored 1" in result.log_lines
    with_temp_review_database(run)


def test_plan_loader_captures_the_fresh_cohort_once_from_the_full_inventory(monkeypatch):
    from src.ui import daily_workflow_service
    jobs = [plan_job("fresh", discovered_at=datetime.now(PACIFIC)),
            plan_job("fresh-2", discovered_at=datetime.now(PACIFIC)),
            plan_job("old", discovered_at=datetime(2026, 1, 1, tzinfo=PACIFIC))]
    monkeypatch.setattr(daily_workflow_service, "load_jobs_to_enrich", lambda **kwargs: [dict(j) for j in jobs])
    monkeypatch.setattr(daily_workflow_service, "load_sources", lambda: [])
    _, stats = daily_workflow_service.load_daily_enrichment_plan(limit=1, include_fresh_cohort=True)
    # The whole inventory, not just the one job the limit selects.
    assert stats["fresh_cohort"] == {"exact:fresh": ("fresh",), "exact:fresh-2": ("fresh-2",)}
    assert stats["selected"] == 1
    _, plain = daily_workflow_service.load_daily_enrichment_plan(limit=1)
    assert "fresh_cohort" not in plain


@pytest.mark.parametrize("name", ["Softworld", "Softworld, a Kelly Company", "Sira Consulting", "Flexton Inc."])
def test_added_staffing_agencies_are_recognized(name):
    assert is_staffing_agency(name)


def _replay_postings(monkeypatch, job, postings, *, provider):
    """Replay retained title/location fields with offline, posting-bound data."""
    from src.enrichment.ats.greenhouse import API_SOURCE, fetch_job_board_api_posting
    from src.enrichment.job_description import JobDescriptionResult

    description = "Build reliable data pipelines using Python and SQL. " * 12
    ids = {url.rsplit("/", 1)[1]: fields for url, fields in postings.items()}

    def api(request):
        posting_id = request.url.path.rsplit("/", 1)[1]
        title, location = ids[posting_id]
        return httpx.Response(200, json={"id": posting_id, "title": title,
                                        "company_name": job["company_name"], "location": {"name": location},
                                        "content": description})

    def fetch(candidate, client):
        if provider == "greenhouse":
            result = fetch_job_board_api_posting(candidate.url, client)
            assert result.resolved_location_source == API_SOURCE
            return result
        title, location = postings[candidate.url]
        return JobDescriptionResult(
            requested_url=candidate.url, final_url=candidate.url, status="enriched", http_status=200,
            description=description, word_count=96, error_message=None, extraction_method="jobposting_json_ld",
            resolved_title=title, resolved_company=job["company_name"], resolved_location=location,
            resolved_location_source="jobposting_json_ld", resolved_company_source="jobposting_json_ld",
        )

    monkeypatch.setattr(resolver, "fetch_candidate_description", fetch)
    candidates = [resolver.OfficialJobCandidate(url, title, provider) for url, (title, _) in postings.items()]
    with httpx.Client(transport=httpx.MockTransport(api)) as client:
        return resolver.resolve_from_candidates(job, client, candidates, "ats")


def test_p2_floqast_rejects_design_and_pune_and_keeps_san_jose(monkeypatch):
    # Until December 23, 2026 "Pune" alone was an unknown country and made the result
    # ambiguous. A US alert never matches a posting outside the US (user decision).
    job = _order_job("FloQast", title="Senior Data Engineer", location="San Jose, CA")
    urls = [f"https://jobs.lever.co/example/00000000-0000-0000-0000-{n:012d}" for n in range(3)]
    postings = dict(zip(urls, [
        ("Senior Data Engineer", "Pune"),
        ("Senior Data Engineer", "San Jose, California"),
        ("Senior Design Engineer", "Los Angeles, California, Chicago, Illinois, Austin, Texas, New York City, NY, San Jose, California"),
    ]))
    result = _replay_postings(monkeypatch, job, postings, provider="lever")
    assert result.status != resolver.OFFICIAL_AMBIGUOUS
    assert result.description_result is not None and result.description_result.final_url == urls[1]
    traces = {row["url"]: row for row in job["candidate_validation_trace"]}
    assert "primary occupation mismatch" in traces[urls[2]]["reason"]
    assert traces[urls[0]]["accepted"] is False and "location mismatch" in traces[urls[0]]["reason"]
    assert traces[urls[1]]["accepted"] is True


def test_p2_jane_street_api_geography_and_occupation_preserve_nyc_ambiguity(monkeypatch):
    job = _order_job("Jane Street", title="Data Engineer", location="New York, NY")
    postings = {f"https://job-boards.greenhouse.io/example/jobs/{identifier}": (title, location)
                for identifier, title, location in (
                    (6558007002, "Data Engineer", "New York, New York, United States"),
                    (8631973002, "Data Engineer", "New York, New York, United States"),
                    (7229633002, "Data Engineer", "London, England, United Kingdom"),
                    (7668113002, "Data Engineer", "Hong Kong, Hong Kong"),
                    (5002846002, "Data Center Engineer", "New York, New York, United States"),
                )}
    result = _replay_postings(monkeypatch, job, postings, provider="greenhouse")
    assert result.status == resolver.OFFICIAL_AMBIGUOUS
    assert result.official_job_url is None and result.description_result is None
    traces = {trace["url"].rsplit("/", 1)[1]: trace for trace in job["candidate_validation_trace"]}
    assert {key for key, trace in traces.items() if trace["accepted"]} == {"6558007002", "8631973002"}
    for identifier in ("7229633002", "7668113002"):
        assert "authoritative country conflicts" in traces[identifier]["reason"]
    assert "primary occupation mismatch" in traces["5002846002"]["reason"]


def test_p2_block_bound_greenhouse_api_location_veto(monkeypatch):
    job = _order_job("Block", title="Senior Data Engineer, Product", location="New York, NY")
    result = _replay_postings(monkeypatch, job, {
        "https://job-boards.greenhouse.io/example/jobs/5442647008": (
            "Senior Data Engineer, Product", "Bay Area, CA, United States of America"),
    }, provider="greenhouse")
    assert result.status == resolver.OFFICIAL_NOT_FOUND
    assert "authoritative US state conflicts" in result.official_url_validation_reason


def test_p2_oportun_bare_remote_preserves_unverified_match(monkeypatch):
    job = _order_job("Oportun", title="Sr. Data Analytics Engineer (R14153)", location="Remote")
    result = _replay_postings(monkeypatch, job, {
        "https://job-boards.greenhouse.io/example/jobs/4722688005": (
            "Sr. Data Analytics Engineer (R14153)", "Remote - MX"),
    }, provider="greenhouse")
    assert result.status == resolver.OFFICIAL_MATCHED_UNVERIFIED
    assert result.official_job_url is None
    assert result.identity_validation.location_compatibility == "unknown"


def test_p2_explicit_remote_country_and_untrusted_location_are_separate():
    from src.enrichment.job_identity import location_compatibility

    assert location_compatibility("United States (Remote)", "Remote - MX", "greenhouse_job_board_api")[0] == "mismatch"
    assert location_compatibility("United States (Remote)", "Remote - MX", "url_slug")[0] == "unknown"
    assert location_compatibility("USA (Remote)", "Santa Fe, New Mexico (Remote)", "greenhouse_job_board_api")[0] == "compatible"


def test_p2_exact_original_posting_beats_owned_but_unproven_competitor():
    from dataclasses import replace
    from src.enrichment.job_description import JobDescriptionResult
    from src.enrichment.job_identity import validate_job_identity

    exact_url = "https://job-boards.greenhouse.io/example/jobs/111"
    competing_url = "https://job-boards.greenhouse.io/other/jobs/111"
    job = _order_job(apply_url=exact_url, source="greenhouse")
    accepted = validate_job_identity(
        original_title=job["title"], original_company=job["company_name"],
        resolved_title=job["title"], resolved_company=job["company_name"],
    )

    def candidate(url):
        return resolver.OfficialJobCandidate(url, job["title"], "greenhouse")

    def fetched(url):
        return JobDescriptionResult(requested_url=url, final_url=url, status="enriched", http_status=200,
                                    extraction_method="jobposting_json_ld", description="Example description",
                                    word_count=2, error_message=None, resolved_title=job["title"],
                                    resolved_company=job["company_name"], resolved_company_source="jobposting_json_ld")

    exact = resolver.validate_candidate_result(job, candidate(exact_url), fetched(exact_url))
    competitor = resolver.validate_candidate_result(job, candidate(competing_url), fetched(competing_url))
    assert exact is not None and competitor is not None
    competitor = replace(competitor, official_eligible=True)
    exact = replace(exact, validation=replace(accepted, confidence=0.92))
    chosen = resolver.choose_verified_candidate([competitor, exact])
    assert chosen.status == resolver.OFFICIAL_MATCHED_UNVERIFIED
    assert chosen.description_result.final_url == exact_url
    assert exact.exact_original_posting and not competitor.exact_original_posting

    # A stronger word count or ownership on a distinct tenant cannot break a tie.
    competing_description = replace(competitor.result, word_count=500)
    ambiguous = resolver.choose_verified_candidate([
        replace(competitor, result=competing_description),
        replace(exact, exact_original_posting=False, validation=accepted),
    ])
    assert ambiguous.status == resolver.OFFICIAL_AMBIGUOUS

    ordered = resolver.ranked_candidates(job, [candidate(competing_url), candidate(exact_url)])
    assert [item.url for item in ordered] == [exact_url, competing_url]


@pytest.mark.parametrize("exact_location, competitor_title, outcome", [
    ("New York, NY / San Francisco, CA", "Senior Data Engineer II", resolver.OFFICIAL_MATCHED_UNVERIFIED),
    ("California", "Senior Data Engineer II", resolver.OFFICIAL_AMBIGUOUS),
    ("San Francisco, CA", "Senior Data Engineer", resolver.OFFICIAL_AMBIGUOUS),
])
def test_p2_exact_title_city_tiebreak_requires_discriminating_evidence(
    monkeypatch, exact_location, competitor_title, outcome,
):
    job = _order_job("Example Co", title="Senior Data Engineer", location="San Francisco, CA")
    exact_url = "https://job-boards.greenhouse.io/example/jobs/543"
    competing_url = "https://job-boards.greenhouse.io/example/jobs/544"
    result = _replay_postings(monkeypatch, job, {
        competing_url: (competitor_title, "California"),
        exact_url: (job["title"], exact_location),
    }, provider="greenhouse")

    traces = job["candidate_validation_trace"]
    assert len(traces) == 2
    assert all(trace["accepted"] for trace in traces)
    assert result.status == outcome
    if outcome == resolver.OFFICIAL_MATCHED_UNVERIFIED:
        assert result.description_result.requested_url.endswith("/543")
    else:
        assert result.description_result is None


def test_p2_same_posting_aliases_keep_owned_representative_without_joining_tenants():
    from src.enrichment.job_description import JobDescriptionResult
    from src.enrichment.job_identity import validate_job_identity

    validation = validate_job_identity(
        "Senior Data Engineer", "Example Co", "Senior Data Engineer", "Example Co",
        "San Francisco, CA", "San Francisco, CA", "greenhouse_job_board_api",
    )
    public = "https://job-boards.greenhouse.io/example/jobs/111"
    api = "https://boards-api.greenhouse.io/v1/boards/example/jobs/111"
    other = "https://job-boards.greenhouse.io/other/jobs/111"

    def candidate(url, *, owned=False):
        return resolver.VerifiedOfficialJob(
            resolver.OfficialJobCandidate(url, "Senior Data Engineer", "greenhouse"),
            JobDescriptionResult(
                requested_url=url, final_url=url, status="enriched", http_status=200,
                extraction_method="greenhouse_job_board_api", description="Posting description",
                word_count=2, error_message=None,
            ),
            validation,
            official_eligible=owned,
            ownership_attested=owned,
        )

    public_copy = candidate(public)
    owned_copy = candidate(api, owned=True)
    for aliases in ([public_copy, owned_copy], [owned_copy, public_copy]):
        selected = resolver.choose_verified_candidate(aliases)
        assert selected.status == resolver.OFFICIAL_FOUND_VERIFIED
        assert selected.official_job_url == api

    # Equal numerical posting IDs cannot merge otherwise plausible candidates
    # across independent tenants, even when one is owned.
    result = resolver.choose_verified_candidate([public_copy, owned_copy, candidate(other)])
    assert result.status == resolver.OFFICIAL_AMBIGUOUS
    assert result.description_result is None
