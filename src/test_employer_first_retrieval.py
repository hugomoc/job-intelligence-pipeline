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
