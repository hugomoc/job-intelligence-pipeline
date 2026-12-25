"""P9: known job aggregators never enter corporate employer-ownership probing.

Offline: httpx.MockTransport only; search and ATS discovery are patched. No
live requests or paid search calls.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from src.enrichment import employer_careers as careers
from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats import ATS_DISCOVERY_CACHE
from src.enrichment.ats.base import OfficialJobCandidate
from src.enrichment.job_description import fetch_job_description
from src.enrichment.retrieval_policy import blocked_destination
from src.job_domains import THIRD_PARTY_DOMAINS, is_third_party_url

VAIA = "https://talents.vaia.com/companies/example-widget/allen/data-engineer-169428772"
CORP = "https://examplewidget.com/"
CAREERS = "https://careers.examplewidget.com/"
SEARCH = CAREERS + "search?k=Data+Engineer&board=12"
POST = CAREERS + "job/allen/data-engineer/12345"
DESCRIPTION = ("Responsibilities include building SQL pipelines and data models. "
               "Qualifications: Python and SQL engineering experience. ") * 30

P9_AGGREGATORS = ("vaia.com", "zippia.com", "remoterocketship.com", "clearancejobs.com", "startup.jobs",
                  "welcometothejungle.com", "workinbiotech.com", "realanalystjobs.com", "leadiq.com",
                  "ziprecruiter.com", "theorg.com", "builtinla.com")


def job(**extra):
    return {"title": "Data Engineer", "company_name": "Example Widget", "location": "Allen, TX",
            "source": "glassdoor", "record_key": "p9", **extra}


def posting_page(company="Example Widget"):
    node = {"@type": "JobPosting", "title": "Data Engineer", "hiringOrganization": {"name": company},
            "identifier": {"value": "456"}, "jobLocation": {"name": "Allen, Texas, United States"},
            "description": DESCRIPTION}
    return (f'<title>Data Engineer</title><link rel="canonical" href="{POST}">'
            f'<script type="application/ld+json">{json.dumps(node)}</script>')


def employer_pages():
    organization = {"@type": "Organization", "name": "Example Widget", "url": CORP}
    return {
        CORP: f'<script type="application/ld+json">{json.dumps(organization)}</script>'
              f'<a href="{CAREERS}">Careers</a>',
        CAREERS: (f'<title>Example Widget Careers</title><a href="{CORP}">Corporate</a>'
                  '<form action="/search"><input type="search" name="k">'
                  '<input type="hidden" name="board" value="12"></form>'),
        SEARCH: f'<title>Example Widget</title><a href="{POST}">Data Engineer</a>',
        POST: posting_page(),
    }


def aggregator_page(company="Example Widget"):
    # Even an aggregator page claiming the employer's brand must never be fetched
    # as, or count as, the employer's corporate site.
    organization = {"@type": "Organization", "name": company, "url": VAIA}
    return (f'<script type="application/ld+json">{json.dumps(organization)}</script>'
            f'<a href="https://talents.vaia.com/companies/example-widget/jobs">Careers</a>')


class Site:
    def __init__(self, pages):
        self.pages = pages
        self.requests: list[str] = []

    def __call__(self, request):
        url = str(request.url)
        self.requests.append(url)
        body = self.pages.get(url)
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200 if body is not None else 404, text=body or "",
                              headers={"content-type": "text/html"}, request=request)

    def hosts(self):
        return {httpx.URL(url).host for url in self.requests}

    def aggregator_requests(self):
        return [url for url in self.requests if careers.excluded_corporate_lead(url)]


@pytest.fixture(autouse=True)
def clean_caches():
    careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    yield
    careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()


def client_for(site):
    return httpx.Client(transport=httpx.MockTransport(site), follow_redirects=True)


def skipped(trace):
    return [event for event in trace if event.get("reason") == careers.OWNERSHIP_PROBE_SKIPPED]


# ------------------------------------------------------------ classification
@pytest.mark.parametrize("url", [
    VAIA, "https://vaia.com/", "https://www.vaia.com/companies/x", "https://TALENTS.VAIA.COM./companies/x",
    *(f"https://{domain}/x" for domain in P9_AGGREGATORS),
    *(f"https://jobs.{domain}/x" for domain in P9_AGGREGATORS),
])
def test_known_aggregators_and_their_subdomains_are_not_ownership_candidates(url):
    assert careers.excluded_corporate_lead(url)


@pytest.mark.parametrize("domain", sorted(THIRD_PARTY_DOMAINS) + ["indeed.com", "linkedin.com", "talent.com"])
def test_existing_policy_aggregators_remain_excluded(domain):
    assert careers.excluded_corporate_lead(f"https://www.{domain}/company/example-widget")


@pytest.mark.parametrize("url", [
    "https://vaiahealth.com/", "https://myvaia.com/", "https://vaia.co/", "https://vaia.com.example-widget.com/",
    "https://notzippia.com/", "https://zippia.co/", "https://startupjobs.com/", "https://startup.jobsite.com/",
    "https://welcometothejungle-agency.com/", "https://remoterocketships.com/", "https://leadiqs.com/",
    "https://clearancejobs.example-widget.com/", "https://theorgchart.com/", "https://builtinlab.com/",
    "https://ziprecruiter.example-widget.com/",
])
def test_look_alike_employer_domains_are_not_rejected(url):
    assert not careers.excluded_corporate_lead(url)


@pytest.mark.parametrize("url", [
    CORP, CAREERS, "https://www.intuit.com/", "https://zip.com/careers", "https://www.rtx.com/",
    "https://careers.labcorp.com/", "https://cymbiotika.com/", "https://motionrecruitment.com/",
])
def test_legitimate_corporate_domains_are_still_candidates(url):
    assert not careers.excluded_corporate_lead(url)


@pytest.mark.parametrize("url", [
    "https://job-boards.greenhouse.io/examplewidget/jobs/1", "https://examplewidget.wd5.myworkdayjobs.com/en-US/x",
    "https://jobs.lever.co/examplewidget/abc", "https://examplewidget.applytojob.com/apply/AbC123xyZ9/x",
    "https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid=1",
])
def test_employer_controlled_ats_tenants_are_not_aggregators(url):
    assert not careers.excluded_corporate_lead(url)


def test_p9_does_not_reclassify_aggregators_for_discovery_or_source_handling():
    # Only ownership probing changes: the shared job-board registry, source
    # handling and retrieval policy are untouched for the new hosts.
    for domain in P9_AGGREGATORS:
        if domain == "builtinla.com":
            continue   # a Built In city site: third-party since December 24, 2026 (job_domains)
        url = f"https://www.{domain}/jobs/data-engineer-1"
        assert not is_third_party_url(url) and not resolver.is_aggregator_domain(url)
        assert blocked_destination(url) is None
    wttj = job(source="welcometothejungle", apply_url="https://www.welcometothejungle.com/en/companies/x/jobs/y")
    assert not resolver.is_aggregator_job(wttj)


# --------------------------------------------------- employer chain probing
def test_vaia_lead_is_skipped_without_a_request_and_legitimate_chain_is_preserved():
    site = Site({VAIA: aggregator_page(), **employer_pages()})
    record = job()
    with client_for(site) as client:
        candidates = careers.discover_employer_candidates(record, client, corporate_leads=[VAIA, CAREERS])
    assert "talents.vaia.com" not in site.hosts()
    assert [candidate.url for candidate in candidates] == [POST]
    assert candidates[0].employer_provenance["corporate_url"] == CORP
    events = skipped(record["employer_discovery_trace"])
    assert [(event["host"], event["url"]) for event in events] == [("talents.vaia.com", VAIA)]
    assert "known job aggregator" in events[0]["detail"]


def test_aggregator_leads_do_not_occupy_the_two_lead_slots():
    leads = [VAIA, "https://www.zippia.com/example-widget-careers-1447227",
             "https://remoterocketship.com/us/company/example-widget", CAREERS]
    site = Site(employer_pages())
    record = job()
    with client_for(site) as client:
        candidates = careers.discover_employer_candidates(record, client, corporate_leads=leads)
    assert site.aggregator_requests() == [] and [c.url for c in candidates] == [POST]
    assert {event["host"] for event in skipped(record["employer_discovery_trace"])} == {
        "talents.vaia.com", "www.zippia.com", "remoterocketship.com"}


def test_redirect_to_an_aggregator_cannot_establish_ownership():
    # The generated corporate root redirects to an aggregator page that even
    # claims the employer's brand: the redirect is not followed.
    site = Site({CORP: httpx.Response(301, headers={"location": VAIA}), VAIA: aggregator_page()})
    record = job()
    with client_for(site) as client:
        candidates = careers.discover_employer_candidates(record, client)
    assert VAIA not in site.requests
    assert candidates == [] or all(not c.employer_provenance for c in candidates)
    reasons = [event.get("reason") for event in record["employer_discovery_trace"]]
    assert "excluded_corporate_lead" in reasons and "corporate_brand_confirmed" not in reasons


def test_aggregator_cannot_be_admitted_or_scoped_as_employer_ownership():
    from src import employer_ownership_registry as registry
    from src.verified_posting_identity import employer_posting_host_in_scope
    evidence = dict(company="example widget", company_name="Example Widget", corporate_root=CORP,
                    root_source="generated", corporate_basis="A_jsonld", corporate_url=VAIA)
    assert registry.corporate_admission_reason(evidence) == "corporate_url_not_qualified"
    proof = dict(company="Example Widget", corporate_root=CORP, corporate_url=VAIA, root_source="generated")
    assert not employer_posting_host_in_scope("https://talents.vaia.com/jobs/data-engineer/12345", proof)


# ----------------------------------------------------- resolver integration
def resolve(record, pages, search_results):
    site = Site(pages)
    searches = []

    def search(job_record, client, provider=None):
        searches.append(job_record["record_key"])
        job_record["public_search_trace"] = {"organic_results": [{"url": url} for url in search_results]}
        return [OfficialJobCandidate(url, "Data Engineer", "search") for url in search_results
                if resolver.ats_type_for_url(url)]
    with client_for(site) as client, \
            patch.object(resolver, "search_candidates", side_effect=search), \
            patch.object(resolver, "discover_ats_candidates", return_value=[]), \
            patch.object(careers, "corporate_roots", return_value=[]), \
            patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
        result = resolver.resolve_official_job(record, client)
    return result, site, searches


def test_search_aggregator_hits_are_skipped_with_one_search_and_no_extra_requests():
    from src.actionability import recorded_exclusion
    record = job()
    hits = [VAIA, "https://www.zippia.com/example-widget-careers-1447227",
            "https://www.clearancejobs.com/q-data-engineer"]
    result, site, searches = resolve(record, {VAIA: aggregator_page()}, hits)
    assert site.aggregator_requests() == []
    assert searches == ["p9"]                                   # exactly one search; nothing added
    assert result.status != resolver.OFFICIAL_FOUND_VERIFIED and not result.employer_provenance
    assert {event["host"] for event in skipped(record["employer_discovery_trace"])} == {
        "talents.vaia.com", "www.zippia.com", "www.clearancejobs.com"}
    # A skipped probe concludes nothing about the job.
    assert not any(key.startswith("actionability") for key in record) and recorded_exclusion(record) == ""
    assert result.status in {resolver.OFFICIAL_NOT_FOUND, resolver.OFFICIAL_SEARCH_DEFERRED,
                             resolver.OFFICIAL_INSUFFICIENT_IDENTITY}


def test_search_results_still_yield_ats_postings_alongside_skipped_aggregators():
    gh_post = "https://job-boards.greenhouse.io/examplewidget/jobs/4545"
    record = job()
    result, site, searches = resolve(record, {gh_post: posting_page()}, [VAIA, gh_post])
    assert gh_post in site.requests and site.aggregator_requests() == []
    assert searches == ["p9"]
    assert result.status in {resolver.OFFICIAL_MATCHED_UNVERIFIED, resolver.OFFICIAL_FOUND_VERIFIED,
                             resolver.OFFICIAL_NOT_FOUND}
    # ATS-hosted without attested ownership: never verified via an aggregator.
    assert result.status != resolver.OFFICIAL_FOUND_VERIFIED


def test_legitimate_search_lead_still_runs_the_corporate_chain():
    record = job()
    result, site, _ = resolve(record, employer_pages(), [VAIA, CORP])
    assert CORP in site.requests and site.aggregator_requests() == []
    assert result.status == resolver.OFFICIAL_FOUND_VERIFIED
    assert result.employer_provenance["corporate_url"] == CORP


# ---------------------------------------- aggregator retrieval is unchanged
@pytest.mark.parametrize("url", [VAIA, "https://www.welcometothejungle.com/en/companies/x/jobs/data-engineer"])
def test_aggregator_posting_description_retrieval_is_still_permitted(url):
    site = Site({url: f"<html><body><h1>Data Engineer</h1><p>{DESCRIPTION}</p></body></html>"})
    with client_for(site) as client:
        result = fetch_job_description(url, client)
    assert site.requests == [url] and result.status != "policy_skipped"
