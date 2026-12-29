"""J-03: the right Workday posting shows a legal or internal company name (user approval, December 29, 2026).

December 28 run: the posting was read, the title and place agreed, and it was rejected as "company
mismatch" because Workday states the company as "020 Cisco Systems, Inc." or "US Offices & Unit".
It is now matched, never verified, only when the account in the address is the alert's company, the
posting names no other employer, and the title, place and posting checks pass as before.
Invented pages with the names and addresses from that run's log; no network. Company names appear
only here.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, replace
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
import pytest

from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats.base import OfficialJobCandidate
from src.enrichment.official_job_resolver import OFFICIAL_MATCHED_UNVERIFIED, resolve_official_job

BODY = ("<p>You will design, build and run the data pipelines behind our products. You will model data in SQL, "
        "write Python services and work with analysts and engineers across the company to deliver reliable, well "
        "tested datasets.</p><h2>Responsibilities</h2><ul><li>Build batch and streaming pipelines with Python, SQL "
        "and Airflow.</li><li>Design data models in Snowflake and keep them documented and tested.</li><li>Monitor "
        "data quality, fix failures and improve the cost and speed of our jobs.</li><li>Work with product teams to "
        "turn questions into datasets and dashboards.</li></ul><h2>Qualifications</h2><ul><li>Three or more years "
        "of experience as a data engineer.</li><li>Strong SQL and Python; experience with dbt, Airflow and a cloud "
        "data warehouse.</li><li>Clear written communication and care for the people who use your data.</li></ul>"
        "<h2>Benefits</h2><p>Health, dental and vision insurance, a retirement plan with a match, paid time off and "
        "a yearly learning budget. The salary range for this role is $120,000 to $150,000.</p>")
CLOSED = '<div class="banner">This job posting is no longer accepting applications.</div>'


@dataclass(frozen=True)
class Case:
    name: str
    alert_company: str
    alert_title: str
    alert_location: str
    url: str
    job_id: str
    title: str
    stated: str | None              # the company Workday states (JobPosting.hiringOrganization)
    city: str | None
    region: str | None
    about: str = ""                  # the company's own words in the posting


def _case(name, company, title, location, url, job_id, stated, city, region, about="", page_title=None):
    return Case(name, company, title, location, url, job_id, page_title or title, stated, city, region, about)


# The December 28 cases, with the address and the name Workday stated (run log). The alert's place
# is not in the log; each one here is the place the posting states.
CASES = [
    _case("cisco", "Cisco", "Data Engineer- Supply Chain (Remote)", "Portland, OR",
          "https://cisco.wd5.myworkdayjobs.com/Cisco_Careers/job/Portland-Oregon-US/Data-Engineer--Supply-Chain--Remote-_2032698",
          "2032698", "020 Cisco Systems, Inc.", "Portland", "OR"),
    _case("burlington", "Burlington Stores, Inc.", "Senior Data Engineer", "Edgewater Park, NJ",
          "https://burlington.wd5.myworkdayjobs.com/en-US/BurlingtonCareers/job/Senior-Data-Engineer_R102486-1",
          "R102486", "Burlington Coat Factory Whse. Corp.", "Edgewater Park", "NJ",
          "<p>Burlington Stores, Inc. is a nationally recognized off-price retailer.</p>"),
    _case("morgan_lewis", "Morgan, Lewis & Bockius LLP", "Data Engineer", "Philadelphia, PA",
          "https://morganlewis.wd5.myworkdayjobs.com/en-US/morganlewis/job/Data-Engineer_R4243",
          "R4243", "US Offices & Unit", "Philadelphia", "PA",
          "<p>Our lawyers advise our clients on the matters that shape their business.</p>"),
    _case("wellington", "Wellington Management", "Business Intelligence Analyst", "Boston, MA",
          "https://wellington.wd5.myworkdayjobs.com/en-US/External/job/Business-Intelligence-Analyst_R95198-1",
          "R95198", "10500 WMC Wellington Management Company LLP", "Boston", "MA"),
    _case("chg_healthcare", "CHG Healthcare", "Data Engineer", "Midvale, UT",
          "https://chghealthcare.wd1.myworkdayjobs.com/en-US/External/job/Data-Engineer_JR104724",
          "JR104724", "CHG Management, Inc.", "Midvale", "UT",
          "<p>CHG Healthcare connects physicians and nurses with the facilities that need them.</p>"),
    _case("greystar_linkedin", "Greystar", "Associate Analytics Engineer", "Michigan, United States",
          "https://greystar.wd1.myworkdayjobs.com/en-US/Campus/job/Junior-Data-Engineer_R0200100",
          "R0200100", "Greystar Management Services, LLC", "Remote Michigan", "MI"),
    _case("greystar_jobright", "Greystar", "Associate Analytics Engineer", "Michigan, United States",
          "https://greystar.wd1.myworkdayjobs.com/en-US/Campus/job/Junior-Data-Engineer_R0200100",
          "R0200100", "Greystar Management Services, LLC", "Remote Michigan", "MI"),
]
BY_NAME = {case.name: case for case in CASES}
MUTUAL = _case("mutual_of_omaha", "Mutual of Omaha", "Lead Business Intelligence Developer", "Remote, United States",
               "https://mutualofomaha.wd108.myworkdayjobs.com/en-US/External/job/Remote/Lead-Business-Intelligence-Developer---Data-Pipelines_JR100421",
               "JR100421", "MOO Mutual of Omaha Insurance Co.", None, None,
               page_title="Lead Business Intelligence Developer - Data Pipelines")


def page(case, *, closed=False, body=BODY):
    address = {"addressCountry": "US"}
    if case.city:
        address["addressLocality"] = case.city
    if case.region:
        address["addressRegion"] = case.region
    posting = {"@context": "https://schema.org", "@type": "JobPosting", "title": case.title,
               "identifier": {"@type": "PropertyValue", "name": case.stated or "", "value": case.job_id},
               "datePosted": "2026-12-20", "employmentType": "FULL_TIME", "description": case.about + body}
    if case.city or case.region:
        posting["jobLocation"] = {"@type": "Place", "address": {"@type": "PostalAddress", **address}}
    else:
        posting["jobLocationType"] = "TELECOMMUTE"
        posting["applicantLocationRequirements"] = {"@type": "Country", "name": "United States"}
    if case.stated is not None:
        posting["hiringOrganization"] = {"@type": "Organization", "name": case.stated}
    return (f"<html><head><title>{case.title}</title><script type=\"application/ld+json\">{json.dumps(posting)}"
            f"</script></head><body><h1>{case.title}</h1>{CLOSED if closed else ''}"
            f"<div class=\"description\">{case.about}{body}</div></body></html>")


class Web:
    def __init__(self, answers):
        self.answers, self.sent = answers, []

    def __call__(self, request):
        self.sent.append(str(request.url))
        body = self.answers.get((request.url.host, request.url.path))
        if body is None:
            return httpx.Response(404, request=request)
        return httpx.Response(200, text=body, headers={"content-type": "text/html"}, request=request)


def job(case, **fields):
    return {"record_key": "j03-" + case.name, "source": "jobright", "title": case.alert_title,
            "company_name": case.alert_company, "location": case.alert_location,
            "apply_url": "https://jobright.ai/jobs/info/0123456789abcdef01234567", **fields}


def resolve(case, alert=None, *, html=None, found=None):
    from src.enrichment import employer_careers
    from src.enrichment.ats import ATS_DISCOVERY_CACHE
    employer_careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    parts = urlsplit(case.url)
    web = Web({(parts.hostname, parts.path): page(case) if html is None else html})

    def fake_search(searched, _client, provider=None):
        return [OfficialJobCandidate(url, "x", resolver.ats_type_for_url(url) or "search") for url in found or [case.url]]

    with httpx.Client(transport=httpx.MockTransport(web), follow_redirects=True) as client, \
            patch.object(resolver, "search_candidates", side_effect=fake_search), \
            patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
        return resolve_official_job(job(case) if alert is None else alert, client), web


def matched(result):
    return result.status == OFFICIAL_MATCHED_UNVERIFIED and result.description_result is not None


def read_then_refused(result, web, case):
    """The posting was read and then refused; it was not dropped before it was read."""
    return case.url in web.sent and not matched(result)


# ---------------------------------------------------------------- the December 28 cases
@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
def test_the_december_28_posting_is_matched_not_verified(case):
    result, web = resolve(case)
    assert matched(result), result.official_url_validation_reason
    assert result.official_job_url is None                  # never verified: the account is not proof
    assert result.description_result.final_url == case.url
    assert result.description_result.resolved_company == case.stated   # the stated name is kept as read
    assert result.identity_validation.accepted
    _, refused = resolve(replace(case, stated="Northwind Traders"))
    assert web.sent == refused.sent and case.url in web.sent   # no page is opened that was not opened before


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
def test_the_save_guard_keeps_the_match_and_refuses_another_company(case):
    from src.enrich_jobs import _validate_matched_posting_for_save, registry_company_agrees
    result, _ = resolve(case)
    fetched = result.description_result
    assert registry_company_agrees(job(case), fetched)
    assert _validate_matched_posting_for_save(job(case), fetched, result.identity_validation, result) is not None
    with pytest.raises(ValueError, match="ATS-reported company"):
        _validate_matched_posting_for_save(job(case, company_name="Northwind Traders"), fetched,
                                           result.identity_validation, result)


def test_mutual_of_omaha_had_another_cause_the_alert_company_was_read_wrong():
    """The alert said "Lead Business Intelligence Developer | Data Pipelines" and its second half was
    taken as part of the company: "Data Pipelines — Mutual of Omaha". The account cannot match that."""
    recorded = job(MUTUAL, company_name="Data Pipelines — Mutual of Omaha")
    result, web = resolve(MUTUAL, recorded)
    assert read_then_refused(result, web, MUTUAL)
    # With the alert read right (the whole title, the company alone), the same posting is matched.
    right = job(MUTUAL, title="Lead Business Intelligence Developer | Data Pipelines")
    result, _ = resolve(MUTUAL, right)
    assert matched(result), result.official_url_validation_reason


# ---------------------------------------------------------------- each condition alone
def test_1_the_account_must_be_the_company_similar_spelling_is_not_enough():
    """Smithers, rejected against smithnephew.wd5 (December 28 log: Smith & Nephew)."""
    smithers = _case("smithers", "Smithers", "Senior Data Engineer", "Pittsburgh, PA",
                     "https://smithnephew.wd5.myworkdayjobs.com/en-US/External/job/Senior-Data-Engineer_R92259",
                     "R92259", "USA - Smith & Nephew, Inc.", "Pittsburgh", "PA")
    result, web = resolve(smithers)
    assert read_then_refused(result, web, smithers)
    cisco = BY_NAME["cisco"]
    for host in ("ciscco.wd5", "cisc.wd5", "ciscosystems.wd5", "sysco.wd5"):
        lookalike = replace(cisco, url=cisco.url.replace("cisco.wd5", host))
        result, web = resolve(lookalike)
        assert read_then_refused(result, web, lookalike), host


def test_1_a_general_word_alone_is_not_the_company():
    from src.enrichment.workday_names import account_names
    assert account_names("Data Pipelines — Mutual of Omaha", "https://data.wd1.myworkdayjobs.com/x/job/a_R1") == []
    assert account_names("American Express", "https://american.wd1.myworkdayjobs.com/x/job/a_R1") == []
    assert account_names("American Express", "https://americanexpress.wd1.myworkdayjobs.com/x/job/a_R1") == [
        "american", "express"]
    assert account_names("Morgan, Lewis & Bockius LLP", "https://morganlewis.wd5.myworkdayjobs.com/x/job/a_R1") == [
        "morgan", "lewis"]


def test_2_a_one_word_account_needs_the_posting_to_name_the_company():
    """wellington.wd5: the posting must also say "Wellington Management"."""
    case = replace(BY_NAME["wellington"], stated="10500 Wellington LLP")
    result, web = resolve(case)
    assert read_then_refused(result, web, case)
    named_in_text = replace(case, about="<p>At Wellington Management, we invest for our clients.</p>")
    result, _ = resolve(named_in_text)
    assert matched(result), result.official_url_validation_reason


def test_2_burlington_needs_the_posting_to_name_burlington_stores():
    case = replace(BY_NAME["burlington"], about="")
    result, web = resolve(case)
    assert read_then_refused(result, web, case)


def test_3_another_title_is_rejected():
    case = replace(BY_NAME["morgan_lewis"], title="Litigation Paralegal")
    result, web = resolve(case)
    assert read_then_refused(result, web, case)


def test_4_a_conflicting_place_is_rejected():
    case = replace(BY_NAME["chg_healthcare"], city="Denver", region="CO")
    result, web = resolve(case)
    assert read_then_refused(result, web, case)


def test_4_a_missing_place_is_not_proof():
    from src.enrichment.workday_names import agrees
    case = replace(BY_NAME["chg_healthcare"], city=None, region=None)
    result, web = resolve(case, html=page(case).replace('"jobLocationType": "TELECOMMUTE", ', "").replace(
        ', "applicantLocationRequirements": {"@type": "Country", "name": "United States"}', ""))
    assert read_then_refused(result, web, case)
    found, _ = resolve(BY_NAME["chg_healthcare"])
    assert not agrees(job(case), replace(found.description_result, resolved_location=None))


def test_5_a_closed_posting_is_rejected():
    case = BY_NAME["morgan_lewis"]
    result, web = resolve(case, html=page(case, closed=True))
    assert read_then_refused(result, web, case)


def test_5_a_job_list_or_careers_home_is_never_a_posting():
    case = BY_NAME["cisco"]
    lists = ["https://cisco.wd5.myworkdayjobs.com/Cisco_Careers", "https://cisco.wd5.myworkdayjobs.com/en-US/Cisco_Careers",
             "https://cisco.wd5.myworkdayjobs.com/Cisco_Careers/jobs"]
    result, web = resolve(case, found=lists)
    assert not matched(result) and case.url not in web.sent
    from src.enrichment.workday_names import agrees
    found, _ = resolve(case)
    for url in lists + [case.url + "/apply", case.url + "/apply/autofillWithResume"]:
        assert not agrees(job(case), replace(found.description_result, final_url=url)), url


def test_6_another_employer_on_the_posting_is_rejected():
    case = replace(BY_NAME["morgan_lewis"], stated="Northwind Staffing Partners")
    result, web = resolve(case)
    assert read_then_refused(result, web, case)


def test_6_a_recruiter_writing_for_a_client_is_rejected():
    case = replace(BY_NAME["morgan_lewis"], about="<p>Our client, a leading law firm, is seeking a Data Engineer.</p>")
    result, web = resolve(case)
    assert read_then_refused(result, web, case)


def test_6_a_legal_entity_under_the_first_name_needs_the_full_name_in_the_posting():
    case = replace(BY_NAME["chg_healthcare"], about="")
    result, web = resolve(case)
    assert read_then_refused(result, web, case)


def test_6_no_company_stated_is_unclear_and_rejected():
    for stated in (None, "-", "Global"):
        case = replace(BY_NAME["morgan_lewis"], stated=stated)
        result, web = resolve(case)
        assert read_then_refused(result, web, case), stated


def test_6_a_parent_company_or_sister_brand_gets_no_exception():
    for stated in ("Bain Capital Holdings, LLC", "Baby Depot Stores, Inc."):
        case = replace(BY_NAME["burlington"], stated=stated)
        result, web = resolve(case)
        assert read_then_refused(result, web, case), stated


def test_a_staffing_agency_gets_no_exception():
    case = _case("agency", "Aerotek", "Data Engineer", "Austin, TX",
                 "https://aerotek.wd1.myworkdayjobs.com/en-US/External/job/Data-Engineer_JR1",
                 "JR1", "Allegis Group Holdings, Inc.", "Austin", "TX")
    result, web = resolve(case)
    assert read_then_refused(result, web, case)


# ---------------------------------------------------------------- what stays as it was
def test_the_company_threshold_and_other_job_sites_are_unchanged():
    from src.enrichment.job_identity import COMPANY_MATCH_THRESHOLD
    assert COMPANY_MATCH_THRESHOLD == 0.82
    case = BY_NAME["morgan_lewis"]
    elsewhere = replace(case, url="https://job-boards.greenhouse.io/morganlewis/jobs/4243001")
    from src.enrichment.workday_names import account, agrees
    assert account(elsewhere.url) == ""
    found, _ = resolve(case)
    assert not agrees(job(case), replace(found.description_result, final_url=elsewhere.url))
    # A Workday host that is not an account: myworkdaysite.com and lookalikes.
    for url in ("https://wd5.myworkdaysite.com/recruiting/morganlewis/morganlewis/job/Data-Engineer_R4243",
                "https://morganlewis.wd5.myworkdayjobs.com.example.net/en-US/morganlewis/job/Data-Engineer_R4243",
                "http://morganlewis.wd5.myworkdayjobs.com/en-US/morganlewis/job/Data-Engineer_R4243"):
        assert account(url) == "", url


def test_the_exact_company_rule_is_unchanged_when_the_names_are_equal():
    case = replace(BY_NAME["greystar_linkedin"], stated="Greystar")
    result, _ = resolve(case)
    assert matched(result)
    assert result.identity_validation.reason == "identity accepted"   # today's rule, not the Workday one


def test_the_job_is_never_verified_and_no_employer_is_named_in_code():
    from pathlib import Path
    source = (Path(__file__).resolve().parent / "enrichment" / "workday_names.py").read_text(encoding="utf-8").casefold()
    for case in [*CASES, MUTUAL]:
        assert urlsplit(case.url).hostname.split(".")[0] not in source
    result, _ = resolve(BY_NAME["cisco"])
    assert result.official_job_url is None and result.official_url_source != "employer"


# ---------------------------------------------------------------- the whole run, on a scratch database
@pytest.mark.parametrize("name", ["cisco", "morgan_lewis", "wellington"])
def test_the_whole_run_saves_the_posting_as_matched_with_its_description(name):
    """Resolver, description guard and save together (temporary database; nothing else is touched)."""
    from src import enrich_jobs
    from src.test_enrich_jobs_official_retry import insert_raw_job, with_temp_database
    from src.test_p1c1_ownership_enforcement import Web as BatchWeb, attempt, description, run_batch
    case = BY_NAME[name]
    alert = "https://jobright.ai/jobs/info/0123456789abcdef01234567"

    def scenario():
        insert_raw_job("j03", source="jobright", title=case.alert_title, company_name=case.alert_company,
                       location=case.alert_location, apply_url=alert)
        web = BatchWeb({case.url: page(case)}, status={alert: 404})
        summary = run_batch("j03", web, search_urls=[case.url])
        row = attempt("j03")
        assert row["official_url_status"] == OFFICIAL_MATCHED_UNVERIFIED
        assert row["official_job_url"] is None
        assert row["description_source"] == enrich_jobs.DESCRIPTION_SOURCE_MATCHED_UNVERIFIED
        assert "data pipelines" in description("j03")
        assert enrich_jobs.ownership_grade_verified_key(row) == ""
        assert summary.source_outcomes["jobright"]["newly_verified"] == 0

    with_temp_database(scenario)


@pytest.mark.parametrize("stated", ["Northwind Staffing Partners", None])
def test_the_whole_run_saves_no_match_when_the_posting_names_another_employer_or_none(stated):
    """With no company stated, today's company-site rule (company_pages, December 24) may still keep
    the text as "Description from the company site"; that is unchanged and is never a matched posting."""
    from src import enrich_jobs
    from src.test_enrich_jobs_official_retry import insert_raw_job, with_temp_database
    from src.test_p1c1_ownership_enforcement import Web as BatchWeb, attempt, description, run_batch
    case = replace(BY_NAME["morgan_lewis"], stated=stated)
    alert = "https://jobright.ai/jobs/info/0123456789abcdef01234567"

    def scenario():
        insert_raw_job("j03", source="jobright", title=case.alert_title, company_name=case.alert_company,
                       location=case.alert_location, apply_url=alert)
        summary = run_batch("j03", BatchWeb({case.url: page(case)}, status={alert: 404}), search_urls=[case.url])
        row = attempt("j03")
        assert row.get("official_url_status") != OFFICIAL_MATCHED_UNVERIFIED and not row.get("official_job_url")
        assert row.get("description_source") != enrich_jobs.DESCRIPTION_SOURCE_MATCHED_UNVERIFIED
        assert summary.source_outcomes["jobright"]["newly_matched"] == 0
        if stated is not None:
            assert description("j03") == ""          # the company-site rule refuses it too

    with_temp_database(scenario)


# ---------------------------------------------------------------- a confirmed employer site (review of 9a686c1)
# The employer's own site links to the Workday account, so the posting's ownership is attested. A J-03
# acceptance must still be only matched: verification needs the company check that J-03 does not pass,
# and the save refuses a verified result without it (no description and no attempt row were saved).
CONFIRMED = ["cisco", "morgan_lewis", "wellington", "greystar_linkedin", "chg_healthcare"]
ALERT = "https://jobright.ai/jobs/info/0123456789abcdef01234567"


def employer_run(case, *, registry):
    """The whole batch when the employer's site links to the Workday account: a fresh chain from the
    employer's generated root, or registry proof admitted before the run (the root is then not read)."""
    from src.enrichment.employer_careers import corporate_roots
    from src.test_enrich_jobs_official_retry import admit_chain_to_registry, insert_raw_job, ownership_proof
    from src.test_p1c1_ownership_enforcement import Web as BatchWeb, organization, run_batch
    careers = case.url.split("/job/")[0]
    root = corporate_roots(case.alert_company)[0]
    pages = {careers: f"<title>Jobs</title><a href='{case.url}'>{case.title}</a>", case.url: page(case)}
    if registry:
        admit_chain_to_registry(ownership_proof(case.alert_company, careers, case.url), case.alert_company)
    else:
        pages[root] = organization(case.alert_company, root, f"<a href='{careers}'>Careers</a>")
    insert_raw_job("j03", source="jobright", title=case.alert_title, company_name=case.alert_company,
                   location=case.alert_location, apply_url=ALERT)
    web = BatchWeb(pages, status={ALERT: 404})
    summary = run_batch("j03", web)
    assert (root in web.requests) is not registry       # the proof used is the one this test means
    assert case.url in web.requests
    return summary.source_outcomes["jobright"]


@pytest.mark.parametrize("registry", [False, True], ids=["fresh chain", "registry proof"])
@pytest.mark.parametrize("name", CONFIRMED)
def test_a_confirmed_employer_site_still_gives_only_a_match(name, registry):
    from src import enrich_jobs
    from src.test_enrich_jobs_official_retry import with_temp_database
    from src.test_p1c1_ownership_enforcement import attempt, description

    def scenario():
        outcome = employer_run(BY_NAME[name], registry=registry)
        row = attempt("j03")
        assert row, "no attempt row was saved"
        assert row["official_url_status"] == OFFICIAL_MATCHED_UNVERIFIED, row.get("official_url_validation_reason")
        assert row["official_job_url"] is None
        assert row["description_source"] == enrich_jobs.DESCRIPTION_SOURCE_MATCHED_UNVERIFIED
        assert "data pipelines" in description("j03")
        assert enrich_jobs.ownership_grade_verified_key(row) == ""
        assert (outcome["newly_matched"], outcome["newly_verified"]) == (1, 0)

    with_temp_database(scenario)


@pytest.mark.parametrize("registry", [False, True], ids=["fresh chain", "registry proof"])
@pytest.mark.parametrize("name", CONFIRMED)
def test_a_confirmed_employer_site_still_verifies_a_posting_stating_the_exact_company(name, registry):
    from src.test_enrich_jobs_official_retry import with_temp_database
    from src.test_p1c1_ownership_enforcement import attempt, description

    def scenario():
        case = replace(BY_NAME[name], stated=BY_NAME[name].alert_company)
        outcome = employer_run(case, registry=registry)
        row = attempt("j03")
        assert row["official_url_status"] == resolver.OFFICIAL_FOUND_VERIFIED, row.get("official_url_validation_reason")
        assert row["official_job_url"] == case.url and row["official_url_source"] == "employer"
        assert "data pipelines" in description("j03")
        assert (outcome["newly_matched"], outcome["newly_verified"]) == (0, 1)

    with_temp_database(scenario)



def test_a_saved_verified_posting_read_again_is_not_accepted_by_the_j03_rule():
    """A job whose Workday posting was verified earlier is read again directly, and Workday now states a
    legal name. That re-read uses the identity check J-03 leaves alone: refused as before, nothing saved."""
    from src import enrich_jobs
    from src.enrichment.job_description import JobDescriptionResult, extract_job_description_from_html
    from src.test_verified_official_description import in_db, persist
    from src.verified_posting_identity import verified_posting_key_from_url
    from src.enrichment import workday_names
    case = BY_NAME["cisco"]
    saved = dict(record_key="j03", title=case.alert_title, company_name=case.alert_company, source="jobright",
                 apply_url=ALERT, location=case.alert_location, description="", current_word_count=0,
                 description_word_count=0, needs_description_enrichment=True, official_url_status="FOUND_VERIFIED",
                 official_job_url=case.url, verified_posting_key=verified_posting_key_from_url(case.url),
                 verified_posting_key_source="official_found_verified", verified_posting_key_trust="trusted",
                 official_url_source="workday", official_url_confidence=1.0)
    fetched = extract_job_description_from_html(case.url, case.url, 200, page(case))
    alert = JobDescriptionResult(requested_url=ALERT, final_url=ALERT, status="blocked", http_status=403,
                                 extraction_method=None, description="", word_count=0, error_message="blocked")

    def run():
        persist(saved)
        assert enrich_jobs.trusted_known_official_description_url(saved)
        with patch.object(resolver, "fetch_job_description", return_value=fetched), \
                patch.object(resolver, "fetch_dynamic_job_description", return_value=None), \
                patch.object(enrich_jobs, "fetch_job_description", return_value=alert), \
                patch.object(enrich_jobs, "resolve_official_job", side_effect=AssertionError("search")), \
                patch.object(enrich_jobs, "update_job_description", return_value=True) as save:
            outcome = enrich_jobs.process_enrichment_job(saved, object())
        assert workday_names.agrees(saved, fetched)          # J-03 would accept this posting elsewhere
        assert (outcome.identity_validation.accepted, outcome.identity_validation.reason) == (False, "company mismatch")
        assert outcome.stored_status == "resolution_rejected"
        save.assert_not_called()
        return True

    assert in_db(run)
