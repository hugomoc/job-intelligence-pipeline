"""CareerPlug and careers-page.com (Manatal) job boards (user request, December 24, 2026).

Softthink Solutions, Data Engineer, showed only the JobRight link: the last run opened its
CareerPlug job list and dropped it. 24-MAG, "Remote | Data Engineer — $140,000–$180,000/year":
search found an old 24-mag.careers-page.com address (404) and nothing looked for the current
posting. The pages below are cut-down copies of the real ones, read once on December 24.
"""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats.base import OfficialJobCandidate
from src.enrichment.official_job_resolver import (
    OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED, resolve_official_job,
)

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "more_job_boards"
CP_HOST = "softthink-solutions-inc.careerplug.com"
CP_LIST = f"https://{CP_HOST}/jobs"
CP_POST = f"https://{CP_HOST}/jobs/3742579"
MAG_POST = "https://www.careers-page.com/24-mag/job/8XR43RY3"
MAG_API = "https://www.careers-page.com/api/v1.0/c/24-mag/jobs/"
MAG_OLD = "https://24-mag.careers-page.com/jobs"


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


class Web:
    """Mocked HTTP: CareerPlug postings redirect to the application form, as on the real site."""

    def __init__(self, careerplug=True, manatal=True, other=None):
        self.sent = []
        self.careerplug, self.manatal, self.other = careerplug, manatal, dict(other or {})

    def __call__(self, request):
        url = str(request.url)
        self.sent.append(url)
        parts = urlsplit(url)
        if url in self.other:
            return httpx.Response(200, text=self.other[url], headers={"content-type": "text/html"}, request=request)
        if self.careerplug and parts.hostname == CP_HOST:
            if parts.path == "/jobs":
                return httpx.Response(200, text=fixture("careerplug_softthink_jobs.html"),
                                      headers={"content-type": "text/html"}, request=request)
            if parts.path.startswith("/jobs/") and not parts.path.endswith("/apps/new"):
                return httpx.Response(302, headers={"location": url + "/apps/new"}, request=request)
        if self.manatal and url.startswith(MAG_API):
            page = parse_qs(parts.query).get("page", ["1"])[0]
            return httpx.Response(200, json=json.loads(fixture(f"careers_page_24_mag_page{page}.json")), request=request)
        if self.manatal and url == MAG_POST:
            return httpx.Response(200, text=fixture("careers_page_24_mag_posting.html"),
                                  headers={"content-type": "text/html"}, request=request)
        return httpx.Response(404, request=request)


def resolve(job, web, search_urls=()):
    from src.enrichment import employer_careers
    from src.enrichment.ats import ATS_DISCOVERY_CACHE
    employer_careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()

    def fake_search(searched, _client, provider=None):
        return [OfficialJobCandidate(url, "x", resolver.ats_type_for_url(url) or "search") for url in search_urls]

    with httpx.Client(transport=httpx.MockTransport(web), follow_redirects=True) as client, \
            patch.object(resolver, "search_candidates", side_effect=fake_search), \
            patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
        return resolve_official_job(job, client)


def softthink(**fields):
    return {"record_key": "st", "source": "jobright", "title": "Data Engineer", "company_name": "Softthink Solutions",
            "location": "Newport News, VA", "apply_url": "https://jobright.ai/jobs/info/6b259aff8c05d77f41266646",
            **fields}


def mag(**fields):
    return {"record_key": "mag", "source": "jobright", "title": "Remote | Data Engineer — $140,000–$180,000/year",
            "company_name": "24-MAG", "location": "Remote",
            "apply_url": "https://jobright.ai/jobs/info/6b2806f5095adb918528d082", **fields}


def assert_no_form(web):
    on_boards = [url for url in web.sent if "careerplug.com" in url or "careers-page.com" in url]
    assert not [url for url in on_boards if "/apps/" in url or url.endswith("/apply") or url.endswith("/refer")]


@pytest.fixture
def no_name_guess(monkeypatch):
    """The board's name cannot be guessed from the company name: only search leads to it."""
    from src.enrichment.ats import manatal
    monkeypatch.setattr(manatal, "MAX_SLUG_GUESSES", 0)


# --- Softthink Solutions on CareerPlug ----------------------------------------------------------

def test_softthink_posting_found_by_search_is_read_from_the_company_job_list():
    web = Web()
    result = resolve(softthink(), web, search_urls=[CP_POST])
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED, result.official_url_validation_reason
    assert result.description_result.final_url == CP_POST
    assert "data pipelines" in result.description_result.description
    assert result.resolved_location == "Newport News, VA, US"
    assert CP_LIST in web.sent and CP_POST not in web.sent    # the posting address only leads to the form
    assert_no_form(web)


def test_softthink_gone_posting_leads_to_the_right_one_on_the_same_list():
    web = Web()
    result = resolve(softthink(), web, search_urls=[f"https://{CP_HOST}/jobs/1111111"])
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED, result.official_url_validation_reason
    assert result.description_result.final_url == CP_POST
    assert web.sent.count(CP_LIST) == 1                      # the list is read once
    assert_no_form(web)


def test_a_company_with_a_similar_name_is_not_given_softthinks_posting():
    web = Web()
    job = softthink(company_name="Softthink Systems", record_key="other")
    result = resolve(job, web, search_urls=[CP_POST])
    assert result.status != OFFICIAL_MATCHED_UNVERIFIED and result.description_result is None
    assert_no_form(web)


def test_careerplug_board_guessed_from_the_name_works_and_stays_unverified():
    from src.enrichment.ats import careerplug
    web = Web()
    with httpx.Client(transport=httpx.MockTransport(web)) as client:
        found = careerplug.discover_tenant(softthink(), client, CP_HOST)
        posting = careerplug.fetch_posting(CP_POST, client)
        again = careerplug.fetch_posting(CP_POST, client)
    assert [candidate.url for candidate in found][:1] == [CP_POST]
    assert posting.status == "enriched" and posting.resolved_company == "Softthink Solutions Inc"
    assert posting.resolved_location_source == "jobposting_json_ld" and again.status == "enriched"
    assert web.sent == [CP_LIST]                              # read once, never the posting address


# --- 24-MAG on careers-page.com -------------------------------------------------------------------

def test_24mag_old_address_leads_to_the_current_posting(no_name_guess):
    web = Web()
    result = resolve(mag(), web, search_urls=[MAG_OLD])
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED, result.official_url_validation_reason
    assert result.description_result.final_url == MAG_POST
    assert MAG_OLD in web.sent                                # the old address answered 404
    listed = [url for url in web.sent if url.startswith(MAG_API)]
    assert len(listed) == 2 and all("search=Data%20Engineer" in url for url in listed)   # salary and "Remote |" ignored
    assert_no_form(web)


def test_24mag_current_posting_found_by_search_needs_no_list(no_name_guess):
    web = Web()
    result = resolve(mag(), web, search_urls=[MAG_POST])
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED, result.official_url_validation_reason
    assert not [url for url in web.sent if url.startswith(MAG_API)]
    assert_no_form(web)


def test_another_24mag_job_with_a_similar_title_is_not_matched(no_name_guess):
    web = Web()
    job = mag(title="Remote | Data Engineer (UK-Based) $130-$190/hour", record_key="uk")
    result = resolve(job, web, search_urls=[MAG_OLD])
    assert result.status != OFFICIAL_MATCHED_UNVERIFIED and result.description_result is None


def test_24mag_board_guessed_from_the_name_finds_the_posting_and_stays_unverified():
    web = Web()
    result = resolve(mag(), web)
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED, result.official_url_validation_reason
    assert result.official_job_url is None and result.description_result.final_url == MAG_POST
    assert_no_form(web)


def test_a_company_with_a_similar_name_is_not_given_24mags_posting():
    web = Web()
    result = resolve(mag(company_name="24-MAG Media Group", record_key="media"), web, search_urls=[MAG_POST])
    assert result.status != OFFICIAL_MATCHED_UNVERIFIED and result.description_result is None


def test_search_found_board_follows_the_guessed_board_rules():
    """A board found by search is not published: the posting needs a confirmed location."""
    web = Web()
    result = resolve(softthink(location="Seattle, WA"), web, search_urls=[CP_POST])
    assert result.status != OFFICIAL_MATCHED_UNVERIFIED and result.status != OFFICIAL_FOUND_VERIFIED


# --- the boards themselves ------------------------------------------------------------------------

def test_known_boards_and_posting_addresses():
    from src.enrichment.official_job_resolver import ats_type_for_url
    from src.run_summary import BOARD_NAMES
    from src.verified_posting_identity import recruitment_scope, verified_posting_key_from_url
    assert ats_type_for_url(CP_POST) == "careerplug" and ats_type_for_url(MAG_POST) == "manatal"
    assert verified_posting_key_from_url(CP_POST) == f"careerplug:{CP_HOST}:3742579"
    assert verified_posting_key_from_url(MAG_POST) == "manatal:24-mag:8XR43RY3"
    for form in (CP_POST + "/apps/new", MAG_POST + "/apply", MAG_POST + "/refer", CP_LIST,
                 "https://www.careers-page.com/24-mag"):
        assert verified_posting_key_from_url(form) == ""
    assert recruitment_scope(MAG_OLD) == recruitment_scope(MAG_POST) == ("manatal", "24-mag")
    assert recruitment_scope("https://other-co.careerplug.com/jobs/3742579") != recruitment_scope(CP_POST)
    assert BOARD_NAMES["careerplug"] == "CareerPlug" and BOARD_NAMES["manatal"] == "careers-page.com"


@pytest.mark.parametrize("title,expected", [
    ("Remote | Data Engineer — $140,000–$180,000/year", "Data Engineer"),
    ("Remote | Data Engineer - $140,000-$180,000/year", "Data Engineer"),
    ("Hybrid | Forward Deployed Engineer (TS/SCI) — $150,000–$250,000/year", "Forward Deployed Engineer (TS/SCI)"),
    ("Remote | AI Trainer (STEM & Coding) — $60–$120/hour equivalent", "AI Trainer (STEM & Coding)"),
    ("Remote | Data Engineer (UK-Based) $130-$190/hour", "Data Engineer (UK-Based)"),
    ("Senior Data Engineer", "Senior Data Engineer"),
])
def test_title_extras_are_ignored_when_matching(title, expected):
    from src.enrichment.job_identity import same_title_main_words, title_without_extras
    assert title_without_extras(title) == expected
    assert same_title_main_words(title, expected)


def test_application_forms_stay_refused():
    from src.enrichment.retrieval_policy import blocked_destination
    assert blocked_destination(CP_POST + "/apps/new") is not None


def test_a_careerplug_board_linked_from_the_employer_page_is_read():
    """The employer's page links to its CareerPlug jobs without organization data: an untrusted lead."""
    from src.enrichment.employer_careers import record_untrusted_ats_leads, untrusted_ats_candidates
    job = softthink()
    record_untrusted_ats_leads(job, [('<a href="https://softthink-solutions-inc.careerplug.com/jobs">Careers</a>',
                                      "https://softthink.com/")])
    web = Web()
    with httpx.Client(transport=httpx.MockTransport(web)) as client:
        found = untrusted_ats_candidates(job, client)
    assert [candidate.url for candidate in found][:1] == [CP_POST]
    assert web.sent == [CP_LIST]
