"""P10: description recovery and direct application destinations.

All fixtures are SYNTHETIC and offline (httpx.MockTransport; search, AI and
browser rendering are patched out). They reproduce the shapes recorded in the
saved run evidence for ARKATECHTURE-001, GREENHOUSE-ID-001 / OURA-003,
VARITE-001, MOUNTAINPARK-001, SAMSARA-001, INTELLITECH-001, TUBAGROUP-001 and
REMOTEHUNTER-001; they are not captures of the live pages and say nothing
about whether any posting is currently active. No time-sensitive freshness
rule is evaluated here.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from src import enrich_jobs
from src.enrichment import employer_careers as careers
from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats import ATS_DISCOVERY_CACHE
from src.enrichment.ats.base import OfficialJobCandidate
from src.enrichment.job_description import extract_job_description_from_html, fetch_job_description
from src.enrichment.job_identity import validate_job_identity
from src.enrichment.official_job_resolver import (
    OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED, OfficialJobResolutionResult,
)
from src.enrichment.retrieval_policy import classify_blocked_destination
from src.ui.job_links import LOGIN_REQUIRED_LABEL, public_job_navigation_url, select_job_open_target
from src.verified_posting_identity import (
    fetched_posting_identifier_conflict, normalize_official_url, posting_urls_equivalent, route_fragment,
    verified_posting_key_from_url,
)

COMPANY = "Acme Analytics"
TITLE = "Analytics Engineer"
BODY = " ".join(
    "Responsibilities include building dbt models, owning warehouse data quality, partnering with "
    "analysts and maintaining reliable SQL pipelines. Requirements include Python, SQL and Snowflake."
    for _ in range(12))
BOARD = "acmeboard"            # tenant slug unlike any name-derived guess
BOARD_URL = f"https://job-boards.greenhouse.io/{BOARD}"
BOARD_API = f"https://boards-api.greenhouse.io/v1/boards/{BOARD}/jobs?content=true"
POST = f"{BOARD_URL}/jobs/%s"


@pytest.fixture(autouse=True)
def clean_caches():
    careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    yield
    careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()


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
        if isinstance(body, (dict, list)):
            return httpx.Response(200, json=body, request=request)
        return httpx.Response(200 if body is not None else 404, text=body or "",
                              headers={"content-type": "text/html"}, request=request)

    def hosts(self):
        return {httpx.URL(url).host for url in self.requests}


def client_for(site):
    return httpx.Client(transport=httpx.MockTransport(site), follow_redirects=True)


def job(**extra):
    return {"record_key": "p10", "source": "linkedin", "title": TITLE, "company_name": COMPANY,
            "location": "Remote USA", **extra}


def root():
    return careers.corporate_roots(COMPANY)[0]


def posting_page(title=TITLE, company=COMPANY, *, country="United States", identifier=None):
    node = {"@context": "https://schema.org", "@type": "JobPosting", "title": title,
            "hiringOrganization": {"@type": "Organization", "name": company},
            "jobLocationType": "TELECOMMUTE",
            "applicantLocationRequirements": {"@type": "Country", "name": country},
            "description": f"<p>{BODY}</p>"}
    if identifier:
        node["identifier"] = {"@type": "PropertyValue", "value": identifier}
    return f"<html><head><script type='application/ld+json'>{json.dumps(node)}</script></head></html>"


def board_api(*jobs):
    return {"jobs": [{"id": job_id, "title": title, "absolute_url": POST % job_id,
                      "location": {"name": location}} for job_id, title, location in jobs]}


def employer_site(company_links, *, organization=None):
    """A corporate root WITHOUT organization metadata whose /company page links careers."""
    head = (f"<script type='application/ld+json'>{json.dumps(organization)}</script>"
            if organization else "")
    return {
        root(): f"<html><head>{head}</head><body><a href='/company'>Company</a></body></html>",
        root() + "company": f"<html><body>{company_links}</body></html>",
    }


def run_direct(record, pages):
    site = Site(pages)
    with client_for(site) as client, \
            patch.object(resolver, "search_candidates", side_effect=AssertionError("no paid search")), \
            patch.object(resolver, "discover_ats_candidates", return_value=[]), \
            patch.object(resolver, "fetch_dynamic_job_description", return_value=None), \
            patch("src.employer_ownership_registry.record_admission") as admission:
        result = resolver.resolve_official_job(record, client, stages=(resolver.DIRECT_STAGE,))
    return result, site, admission


def reasons(record):
    return [event.get("reason") for event in record.get("employer_discovery_trace", [])]


# ------------------------------- B. missing organization metadata -> untrusted ATS lead
def test_missing_organization_metadata_keeps_published_ats_link_as_untrusted_lead():
    pages = {**employer_site(f"<a href='{BOARD_URL}'>Careers</a>"),
             BOARD_API: board_api((111, TITLE, "Remote - US"), (777, "Office Manager", "Remote - US")),
             POST % 111: posting_page()}
    record = job()
    result, site, admission = run_direct(record, pages)
    trace = record["employer_discovery_trace"]
    found = [e for e in trace if e.get("reason") == careers.UNTRUSTED_ATS_LEAD_FOUND]
    assert [(e["url"], e["provider"]) for e in found] == [(BOARD_URL, "greenhouse")]
    assert "not ownership evidence" in found[0]["detail"]
    # Untrusted discovery, honest outcome: matched at most, never verified or owned.
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED and result.status != OFFICIAL_FOUND_VERIFIED
    assert result.official_job_url is None and not result.employer_provenance
    assert result.description_result.final_url == POST % 111
    assert "corporate_brand_confirmed" not in reasons(record)
    assert "published_careers_link_found" not in reasons(record)
    assert careers.CAREERS_CACHE == {} and not admission.called
    # Bounded: root, its organization page, one tenant inventory, one posting.
    assert site.requests == [root(), root() + "company", BOARD_API, POST % 111]


def test_untrusted_lead_selects_the_requisition_matching_title_and_country():
    # Different jobs from the same employer; same title in a different country.
    pages = {**employer_site(f"<a href='{BOARD_URL}'>Join our team</a>"),
             BOARD_API: board_api((111, TITLE, "Remote - US"), (222, TITLE, "Remote - Canada"),
                                  (333, "Data Platform Engineer", "Remote - US")),
             POST % 111: posting_page(), POST % 222: posting_page(country="Canada"),
             POST % 333: posting_page("Data Platform Engineer")}
    record = job()
    result, _, _ = run_direct(record, pages)
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED
    assert result.description_result.final_url == POST % 111
    trace = {entry["url"]: entry for entry in record.get("candidate_validation_trace", [])}
    if POST % 222 in trace:
        assert not trace[POST % 222]["accepted"] and "location" in trace[POST % 222]["reason"]


def test_untrusted_lead_never_overrides_the_ats_reported_company_rule():
    pages = {**employer_site(f"<a href='{BOARD_URL}'>Careers</a>"),
             BOARD_API: board_api((111, TITLE, "Remote - US")),
             POST % 111: posting_page(company="Acme Holdings Group")}
    record = job()
    result, _, _ = run_direct(record, pages)
    assert result is None or result.status not in (OFFICIAL_MATCHED_UNVERIFIED, OFFICIAL_FOUND_VERIFIED)


def test_hosted_tenant_lead_is_recorded_but_not_pursued():
    # ARKATECHTURE-001 shape: /company page "Careers" -> <tenant>.pinpointhq.com,
    # no Organization JSON-LD. P1c-1 requires an attested chain for hosted tenants.
    pinpoint = "https://acmeanalytics.pinpointhq.com/"
    record = job()
    result, site, _ = run_direct(record, employer_site(f"<a href='{pinpoint}'>Careers</a>"))
    assert "acmeanalytics.pinpointhq.com" not in site.hosts()
    assert result is None
    trace = record["employer_discovery_trace"]
    assert any(e.get("reason") == careers.UNTRUSTED_ATS_LEAD_FOUND and e["provider"] == "pinpoint" for e in trace)
    skipped = [e for e in trace if e.get("reason") == careers.UNTRUSTED_ATS_LEAD_NOT_PURSUED]
    assert skipped and "attested ownership chain" in skipped[0]["detail"]


def test_two_published_tenants_are_each_read_and_more_are_not():
    # Shield AI publishes a Lever and an Ashby board (user decision, December 24, 2026).
    links = (f"<a href='{BOARD_URL}'>Careers</a>"
             "<a href='https://jobs.lever.co/othertenant'>Open positions</a>")
    record = job()
    result, site, _ = run_direct(record, {**employer_site(links), BOARD_API: board_api((111, TITLE, "Remote - US")),
                                          POST % 111: posting_page()})
    assert {"boards-api.greenhouse.io", "api.lever.co"} <= set(site.hosts())
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED and not result.employer_provenance
    record = job()
    more = links + "<a href='https://jobs.ashbyhq.com/thirdtenant'>Jobs</a>"
    result, site, _ = run_direct(record, employer_site(more))
    assert {"boards-api.greenhouse.io", "api.lever.co", "api.ashbyhq.com"}.isdisjoint(site.hosts())
    assert careers.UNTRUSTED_ATS_LEADS_CONFLICTING in reasons(record) and result is None


@pytest.mark.parametrize("link", [
    "<a href='https://job-boards.greenhouse.io/othercorp'>Read the customer story</a>",   # unrelated
    "<a href='https://jobs.lever.co/adnetwork'>Sponsored</a>",                            # advertisement
    "<a href='https://www.linkedin.com/company/acme/jobs'>Jobs</a>",                       # aggregator
    "<a href='https://app.careerplug.com/jobs/3455132/apps/new'>Careers</a>",             # protected form
    "<a href='https://acme.example-ats.com/users/sign_in'>Careers</a>",                   # sign-in
    "<a href='https://www.acmeanalytics.com/careers'>Careers</a>",                        # not an ATS tenant
])
def test_unrelated_protected_or_non_ats_links_never_become_leads(link):
    record = job()
    _, site, _ = run_direct(record, employer_site(link))
    assert careers.UNTRUSTED_ATS_LEAD_FOUND not in reasons(record)
    assert site.requests == [root(), root() + "company"]


def test_contradicting_organization_metadata_yields_no_leads():
    other = {"@type": "Organization", "name": "Unrelated Holdings", "url": root()}
    record = job()
    _, site, _ = run_direct(record, employer_site(f"<a href='{BOARD_URL}'>Careers</a>", organization=other))
    assert careers.UNTRUSTED_ATS_LEAD_FOUND not in reasons(record)
    assert "boards-api.greenhouse.io" not in site.hosts()


def test_confirmed_employer_chain_is_unchanged_and_creates_no_untrusted_lead():
    organization = {"@type": "Organization", "name": COMPANY, "url": root()}
    pages = {root(): (f"<script type='application/ld+json'>{json.dumps(organization)}</script>"
                      f"<a href='{BOARD_URL}'>Careers</a>"),
             BOARD_URL: f"<title>Jobs at {COMPANY}</title><a href='{POST % 111}'>{TITLE}</a>",
             POST % 111: posting_page()}
    record = job()
    result, _, _ = run_direct(record, pages)
    assert "published_careers_link_found" in reasons(record)
    assert careers.UNTRUSTED_ATS_LEAD_FOUND not in reasons(record)
    assert result.status in (OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED)
    assert result.employer_provenance and result.employer_provenance["corporate_url"] == root()


def test_untrusted_lead_on_a_search_lead_page_adds_no_paid_search():
    lead = "https://www.acme-analytics-group.com/"
    pages = {lead: f"<html><body><a href='{BOARD_URL}'>Careers</a></body></html>",
             BOARD_API: board_api((111, TITLE, "Remote - US")), POST % 111: posting_page()}
    site, searches = Site(pages), []

    def search(record, client, provider=None):
        searches.append(record["record_key"])
        record["public_search_trace"] = {"organic_results": [{"url": lead}]}
        return []
    record = job()
    with client_for(site) as client, \
            patch.object(resolver, "search_candidates", side_effect=search), \
            patch.object(resolver, "discover_ats_candidates", return_value=[]), \
            patch.object(careers, "corporate_roots", return_value=[]), \
            patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
        result = resolver.resolve_official_job(record, client)
    assert searches == ["p10"]                                  # the existing single search only
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED and not result.employer_provenance
    assert site.requests.count(BOARD_API) == 1


def test_a_lead_is_pursued_at_most_once_per_job():
    pages = {BOARD_API: board_api((111, TITLE, "Remote - US"))}
    record = job()
    careers.record_untrusted_ats_leads(record, [(f"<a href='{BOARD_URL}'>Careers</a>", root())])
    careers.record_untrusted_ats_leads(record, [(f"<a href='{BOARD_URL}/jobs/111'>Jobs</a>", root())])
    assert len(record["untrusted_ats_leads"]) == 1                 # one entry per tenant
    site = Site(pages)
    with client_for(site) as client:
        first = careers.untrusted_ats_candidates(record, client)
        second = careers.untrusted_ats_candidates(record, client)
    assert [c.url for c in first] == [POST % 111] and second == []
    assert site.requests == [BOARD_API]
    assert all(c.source == "greenhouse" and not c.employer_provenance for c in first)


# ------------------------------- D. GREENHOUSE-ID-001 / OURA-003 posting identity
OURA = "https://job-boards.greenhouse.io/oura/jobs/%s"


def resolve_candidates(record, pages):
    site = Site(pages)
    candidates = [OfficialJobCandidate(url, record["title"], "greenhouse") for url in pages]
    with client_for(site) as client, patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
        result = resolver.resolve_from_candidates(record, client, candidates, "search")
    return result, {entry["url"]: entry for entry in record.get("candidate_validation_trace", [])}


def oura_job(**extra):
    # SYNTHETIC reconstruction of OURA-003 from the Dec 15 run diagnostics.
    return {"record_key": "p10-oura", "source": "glassdoor", "title": "Senior Data Engineer, Marketing",
            "company_name": "Oura", "location": "Remote", **extra}


def test_greenhouse_url_and_structured_posting_id_conflict_is_rejected():
    url = OURA % 4545932009
    record = oura_job()
    result, trace = resolve_candidates(record, {url: posting_page(
        "Senior Data Engineer, Marketing", "ŌURA", identifier="4547314009")})
    assert result.status not in (OFFICIAL_MATCHED_UNVERIFIED, OFFICIAL_FOUND_VERIFIED)
    assert result.official_job_url is None and result.description_result is None
    assert trace[url]["reason"].startswith("conflicting fetched posting identity")
    assert result.official_url_validation_reason.startswith("conflicting fetched posting identity")


@pytest.mark.parametrize("identifier", [None, "4545932009", "REQ-4547314009"])
def test_consistent_or_other_namespace_identifiers_are_not_conflicts(identifier):
    url = OURA % 4545932009
    record = oura_job()
    result, _ = resolve_candidates(record, {url: posting_page(
        "Senior Data Engineer, Marketing", "ŌURA", identifier=identifier)})
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED and result.official_job_url is None


def test_oura_marketing_is_not_confused_with_supply_chain():
    record = oura_job()
    result, trace = resolve_candidates(record, {
        OURA % 4545932009: posting_page("Senior Data Engineer, Marketing", "ŌURA"),
        OURA % 4547314009: posting_page("Senior Data Engineer – Supply Chain", "ŌURA")})
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED          # P6 preserved
    assert result.description_result.final_url == OURA % 4545932009
    assert result.official_job_url is None and not result.employer_provenance


def test_known_requisition_conflict_is_still_rejected():
    url = OURA % 4545932009
    record = oura_job(original_requisition_id="4547314009")
    result, trace = resolve_candidates(record, {url: posting_page(
        "Senior Data Engineer, Marketing", "ŌURA", identifier="4545932009")})
    assert result.status != OFFICIAL_MATCHED_UNVERIFIED
    assert trace[url]["reason"] == "explicit employer requisition conflict"


def test_matched_save_boundary_refuses_a_conflicting_fetched_posting_id():
    url = OURA % 4545932009
    fetched = extract_job_description_from_html(url, url, 200, posting_page(
        "Senior Data Engineer, Marketing", "ŌURA", identifier="4547314009"))
    assert fetched_posting_identifier_conflict(url, fetched)
    validation = validate_job_identity("Senior Data Engineer, Marketing", "Oura", fetched.resolved_title,
                                       fetched.resolved_company, "Remote", fetched.resolved_location,
                                       fetched.resolved_location_source)
    resolution = OfficialJobResolutionResult(
        status=OFFICIAL_MATCHED_UNVERIFIED, official_job_url=None, official_url_source="search",
        official_url_resolved_at=resolver.now_utc(), official_url_confidence=validation.confidence,
        official_url_validation_reason=validation.reason, resolved_title=fetched.resolved_title,
        resolved_company=fetched.resolved_company, resolved_location=fetched.resolved_location,
        description_result=fetched, identity_validation=validation)
    with pytest.raises(ValueError, match="specific ATS-hosted posting URL"):
        enrich_jobs._validate_matched_posting_for_save(oura_job(), fetched, validation, resolution)


def test_greenhouse_api_detail_for_the_same_posting_is_never_a_conflict():
    from types import SimpleNamespace
    api = "https://boards-api.greenhouse.io/v1/boards/oura/jobs/4545932009"
    same = SimpleNamespace(resolved_job_id="4545932009", resolved_job_id_source="greenhouse_job_board_api")
    assert not fetched_posting_identifier_conflict(api, same)
    assert not fetched_posting_identifier_conflict("https://careers.example.com/job/1", same)


# ------------------------------- essential application URL parameters
JOBDIVA = ("https://www1.jobdiva.com/portal/?a=m4jdnwub6a49bu43qyf2l3u5qv7gl809d9ira4ui0y6zbtz4fv16extz4r7z60sn"
           "&jr_id=6b1ad48e33da2cbc90ec32a2#/jobs/29735887")
UKG = "https://prd01-hcm01.prd.mykronos.com/ta/6095243.careers?ShowJob=2134710611"
SAMSARA = ("https://www.samsara.com/company/careers/roles/7922530"
           "?gh_jid=7922530&jr_id=6a51b0c0bf63b66c7997af84")


def test_jobdiva_tenant_and_fragment_route_identify_the_posting():
    other = JOBDIVA.replace("#/jobs/29735887", "#/jobs/11111111")
    assert route_fragment(JOBDIVA) == "/jobs/29735887" and route_fragment("https://x.example/j/1#apply") == ""
    assert posting_urls_equivalent(JOBDIVA, JOBDIVA)
    assert not posting_urls_equivalent(JOBDIVA, other)          # different jobs, same tenant
    assert not posting_urls_equivalent(JOBDIVA, JOBDIVA.split("#")[0])
    from src.actionability import _same_activity_posting
    assert _same_activity_posting(JOBDIVA, "", JOBDIVA) and not _same_activity_posting(JOBDIVA, "", other)


@pytest.mark.parametrize("url", [JOBDIVA, UKG, SAMSARA])
def test_user_navigation_keeps_essential_parameters_and_fragments(url):
    assert public_job_navigation_url(url) == url
    target = select_job_open_target({"source": "company", "apply_url": url, "official_job_url": None,
                                     "official_url_status": None, "title": TITLE, "company_name": COMPANY})
    assert target.url == url
    assert "verified" not in target.label.lower().replace("not verified", "").replace("unverified", "")


def test_ukg_showjob_parameter_is_identity_bearing():
    other = UKG.replace("2134710611", "999")
    assert normalize_official_url(UKG) == UKG
    assert verified_posting_key_from_url(UKG) != verified_posting_key_from_url(other)
    assert not posting_urls_equivalent(UKG, other)


# ------------------------------- manual application destinations vs automated retrieval
def test_application_form_is_stored_but_never_offered_and_automated_retrieval_still_refused():
    form = "https://app.careerplug.com/jobs/3455132/apps/new?loc=en"
    target = select_job_open_target({"source": "ziprecruiter_email_direct", "apply_url": form,
                                     "official_job_url": None, "official_url_status": None,
                                     "title": "Senior Data Engineer", "company_name": "IntelliTech LLC"})
    # R-01 (PROJECT_CONTROL section 2): protected application destinations are not Apply links.
    assert target.url is None and "application form" in target.note
    assert public_job_navigation_url(form) == form
    assert classify_blocked_destination(form)[1] == "application_form"
    site = Site({form: "<html>application form</html>"})
    with client_for(site) as client:
        from src.enrichment.retrieval_policy import protect_http_client
        result = fetch_job_description(form, protect_http_client(client))
    assert site.requests == [] and result.status == "policy_skipped"


def test_careerplug_detail_redirect_to_the_form_is_refused_before_the_form_is_requested():
    detail = "https://intellitech-llc.careerplug.com/jobs/3455132"
    site = Site({detail: httpx.Response(302, headers={"location": "/jobs/3455132/apps/new"})})
    with client_for(site) as client:
        from src.enrichment.retrieval_policy import protect_http_client
        result = fetch_job_description(detail, protect_http_client(client))
    assert site.requests == [detail] and result.status == "policy_skipped" and result.word_count == 0


def test_remotehunter_apply_with_ai_is_not_a_protected_form_by_path_alone():
    url = "https://www.remotehunter.com/apply-with-ai/17d901a3-7023-442d-a12b-514b7ea64d29"
    assert classify_blocked_destination(url) is None


# ------------------------------- third-party login destination
CLEARANCE = "https://www.clearancejobs.com/jobs/9324013/business-data-analyst"


@pytest.mark.parametrize("record", [
    {"source": "company", "apply_url": CLEARANCE, "official_job_url": None, "official_url_status": None},
    # Even a legacy stored status cannot make a sign-in-gated board a verified employer posting.
    {"source": "company", "apply_url": None, "official_job_url": CLEARANCE, "official_url_status": "FOUND_VERIFIED",
     "verified_posting_key": "official-url:" + CLEARANCE},
])
def test_third_party_login_destination_is_labelled_honestly(record):
    target = select_job_open_target({"title": "Business Data Analyst", "company_name": "Tuba Group", **record})
    assert target.url == CLEARANCE and target.label == LOGIN_REQUIRED_LABEL
    assert "sign" in target.note and "Not a verified employer posting" in target.note


def test_existing_matched_posting_presentation_is_unchanged():
    target = select_job_open_target({
        "source": "bebee", "apply_url": "https://bebee.com/jobs/x", "official_job_url": None,
        "official_url_status": OFFICIAL_MATCHED_UNVERIFIED,
        "resolved_candidate_url": "https://job-boards.greenhouse.io/industrialelectricmanufacturing/jobs/4526002009",
        "enrichment_status": "enriched", "identity_confidence": 1.0, "title": TITLE, "company_name": "IEM"})
    assert target.label == "Open matched posting (not verified)"
    assert target.url.endswith("/jobs/4526002009")


# ------------------------------- revision 1: Greenhouse regional routing
from src.enrichment.ats import greenhouse as greenhouse_ats   # noqa: E402

EU_BOARD_URL = f"https://job-boards.eu.greenhouse.io/{BOARD}"
EU_BOARD_API = f"https://boards-api.eu.greenhouse.io/v1/boards/{BOARD}/jobs?content=true"
EU_POST = f"{EU_BOARD_URL}/jobs/%s"


def eu_api(*jobs, absolute=None):
    # absolute_url omitted by default, so the parser must synthesize the posting URL.
    return {"jobs": [dict({"id": job_id, "title": title, "location": {"name": location}},
                          **({"absolute_url": absolute % job_id} if absolute else {}))
                     for job_id, title, location in jobs]}


def test_regional_greenhouse_urls_are_constructed_in_the_board_region():
    assert greenhouse_ats.greenhouse_board_api_url(BOARD) == BOARD_API
    assert greenhouse_ats.greenhouse_board_api_url(BOARD, "eu") == EU_BOARD_API
    assert greenhouse_ats.greenhouse_board_api_url(BOARD, "") is None
    assert greenhouse_ats.greenhouse_posting_url(BOARD, "111") == POST % 111            # default unchanged
    assert greenhouse_ats.greenhouse_posting_url(BOARD, "111", "eu") == EU_POST % 111
    eu = greenhouse_ats.parse_greenhouse_jobs(eu_api((111, TITLE, "Berlin")), BOARD, COMPANY, "eu")
    std = greenhouse_ats.parse_greenhouse_jobs(eu_api((111, TITLE, "Remote")), BOARD, COMPANY)
    assert [c.url for c in eu] == [EU_POST % 111] and [c.url for c in std] == [POST % 111]


def test_standard_board_uses_the_standard_endpoint_only():
    pages = {**employer_site(f"<a href='{BOARD_URL}'>Careers</a>"),
             BOARD_API: board_api((111, TITLE, "Remote - US")), POST % 111: posting_page()}
    record = job()
    result, site, admission = run_direct(record, pages)
    assert BOARD_API in site.requests and "boards-api.eu.greenhouse.io" not in site.hosts()
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED and result.description_result.final_url == POST % 111
    assert record["untrusted_ats_leads"][0]["region"] == "standard"


def test_eu_board_uses_the_eu_endpoint_and_keeps_eu_posting_urls():
    pages = {**employer_site(f"<a href='{EU_BOARD_URL}'>Careers</a>"),
             EU_BOARD_API: eu_api((111, TITLE, "Remote - US")), EU_POST % 111: posting_page()}
    record = job()
    result, site, admission = run_direct(record, pages)
    assert EU_BOARD_API in site.requests
    assert "boards-api.greenhouse.io" not in site.hosts() and "job-boards.greenhouse.io" not in site.hosts()
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED and result.status != OFFICIAL_FOUND_VERIFIED
    assert result.description_result.final_url == EU_POST % 111
    # No false ownership through the regional path either.
    assert result.official_job_url is None and not result.employer_provenance
    assert not admission.called and careers.CAREERS_CACHE == {}
    assert record["untrusted_ats_leads"][0]["region"] == "eu"


def test_identical_slugs_in_different_regions_are_distinct_tenants_and_not_pursued():
    links = f"<a href='{BOARD_URL}'>Careers</a><a href='{EU_BOARD_URL}'>Jobs (Europe)</a>"
    record = job()
    result, site, _ = run_direct(record, employer_site(links))
    assert {lead["region"] for lead in record["untrusted_ats_leads"]} == {"standard", "eu"}
    assert careers.UNTRUSTED_ATS_LEADS_CONFLICTING in reasons(record)
    assert {"boards-api.greenhouse.io", "boards-api.eu.greenhouse.io"}.isdisjoint(site.hosts())
    assert result is None


def test_candidate_from_the_other_region_is_dropped():
    # The EU inventory returns one posting whose absolute_url points at the
    # standard region (same slug): a different tenant, never pursued.
    payload = eu_api((111, TITLE, "Remote - US"), absolute=POST)
    payload["jobs"] += eu_api((222, TITLE, "Remote - US"))["jobs"]
    record = job()
    careers.record_untrusted_ats_leads(record, [(f"<a href='{EU_BOARD_URL}'>Careers</a>", root())])
    site = Site({EU_BOARD_API: payload})
    with client_for(site) as client:
        found = careers.untrusted_ats_candidates(record, client)
    assert [c.url for c in found] == [EU_POST % 222]
    assert site.requests == [EU_BOARD_API]


def test_fetch_that_leaves_the_published_region_is_rejected():
    pages = {**employer_site(f"<a href='{EU_BOARD_URL}'>Careers</a>"),
             EU_BOARD_API: eu_api((111, TITLE, "Remote - US")),
             EU_POST % 111: httpx.Response(302, headers={"location": POST % 111}),
             POST % 111: posting_page()}
    record = job()
    result, _, _ = run_direct(record, pages)
    assert result is None or result.status not in (OFFICIAL_MATCHED_UNVERIFIED, OFFICIAL_FOUND_VERIFIED)
    trace = {entry["url"]: entry for entry in record.get("candidate_validation_trace", [])}
    assert trace[EU_POST % 111]["reason"] == "fetched posting left the published Greenhouse region"


def test_unsupported_greenhouse_region_is_recorded_not_pursued():
    unknown = f"https://boards.uk.greenhouse.io/{BOARD}"
    record = job()
    result, site, _ = run_direct(record, employer_site(f"<a href='{unknown}'>Careers</a>"))
    assert record["untrusted_ats_leads"][0]["region"] is None
    skipped = [e for e in record["employer_discovery_trace"] if e.get("reason") == careers.UNTRUSTED_ATS_LEAD_NOT_PURSUED]
    assert skipped and skipped[0]["detail"] == "Greenhouse region not supported"
    assert not any("greenhouse.io" in host for host in site.hosts()) and result is None


def test_region_check_does_not_touch_other_greenhouse_routes():
    # A search/ATS-route candidate (no untrusted lead) keeps existing behaviour.
    assert not careers.untrusted_lead_region_conflict(job(), POST % 111, EU_POST % 111)
