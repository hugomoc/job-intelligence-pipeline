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
