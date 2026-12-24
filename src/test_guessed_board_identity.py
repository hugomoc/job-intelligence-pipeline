"""Guessed job boards must not lend another company's posting (user decision, December 23, 2026).

VIA (Somerville) "Senior Data Analytics Engineer" was matched to greenhouse.io/via
"Analytics Engineer" in Tel Aviv, another company; Formlabs "Data Engineer" (Somerville,
MA) to "Quality Engineer" in Shenzhen. A board guessed from the company name needs the same
main title words and a confirmed location, unless the alert's own full description is nearly
the same. A US alert never matches a posting outside the US, on any board.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats.base import OfficialJobCandidate
from src.enrichment.job_description import JobDescriptionResult
from src.enrichment.job_identity import (
    location_confirmed, same_title_main_words, validate_job_identity,
)
from src.enrichment.official_job_resolver import (
    OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED, resolve_official_job, validate_candidate_result,
)

TEXT = ("Build dbt models, SQL pipelines and dashboards with product and finance partners. " * 20).strip()


# --- the user's two cases through the real resolver, adapters and fetch (mocked HTTP) ---------

def _posting(title, company, city, country=None, description=TEXT):
    address = {"addressLocality": city, **({"addressCountry": country} if country else {})}
    node = {"@context": "https://schema.org", "@type": "JobPosting", "title": title,
            "hiringOrganization": {"@type": "Organization", "name": company},
            "jobLocation": {"@type": "Place", "address": address}, "description": description}
    return f"<html><head><script type='application/ld+json'>{json.dumps(node)}</script></head></html>"


def _resolve(job, routes):
    from src.enrichment import employer_careers
    from src.enrichment.ats import ATS_DISCOVERY_CACHE
    employer_careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    requests, searches = [], []

    def handler(request):
        requests.append(str(request.url))
        body = routes.get(str(request.url))
        if body is None:
            return httpx.Response(404, request=request)
        if isinstance(body, str):
            return httpx.Response(200, text=body, headers={"content-type": "text/html"}, request=request)
        return httpx.Response(200, json=body, request=request)

    def fake_search(searched, _client, provider=None):
        searches.append(searched["record_key"])
        return []

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client, \
            patch.object(resolver, "search_candidates", side_effect=fake_search), \
            patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
        result = resolve_official_job(job, client)
    return result, requests, searches


def _greenhouse_board(slug, jobs):
    """The public list API of a guessed board, and each posting's page."""
    api = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    routes = {api: {"jobs": [dict(id=job_id, title=title, absolute_url=f"https://job-boards.greenhouse.io/{slug}/jobs/{job_id}",
                                  location={"name": city}) for job_id, title, city, _ in jobs]}}
    for job_id, title, city, html in jobs:
        routes[f"https://job-boards.greenhouse.io/{slug}/jobs/{job_id}"] = html
    return routes


VIA_POST = "https://job-boards.greenhouse.io/via/jobs/8986373002"
FORMLABS_POST = "https://job-boards.greenhouse.io/formlabs/jobs/7159633"


def _via_job(title):
    return {"record_key": "via-" + title, "source": "bebee", "title": title, "company_name": "VIA",
            "location": "Somerville", "apply_url": "https://us.bebee.com/job/abc123"}


@pytest.mark.parametrize("title", ["Senior Data Analytics Engineer", "Data Analytics Engineer"])
def test_via_is_not_matched_to_another_company_in_tel_aviv(title):
    routes = _greenhouse_board("via", [(8986373002, "Analytics Engineer", "Tel Aviv",
                                        _posting("Analytics Engineer", "Via", "Tel Aviv"))])
    job = _via_job(title)
    result, requests, searches = _resolve(job, routes)
    assert result.status != OFFICIAL_MATCHED_UNVERIFIED, result.official_url_validation_reason
    assert result.description_result is None
    assert VIA_POST not in requests                       # the listing was dropped before it was opened
    assert searches == [job["record_key"]]                # and the job went on to public search
    assert any(entry.get("reason") == "guessed_board_listing_rejected"
               for entry in job.get("employer_discovery_trace", ()))


def test_formlabs_data_engineer_is_not_matched_to_quality_engineer_in_shenzhen():
    routes = _greenhouse_board("formlabs", [(7159633, "Quality Engineer", "Shenzhen",
                                             _posting("Quality Engineer", "Formlabs", "Shenzhen"))])
    job = {"record_key": "formlabs", "source": "levels", "title": "Data Engineer", "company_name": "Formlabs",
           "location": "Somerville, MA", "apply_url": "https://www.levels.fyi/jobs?jobId=1"}
    result, requests, searches = _resolve(job, routes)
    assert result.status != OFFICIAL_MATCHED_UNVERIFIED, result.official_url_validation_reason
    assert FORMLABS_POST not in requests
    assert searches == ["formlabs"]


def test_guessed_board_listing_with_the_right_title_still_needs_the_posting_location():
    """The listing passes, the opened posting is in Tel Aviv: rejected, and search runs next."""
    routes = _greenhouse_board("via", [(8986373002, "Senior Data Analytics Engineer", "",
                                        _posting("Senior Data Analytics Engineer", "Via", "Tel Aviv"))])
    job = _via_job("Senior Data Analytics Engineer")
    result, requests, searches = _resolve(job, routes)
    assert VIA_POST in requests
    assert result.status != OFFICIAL_MATCHED_UNVERIFIED, result.official_url_validation_reason
    assert searches == [job["record_key"]]


def test_good_match_on_a_guessed_board_is_still_found():
    routes = _greenhouse_board("via", [(8986373002, "Sr. Data Analytics Engineer", "Somerville, MA",
                                        _posting("Sr. Data Analytics Engineer", "VIA", "Somerville, MA"))])
    result, _, searches = _resolve(_via_job("Senior Data Analytics Engineer"), routes)
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED, result.official_url_validation_reason
    assert result.description_result is not None
    assert searches == []


def test_rejected_guessed_board_lets_the_next_board_be_asked():
    """A wrong listing on the first guessed board does not stop the other boards."""
    lever_post = "https://jobs.lever.co/via/aaaaaaaa-0000-4000-8000-000000000001"
    routes = _greenhouse_board("via", [(8986373002, "Analytics Engineer", "Tel Aviv",
                                        _posting("Analytics Engineer", "Via", "Tel Aviv"))])
    routes["https://api.lever.co/v0/postings/via?mode=json"] = [
        {"id": "aaaaaaaa-0000-4000-8000-000000000001", "text": "Senior Data Analytics Engineer",
         "hostedUrl": lever_post, "categories": {"location": "Somerville, MA"}}]
    routes[lever_post] = _posting("Senior Data Analytics Engineer", "VIA", "Somerville, MA")
    result, requests, _ = _resolve(_via_job("Senior Data Analytics Engineer"), routes)
    assert lever_post in requests
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED, result.official_url_validation_reason


# --- the rule itself, on fetched posting evidence ----------------------------------------------

def _candidate(url, guessed):
    return OfficialJobCandidate(url=url, label="x", source="greenhouse", guessed_board=guessed)


def _result(url, title, company, location, description=TEXT, source="jobposting_json_ld"):
    return JobDescriptionResult(
        requested_url=url, final_url=url, status="enriched", http_status=200, extraction_method="json_ld",
        description=description, word_count=len(description.split()), error_message=None,
        resolved_title=title, resolved_company=company, resolved_location=location,
        resolved_title_source="jobposting_json_ld", resolved_company_source="jobposting_json_ld",
        resolved_location_source=source if location else None)


def _check(alert, posting, *, guessed=True, url=VIA_POST):
    job = {"record_key": "k", "source": "bebee", "apply_url": "https://us.bebee.com/job/1", **alert}
    return validate_candidate_result(job, _candidate(url, guessed), _result(url, **posting))


GOOD = [
    # Sr/Senior and BI/Business Intelligence are the same word; city, state or metro confirmed.
    (dict(title="Senior Data Engineer", company_name="VIA", location="Boston, MA"),
     dict(title="Sr. Data Engineer", company="VIA", location="Boston, MA")),
    (dict(title="BI Developer", company_name="VIA", location="Austin, TX"),
     dict(title="Business Intelligence Developer", company="VIA", location="Austin, Texas, United States")),
    (dict(title="Senior Data Analytics Engineer", company_name="VIA", location="Somerville"),
     dict(title="Senior Data Analytics Engineer", company="VIA", location="Somerville, MA")),
    (dict(title="Data Engineer (Remote)", company_name="VIA", location="Remote, US"),
     dict(title="Data Engineer", company="VIA", location="Remote - United States")),
    (dict(title="Data Engineer", company_name="VIA", location="Massachusetts"),
     dict(title="Data Engineer", company="VIA", location="Boston, MA")),
    (dict(title="Data Engineer", company_name="VIA", location="Greater Seattle Area"),
     dict(title="Data Engineer", company="VIA", location="Bellevue, WA")),
    # The alert's city inside the posting's list of locations, or beside only the country.
    (dict(title="Data Engineer", company_name="VIA", location="O'Fallon, IL"),
     dict(title="Data Engineer", company="VIA", location="Arlington, VA, O&#39;Fallon, IL, Stuttgart, Germany")),
    (dict(title="Data Architect - Dallas", company_name="VIA", location="Dallas, TX"),
     dict(title="Data Architect - Dallas", company="VIA", location="US - Dallas")),
]


@pytest.mark.parametrize("alert,posting", GOOD)
def test_good_matches_on_a_guessed_board_pass(alert, posting):
    assert _check(alert, posting) is not None


BAD_TITLES = [
    ("Senior Data Analytics Engineer", "Analytics Engineer"),     # Senior and Data dropped
    ("Data Engineer", "Senior Data Engineer"),                     # Senior added
    ("Data Engineer", "Quality Engineer"),                         # Data swapped for Quality
    ("Senior Data Engineer", "Staff Data Engineer"),
]


@pytest.mark.parametrize("alert_title,posting_title", BAD_TITLES)
def test_guessed_board_rejects_other_main_title_words(alert_title, posting_title):
    alert = dict(title=alert_title, company_name="VIA", location="Boston, MA")
    assert _check(alert, dict(title=posting_title, company="VIA", location="Boston, MA")) is None


@pytest.mark.parametrize("posting_location,source", [
    (None, None),                                   # no location on the posting
    ("Boston, MA", "html_text"),                    # not from the posting's structured data
    ("United States", "jobposting_json_ld"),        # only the country, for a city alert
])
def test_guessed_board_rejects_an_unconfirmed_location(posting_location, source):
    alert = dict(title="Data Engineer", company_name="VIA", location="Boston, MA")
    url = VIA_POST
    job = {"record_key": "k", "source": "bebee", **alert}
    result = _result(url, "Data Engineer", "VIA", posting_location, source=source or "jobposting_json_ld")
    assert validate_candidate_result(job, _candidate(url, True), result) is None
    # Known or published boards keep today's rules: an unknown location does not reject.
    if source != "jobposting_json_ld" or posting_location in (None, "United States"):
        assert validate_candidate_result(job, _candidate(url, False), result) is not None


def test_alert_without_a_location_is_not_confirmed_on_a_guessed_board():
    alert = dict(title="Data Engineer", company_name="VIA", location=None)
    assert _check(alert, dict(title="Data Engineer", company="VIA", location="Boston, MA")) is None


def test_known_board_keeps_todays_title_rule():
    alert = dict(title="Senior Data Analytics Engineer", company_name="VIA", location="Boston, MA")
    posting = dict(title="Data Analytics Engineer", company="VIA", location="Boston, MA")
    assert _check(alert, posting) is None
    assert _check(alert, posting, guessed=False) is not None


def test_nearly_identical_alert_description_overrides_the_guessed_board_rule():
    alert = dict(title="Senior Data Analytics Engineer", company_name="VIA", location="Somerville",
                 description=TEXT)
    posting = dict(title="Data Analytics Engineer", company="VIA", location=None)
    assert _check(alert, posting) is not None
    # Only the alert's own text counts: a description saved later by enrichment does not.
    replaced = dict(alert, description_updated_at="2026-12-23T10:00:00+00:00")
    assert _check(replaced, posting) is None
    # A different description does not help.
    other = dict(alert, description="Quality engineering for printers, factory audits and suppliers. " * 20)
    assert _check(other, posting) is None


def test_nearly_identical_description_does_not_override_a_foreign_location():
    alert = dict(title="Senior Data Analytics Engineer", company_name="VIA", location="Somerville",
                 description=TEXT)
    assert _check(alert, dict(title="Senior Data Analytics Engineer", company="Via", location="Tel Aviv")) is None


def test_a_board_published_by_the_employer_is_not_a_guess():
    from src.enrichment.guessed_boards import is_guessed_board
    job = {"title": "Data Engineer", "company_name": "VIA"}
    assert is_guessed_board(job, VIA_POST, "greenhouse")
    published = dict(job, employer_careers_provenance={"careers_url": "https://job-boards.greenhouse.io/via99"})
    assert is_guessed_board(published, VIA_POST, "greenhouse")            # another board of the platform
    assert not is_guessed_board(published, "https://job-boards.greenhouse.io/via99/jobs/1", "greenhouse")
    assert not is_guessed_board(dict(job, untrusted_ats_leads=[{"provider": "greenhouse", "tenant": "VIA"}]),
                                VIA_POST, "greenhouse")
    # A posting matched earlier on the guessed board does not make the board known.
    assert is_guessed_board(dict(job, resolved_candidate_url=VIA_POST), VIA_POST, "greenhouse")
    assert not is_guessed_board(job, "https://acme.wd5.myworkdayjobs.com/en-US/External/job/X_R1", "workday")


# --- a US alert never matches a posting outside the US, on any board -------------------------

@pytest.mark.parametrize("alert_location,posting_location", [
    ("Somerville", "Tel Aviv"),
    ("Somerville, MA", "Shenzhen"),
    ("United States", "Tel Aviv-Yafo"),
    ("Boston, MA", "London"),
    ("Remote, US", "Bengaluru"),
    ("Somerville", "Toronto"),
])
def test_us_alert_never_matches_a_posting_abroad_on_a_known_board(alert_location, posting_location):
    alert = dict(title="Senior Data Analytics Engineer", company_name="VIA", location=alert_location)
    posting = dict(title="Senior Data Analytics Engineer", company="VIA", location=posting_location)
    assert _check(alert, posting, guessed=False) is None
    validation = validate_job_identity(
        original_title=alert["title"], original_company="VIA", resolved_title=posting["title"],
        resolved_company="VIA", original_location=alert_location, resolved_location=posting_location,
        resolved_location_source="greenhouse_job_board_api")
    assert not validation.accepted and validation.location_compatibility == "mismatch"


@pytest.mark.parametrize("alert_location,posting_location", [
    ("Somerville", "Somerville, MA"),
    ("Cambridge, MA", "Cambridge"),          # a US metro city name is never read as foreign
    ("Vancouver, WA", "Vancouver"),
    ("Tel Aviv", "Tel Aviv, Israel"),        # a foreign alert is not affected
    ("Remote", "Remote, US"),
])
def test_known_board_locations_that_must_still_match(alert_location, posting_location):
    alert = dict(title="Data Engineer", company_name="VIA", location=alert_location)
    assert _check(alert, dict(title="Data Engineer", company="VIA", location=posting_location),
                  guessed=False) is not None


def test_title_main_words_helpers():
    assert same_title_main_words("Sr. BI Developer - Remote", "Senior Business Intelligence Developer")
    assert same_title_main_words("Data Engineer II", "Data Engineer 2")
    assert same_title_main_words("Data Engineer - Boston", "Data Engineer", ("Boston, MA",))
    assert same_title_main_words("Full-Time Data Engineer (R12345)", "Data Engineer")
    assert not same_title_main_words("Data Engineer", "Data Engineer II")
    assert not same_title_main_words("Data Engineer", "")
    assert location_confirmed("Somerville", "Somerville, MA", "greenhouse_job_board_api")[0]
    assert not location_confirmed("Somerville", "Boston, MA", "greenhouse_job_board_api")[0]  # metro unclear
    assert not location_confirmed("Dallas, TX", "US - Austin", "greenhouse_job_board_api")[0]
    assert not location_confirmed("Boston, MA", "Boston, Lincolnshire, UK", "greenhouse_job_board_api")[0]
    assert not location_confirmed("San Diego", "Goleta, California, United States", "greenhouse_job_board_api")[0]
    assert not location_confirmed("Boston, MA", "Remote", "greenhouse_job_board_api")[0]
    assert not location_confirmed("Remote", "Remote, US", "greenhouse_job_board_api")[0]   # alert country unknown


# --- location decisions of December 23, 2026 (second round) -------------------------------------

def _decide(alert_title, alert_location, posting_location, *, posting_title=None, description=TEXT,
            company="Acme Analytics", posting_company=None, guessed=True, alert_description=None, **alert):
    url = "https://job-boards.greenhouse.io/acmeanalytics/jobs/101"
    job = {"record_key": "k", "source": "linkedin", "title": alert_title, "company_name": company,
           "location": alert_location, "apply_url": "https://www.linkedin.com/jobs/view/1/",
           "description": alert_description, **alert}
    result = _result(url, posting_title or alert_title, posting_company or company, posting_location,
                     description=description)
    return validate_candidate_result(job, _candidate(url, guessed), result)


# 1. Remote in the US (or a list with remote US, or the Americas), for any US alert, "US" or "Remote".
@pytest.mark.parametrize("company,alert,posting", [
    ("SmithRx", "Miami, FL", "Remote"),
    ("SmithRx", "Philadelphia, PA (Remote)", "Remote"),
    ("Robots and Pencils", "Seattle, WA", "US Remote"),
    ("Formation Bio", "San Francisco, CA", "Boston, Massachusetts, United States; Remote - United States"),
    ("AppFolio", "San Diego", "Goleta, California, United States; Remote - United States"),
    ("Alpaca", "New York, NY", "Remote - Americas"),
    ("Overstory", "San Diego", "United States; Remote - Sweden, Canada, Ireland, France, Portugal, "
                               "United Kingdom, Netherlands, Denmark, Switzerland, United States"),
])
def test_rule1_remote_in_the_us_matches_a_us_alert(company, alert, posting):
    assert _decide("Senior Data Engineer", alert, posting, company=company) is not None


# 2. An alert of only "US" or "Remote", a posting in the US that is not on-site only.
@pytest.mark.parametrize("company,alert,posting", [
    ("Reddit", "US", "Remote - United States"),
    ("Toast, Inc.", "United States", "Remote, USA"),
    ("Elastic", "United States", "United States"),
    ("SoFi", "Remote", "United States"),
    ("Extend", "US", "Remote"),
    ("Block", "Remote", "Bay Area, CA, United States of America"),
    ("Jobgether", "United States (Remote)", "US"),
])
def test_rule2_us_or_remote_alert_matches_a_posting_in_the_us(company, alert, posting):
    assert _decide("Analytics Engineer", alert, posting, company=company) is not None


def test_rule2_a_posting_on_site_only_is_not_matched_to_a_us_or_remote_alert():
    on_site = TEXT + " This role is fully on-site in our Austin office."
    assert _decide("Analytics Engineer", "US", "Austin, TX", description=on_site) is None
    assert _decide("Analytics Engineer", "Remote", "Austin, TX (On-site)") is None


# 3. The same city name, also when it is not a Census place.
def test_rule3_the_same_city_name_matches():
    assert _decide("Data Analyst", "La Jolla, CA", "La Jolla ", company="StepStone Group") is not None


# 4. "Remote" alert, the same title abroad: the right posting, saved with its real place and countries.
@pytest.mark.parametrize("company,posting,description,countries", [
    ("Practice Better", "Remote - Canada",
     TEXT + " This role is open to candidates residing in Canada or the United States.", "Canada, United States"),
    ("AeroVect", "Toronto , Ontario, Canada", TEXT, "Canada"),
    ("Oportun", "Remote - MX", TEXT, "Mexico"),
    ("Acme Analytics", "Tel Aviv", TEXT, "Israel"),
])
def test_rule4_remote_alert_keeps_the_posting_abroad_with_its_countries(company, posting, description, countries):
    verified = _decide("Analytics Engineer", "Remote", posting, description=description, company=company)
    assert verified is not None
    assert verified.result.resolved_location == f"{posting} (countries: {countries})"
    assert not verified.official_eligible          # a guessed board stays "not verified"


def test_rule4_through_the_resolver_saves_the_real_location_and_stays_unverified():
    routes = _greenhouse_board("practicebetter", [(4001, "Analytics Engineer", "Remote - Canada", _posting(
        "Analytics Engineer", "Practice Better", "Remote",
        country="Canada", description=TEXT + " Open to candidates residing in Canada or the United States."))])
    job = {"record_key": "pb", "source": "linkedin", "title": "Analytics Engineer", "company_name": "Practice Better",
           "location": "Remote", "apply_url": "https://www.linkedin.com/jobs/view/2/"}
    result, _, _ = _resolve(job, routes)
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED, result.official_url_validation_reason
    assert "Canada" in result.resolved_location and "United States" in result.resolved_location
    assert result.description_result.resolved_location == result.resolved_location


# 5. No alert location, or a different US city with no remote option: still not a match.
def test_rule5_a_different_us_city_without_remote_is_not_a_match():
    assert _decide("Senior Data Engineer", "New York, NY", "Bay Area, CA, United States of America",
                   company="Block") is None
    assert _decide("Senior Data Engineer", None, "Remote - United States") is None
    assert _decide("Senior Data Engineer", "Austin, TX", "Dallas, TX") is None


# 6. Rule 2 stays for alerts that name the US or a US place.
@pytest.mark.parametrize("alert,posting", [
    ("United States (Remote)", "India"), ("US", "Remote - Canada"), ("Somerville", "Tel Aviv"),
    ("Seattle, WA", "Remote - Americas; Toronto, Canada"),
])
def test_rule6_a_us_alert_still_never_matches_abroad(alert, posting):
    verified = _decide("Analytics Engineer", alert, posting)
    if posting.startswith("Remote - Americas"):
        assert verified is not None      # the Americas include the US; Toronto is only one option
    else:
        assert verified is None


def test_via_stays_rejected_when_its_alert_says_only_remote():
    routes = _greenhouse_board("via", [(8986373002, "Analytics Engineer", "Tel Aviv",
                                        _posting("Analytics Engineer", "Via", "Tel Aviv"))])
    job = dict(_via_job("Senior Data Analytics Engineer"), location="Remote")
    result, requests, _ = _resolve(job, routes)
    assert result.status != OFFICIAL_MATCHED_UNVERIFIED
    assert VIA_POST not in requests


def test_the_company_shown_on_a_guessed_board_posting_must_match():
    assert _decide("Analytics Engineer", "Remote", "Remote - United States", posting_company="Acme Analytic") is None
    assert _decide("Analytics Engineer", "Remote", "Remote - United States") is not None


# --- remote work stated in the text (Cincinnati Children's, December 23, 2026) -------------------

CCHMC = ("Cincinnati Children's Hospital Medical Center Title: Senior Data Engineer Worksite Location: Reports to "
         "3333 Burnet Avenue, Cincinnati, Ohio 45229. Telecommuting Optional - May work from any location in the "
         "U.S. subject to Cincinnati Children's Hospital Medical Center's remote work policy. Duties: design and "
         "operate data pipelines for research and clinical analytics teams. ") * 3
OTHER = "Partner with clinicians on reporting, own the warehouse models and review SQL for quality. " * 12


@pytest.mark.parametrize("alert", ["San Diego, CA", "Remote", "US", "Cincinnati, OH"])
def test_cincinnati_childrens_posting_is_remote_in_the_us(alert):
    """Group 1: the posting's own text makes "Cincinnati, OH" only the office it reports to."""
    assert _decide("Senior Data Engineer", alert, "Cincinnati, OH", description=CCHMC,
                   company="Cincinnati Children's") is not None


def test_cincinnati_childrens_alert_text_is_remote_in_the_us():
    """The alert's own text (here read from its own link) makes the alert remote in the US too."""
    read = dict(description_updated_at="2026-12-23T10:00:00+00:00",
                resolved_candidate_url="https://www.linkedin.com/jobs/view/1/")
    for posting in ("United States", "Remote - United States", "Austin, TX"):
        assert _decide("Senior Data Engineer", "Cincinnati, OH", posting, description=OTHER,
                       company="Cincinnati Children's", alert_description=CCHMC, **read) is not None, posting
    # Text taken from another page is not the alert's own.
    other_page = dict(read, resolved_candidate_url="https://www.indeed.com/viewjob?jk=1")
    assert _decide("Senior Data Engineer", "Cincinnati, OH", "Austin, TX", description=OTHER,
                   company="Cincinnati Children's", alert_description=CCHMC, **other_page) is None


STRONG = [
    # Cincinnati Children's, Manulife, St. Jude (user's examples).
    "Telecommuting Optional - May work from any location in the U.S. subject to the remote work policy.",
    "This position is eligible for fully remote work from any location in the United States.",
    "This role offers fully remote work from any location in the United States.",
    "You may telecommute from anywhere in U.S.",
    "100% telecommute.",
    "This is a work from home position.",
    "This position is fully remote.",
    "Fully remote, no equipment needed.",          # "No equipment needed" does not cancel it
]
WEAK = [
    "Stipends to support your work from home needs.",                       # Faire
    "Flexible work from home or in office.",                                # Metriport
    "Telecommuting Options: Yes.",                                          # GDIT, Peraton
    "Telecommuting permitted.",                                             # Snowflake
    "Flexible work from home options available.",                           # Softthink
    "Telework eligible.", "A home office stipend for remote work.",
    "Work from home some weekdays.", "Remote work as needed.", "Work from home two days a week.",
    "Work from anywhere 4 weeks a year.", "We help our customers work from anywhere in the US.",
    "Fully remote or hybrid from our Austin office.",                       # also offers office or hybrid
    "Employees may telecommute.", "This position allows telecommuting.",
    "Telecommuting not available.", "Occasional telework is allowed.", "We are a fully remote company.",
]


@pytest.mark.parametrize("statement", STRONG)
def test_strong_remote_statement_sets_aside_a_different_us_city(statement):
    from src.enrichment.job_identity import remote_work_level
    assert remote_work_level(statement) == "strong"
    assert _decide("Senior Data Engineer", "Seattle, WA", "Austin, TX", description=TEXT + " " + statement) is not None


@pytest.mark.parametrize("statement", WEAK + ["Reports to 3333 Burnet Avenue, Cincinnati, Ohio 45229."])
def test_weak_remote_mentions_never_set_aside_a_city_or_make_a_job_remote(statement):
    from src.enrichment.job_identity import remote_work_level, remote_work_statement
    assert remote_work_level(statement) != "strong"
    assert remote_work_statement(TEXT + " " + statement) is None
    assert _decide("Senior Data Engineer", "Seattle, WA", "Austin, TX", description=TEXT + " " + statement) is None
    assert _decide("Senior Data Engineer", "Seattle, WA", "Austin, TX", description=TEXT + " " + statement,
                   guessed=False) is None


def test_remote_work_text_never_moves_a_posting_abroad_into_the_us():
    assert _decide("Senior Data Engineer", "Seattle, WA", "Toronto, Ontario, Canada",
                   description=TEXT + " You can work from home.") is None
    assert _decide("Senior Data Engineer", "US", "Toronto, Ontario, Canada",
                   description=TEXT + " Telework anywhere in Canada.") is None


def test_remote_work_text_also_counts_on_a_known_board():
    """The general location check reads the same statement: the reporting office is no conflict."""
    assert _decide("Senior Data Engineer", "San Diego, CA", "Cincinnati, OH", description=CCHMC,
                   company="Cincinnati Children's", guessed=False) is not None
    assert _decide("Senior Data Engineer", "San Diego, CA", "Cincinnati, OH",
                   description=TEXT + " Telecommuting not available.", guessed=False) is None
