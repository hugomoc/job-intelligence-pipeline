"""J-08: the employer's own posting on a job site the job board search can already read
(user approval, December 29, 2026).

Search found the exact posting (Alta Genetics on oraclecloud.com, among others), but the resolver
dropped it as "unrecognized_ats_or_employer_domain". The sites below are read with the readers of
src/ats_search/boards.py; the proof rules stay as strict as for the sites already recognised.
Invented pages and answers only: no network. Company names appear only here.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
import pytest

from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats.base import OfficialJobCandidate
from src.enrichment.official_job_resolver import OFFICIAL_MATCHED_UNVERIFIED, resolve_official_job

COMPANY, OTHER = "Acme Analytics", "Northwind Traders"
TEXT = ("<h2>About the role</h2><p>You will design, build and run the data pipelines behind our analytics "
        "products. You will model data in SQL, write Python services, and work with analysts and engineers "
        "across the company to deliver reliable, well tested datasets.</p><h2>Responsibilities</h2><ul>"
        "<li>Build batch and streaming pipelines with Python, SQL and Airflow.</li>"
        "<li>Design data models in Snowflake and keep them documented and tested.</li>"
        "<li>Monitor data quality, fix failures and improve the cost and speed of our jobs.</li>"
        "<li>Work with product teams to turn questions into datasets and dashboards.</li></ul>"
        "<h2>Qualifications</h2><ul><li>Three or more years of experience as a data engineer.</li>"
        "<li>Strong SQL and Python; experience with dbt, Airflow and a cloud data warehouse.</li>"
        "<li>Clear written communication and care for the people who use your data.</li></ul>"
        "<h2>Benefits</h2><p>Health, dental and vision insurance, a retirement plan with a match, paid time "
        "off and a yearly learning budget. The salary range for this role is $120,000 to $150,000.</p>")
CLOSED_PAGE = "<html><head><title>Job not found</title></head><body><h1>Sorry, this job is no longer available.</h1></body></html>"


def page(title, company, job_id):
    posting = {"@context": "https://schema.org", "@type": "JobPosting", "title": title,
               "identifier": {"@type": "PropertyValue", "name": company, "value": job_id},
               "hiringOrganization": {"@type": "Organization", "name": company},
               "jobLocation": {"@type": "Place", "address": {"@type": "PostalAddress", "addressLocality": "Austin",
                                                             "addressRegion": "TX", "addressCountry": "US"}},
               "datePosted": "2026-12-20", "description": TEXT}
    return (f"<html><head><title>{title} - {company}</title><script type=\"application/ld+json\">"
            f"{json.dumps(posting)}</script></head><body><h1>{title}</h1><div class=\"description\">{TEXT}</div>"
            "</body></html>")


@dataclass
class Case:
    site: str
    posting: str                  # one exact posting
    lists: tuple                  # its job list and careers home: never a posting
    answers: object               # (title, company, closed) -> {(host, path): body}
    read: tuple = field(default=())   # (host, path) that shows the posting was read


def _page_site(site, posting, lists, job_id):
    parts = urlsplit(posting)
    return Case(site, posting, lists, lambda title, company, closed: {
        (parts.hostname, parts.path): CLOSED_PAGE if closed else page(title, company, job_id)},
        ((parts.hostname, parts.path),))


ORACLE_HOST = "hdjm.fa.ca2.oraclecloud.com"
ORACLE_API = "/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"


def _oracle(title, company, closed):
    item = {"Id": "2313", "Title": title, "LegalEmployer": company, "PrimaryLocation": "Austin, TX, United States",
            "ExternalDescriptionStr": TEXT}
    return {(ORACLE_HOST, ORACLE_API): json.dumps({"items": [] if closed else [item]})}


def _bamboohr(title, company, closed):
    job = {"jobOpeningName": title, "jobOpeningStatus": "Filled" if closed else "Open", "description": TEXT,
           "datePosted": "2026-12-20", "location": {"city": "Austin", "state": "Texas", "addressCountry": "United States"}}
    return {("acme.bamboohr.com", "/careers/42/detail"): json.dumps({"result": {"jobOpening": job}}),
            ("acme.bamboohr.com", "/careers/company-info"): json.dumps({"result": {"name": company}})}


def _teamtailor(title, company, closed):
    item = ("" if closed else f"<item><title>{title}</title><link>https://acme.teamtailor.com/jobs/123456-data-engineer"
            f"</link><description><![CDATA[{TEXT}]]></description><tt:locations><tt:location><tt:city>Austin, TX"
            "</tt:city><tt:country>United States</tt:country></tt:location></tt:locations></item>")
    rss = ('<?xml version="1.0"?><rss xmlns:tt="https://teamtailor.com/locations" version="2.0"><channel>'
           f"<title>Jobs</title>{item}</channel></rss>")
    return {("acme.teamtailor.com", "/jobs.rss"): rss,
            ("acme.teamtailor.com", "/jobs/123456-data-engineer"): page(title, company, "123456")}


def _gem(title, company, closed):
    item = {"id": "am9icG9zdDox", "title": title, "company_name": company,
            "absolute_url": "https://jobs.gem.com/acme/am9icG9zdDox", "location": {"name": "Austin, TX"},
            "content": TEXT, "first_published_at": "2026-12-20T00:00:00Z"}
    return {("api.gem.com", "/job_board/v0/acme/job_posts/"): json.dumps([] if closed else [item])}


CASES = [
    Case("oracle", f"https://{ORACLE_HOST}/hcmUI/CandidateExperience/en/sites/CX_5/job/2313",
         (f"https://{ORACLE_HOST}/hcmUI/CandidateExperience/en/sites/CX_5/requisitions",
          f"https://{ORACLE_HOST}/hcmUI/CandidateExperience/en/sites/CX_5"), _oracle, ((ORACLE_HOST, ORACLE_API),)),
    Case("bamboohr", "https://acme.bamboohr.com/careers/42",
         ("https://acme.bamboohr.com/careers", "https://acme.bamboohr.com/jobs"), _bamboohr,
         (("acme.bamboohr.com", "/careers/42/detail"),)),
    Case("teamtailor", "https://acme.teamtailor.com/jobs/123456-data-engineer",
         ("https://acme.teamtailor.com/jobs", "https://acme.teamtailor.com/"), _teamtailor,
         (("acme.teamtailor.com", "/jobs.rss"),)),
    Case("gem", "https://jobs.gem.com/acme/am9icG9zdDox", ("https://jobs.gem.com/acme",), _gem,
         (("api.gem.com", "/job_board/v0/acme/job_posts/"),)),
    _page_site("paylocity", "https://recruiting.paylocity.com/Recruiting/Jobs/Details/1234567",
               ("https://recruiting.paylocity.com/Recruiting/Jobs/All/0a1b2c3d-4e5f-6a7b-8c9d-0e1f2a3b4c5d",), "1234567"),
    _page_site("dayforce", "https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL/jobs/12345",
               ("https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL",
                "https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL/jobs"), "12345"),
    _page_site("jobvite", "https://jobs.jobvite.com/acme/job/oAbC1xyz",
               ("https://jobs.jobvite.com/acme/jobs", "https://jobs.jobvite.com/acme"), "oAbC1xyz"),
    _page_site("eightfold", "https://acme.eightfold.ai/careers/job/563087",
               ("https://acme.eightfold.ai/careers", "https://acme.eightfold.ai/careers/jobs"), "563087"),
]
IDS = [case.site for case in CASES]


class Web:
    def __init__(self, answers):
        self.answers, self.sent = answers, []

    def __call__(self, request):
        self.sent.append(str(request.url))
        body = self.answers.get((request.url.host, request.url.path))
        if body is None:
            return httpx.Response(404, request=request)
        kind = "application/json" if body[:1] in "[{" else "application/rss+xml" if body.startswith("<?xml") else "text/html"
        return httpx.Response(200, text=body, headers={"content-type": kind}, request=request)

    def read(self, case):
        return any((urlsplit(url).hostname, urlsplit(url).path) in case.read for url in self.sent)


def job(**fields):
    return {"record_key": "j08", "source": "jobright", "title": "Data Engineer", "company_name": COMPANY,
            "location": "Austin, TX", "apply_url": "https://jobright.ai/jobs/info/0123456789abcdef01234567", **fields}


def resolve(case, alert, *, title="Data Engineer", company=COMPANY, closed=False, found=None):
    from src.enrichment import employer_careers
    from src.enrichment.ats import ATS_DISCOVERY_CACHE
    employer_careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    web = Web(case.answers(title, company, closed))

    def fake_search(searched, _client, provider=None):
        return [OfficialJobCandidate(url, "x", resolver.ats_type_for_url(url) or "search") for url in found or [case.posting]]

    with httpx.Client(transport=httpx.MockTransport(web), follow_redirects=True) as client, \
            patch.object(resolver, "search_candidates", side_effect=fake_search), \
            patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
        return resolve_official_job(alert, client), web


UNSUPPORTED = ("lacks supported specific posting identity", "unrecognized_ats_or_employer_domain")


def refused_by_the_checks(result, web, case):
    """Read, then refused by a proof check; not dropped because the site was unknown."""
    reason = str(result.official_url_validation_reason or "")
    return (web.read(case) and result.status != OFFICIAL_MATCHED_UNVERIFIED and result.description_result is None
            and not any(text in reason for text in UNSUPPORTED))


# ---------------------------------------------------------------- each new site
@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_right_posting_is_accepted_as_matched_not_verified(case):
    result, web = resolve(case, job())
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED, result.official_url_validation_reason
    assert result.official_job_url is None                       # a job site is not proof of the employer
    assert result.description_result.final_url == case.posting
    assert "data pipelines" in result.description_result.description
    assert result.description_result.resolved_company == COMPANY
    assert web.read(case)


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_another_company_on_the_site_is_rejected(case):
    result, web = resolve(case, job(), company=OTHER)
    assert refused_by_the_checks(result, web, case), result.official_url_validation_reason


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_another_title_is_rejected(case):
    result, web = resolve(case, job(title="Senior Data Engineer"))
    assert refused_by_the_checks(result, web, case), result.official_url_validation_reason


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_a_closed_posting_is_rejected(case):
    result, web = resolve(case, job(), closed=True)
    assert refused_by_the_checks(result, web, case), result.official_url_validation_reason


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_a_job_list_or_careers_home_is_never_a_posting(case):
    for url in case.lists:
        assert resolver.ats_type_for_url(url) == case.site
        assert resolver.discovery_url_decision(url, COMPANY) == (False, "unsupported_posting_path"), url
    assert resolver.discovery_url_decision(case.posting, COMPANY) == (True, "known_ats_discovery_only")
    result, web = resolve(case, job(), found=list(case.lists))
    assert result.status != OFFICIAL_MATCHED_UNVERIFIED and not web.read(case)


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_save_guard_accepts_the_match_and_refuses_another_company(case):
    """enrich_jobs re-checks a matched posting before saving it: specific posting, site-reported company."""
    from dataclasses import replace
    from src.enrich_jobs import _validate_matched_posting_for_save
    result, _ = resolve(case, job())
    fetched = result.description_result
    assert _validate_matched_posting_for_save(job(), fetched, result.identity_validation, result) is not None
    with pytest.raises(ValueError, match="ATS-reported company"):
        _validate_matched_posting_for_save(job(company_name=OTHER), fetched, result.identity_validation, result)
    for url in case.lists:
        moved = replace(result, description_result=replace(fetched, final_url=url))
        with pytest.raises(ValueError, match="specific ATS-hosted posting"):
            _validate_matched_posting_for_save(job(), moved.description_result, result.identity_validation, moved)


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_run_summary_names_the_job_site(case):
    from src.ats_search.boards import SITES
    from src.run_summary import board_name
    assert board_name(case.posting) == SITES[case.site].name


@pytest.mark.parametrize("form", [
    "https://acme.bamboohr.com/careers/42/apply", f"https://{ORACLE_HOST}/hcmUI/CandidateExperience/en/sites/CX_5/job/2313/apply/email",
    "https://jobs.jobvite.com/acme/job/oAbC1xyz/apply", "https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL/jobs/12345/apply",
    "https://acme.eightfold.ai/careers/apply?pid=563087", "https://jobs.gem.com/acme/am9icG9zdDox/apply",
    "https://acme.teamtailor.com/jobs/123456-data-engineer/applications/new",
])
def test_an_application_form_is_never_a_posting(form):
    from src.enrichment.verified_identity_recovery import supported_specific_posting_key
    assert not resolver.looks_like_individual_posting_url(form)
    assert supported_specific_posting_key(form) == ""


# ---------------------------------------------------------------- one employer's account
@pytest.mark.parametrize("left, right", [
    ("https://jobs.jobvite.com/acme/job/oAbC1xyz", "https://jobs.jobvite.com/northwind/job/oAbC1xyz"),
    ("https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL/jobs/12345",
     "https://jobs.dayforcehcm.com/en-US/northwind/CANDIDATEPORTAL/jobs/12345"),
    ("https://jobs.gem.com/acme/am9icG9zdDox", "https://jobs.gem.com/northwind/am9icG9zdDox"),
    (f"https://{ORACLE_HOST}/hcmUI/CandidateExperience/en/sites/CX_5/job/2313",
     f"https://{ORACLE_HOST}/hcmUI/CandidateExperience/en/sites/CX_9/job/2313"),
    ("https://acme.bamboohr.com/careers/42", "https://northwind.bamboohr.com/careers/42"),
])
def test_accounts_on_a_shared_site_are_kept_apart(left, right):
    from src.verified_posting_identity import recruitment_scope, verified_posting_key_from_url
    assert recruitment_scope(left)[1] and recruitment_scope(left) != recruitment_scope(right)
    assert verified_posting_key_from_url(left) != verified_posting_key_from_url(right)


def test_a_paylocity_posting_names_no_account_so_it_never_counts_as_a_published_board():
    from src.enrichment.guessed_boards import established_boards
    from src.verified_posting_identity import recruitment_scope
    posting = "https://recruiting.paylocity.com/Recruiting/Jobs/Details/1234567"
    assert recruitment_scope(posting) == ("paylocity", "")
    assert established_boards(job(apply_url=posting, official_job_url=posting)) == set()


def test_another_employers_published_board_does_not_make_this_one_published():
    from src.enrichment.employer_careers import record_untrusted_ats_leads
    alert = job()
    record_untrusted_ats_leads(alert, [('<a href="https://jobs.jobvite.com/northwind/jobs">Careers</a>',
                                        "https://acme.example/")])
    lead = alert["untrusted_ats_leads"][0]
    assert (lead["provider"], lead["tenant"]) == ("jobvite", "northwind")
    marked = resolver.mark_unpublished_board(alert, OfficialJobCandidate(
        "https://jobs.jobvite.com/acme/job/oAbC1xyz", "x", "jobvite"))
    assert marked.guessed_board                                  # the guessed-board rules still apply


# ---------------------------------------------------------------- what stays as it was
# Recorded on origin/main (818c3d6) before the change: links on these sites had no grouping key of
# their own, only today's exact-link one, also for some list pages.
NO_LOCATOR_BEFORE = {
    "https://acme.bamboohr.com/careers", "https://acme.bamboohr.com/jobs", "https://acme.teamtailor.com/jobs",
    "https://acme.teamtailor.com/", "https://jobs.gem.com/acme", "https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL",
    "https://jobs.jobvite.com/acme", "https://acme.eightfold.ai/careers", "https://acme.eightfold.ai/careers/jobs",
}


def test_job_grouping_by_link_is_unchanged_for_these_sites():
    """recommendation_repository and posting_association: the same identity as before, link by link."""
    from src.posting_association import scoped_posting_key
    from src.repositories.recommendation_repository import _source_posting_locator
    from src.verified_posting_identity import verified_posting_key_from_url
    for url in [link for case in CASES for link in (case.posting, *case.lists)]:
        before = "" if url in NO_LOCATOR_BEFORE else url
        assert _source_posting_locator(url) == before, url
        assert verified_posting_key_from_url(url) == (f"official-url:{url}" if before else ""), url
        assert scoped_posting_key(verified_posting_key_from_url(url), url) == (f"url:{url}" if before else ""), url


def test_an_employer_page_link_to_these_sites_is_recorded_but_not_followed():
    """employer_careers: the link is a lead (a published board), never a list read or proof."""
    from src.enrichment.employer_careers import record_untrusted_ats_leads, untrusted_ats_candidates
    alert = job()
    record_untrusted_ats_leads(alert, [(f'<a href="https://{ORACLE_HOST}/hcmUI/CandidateExperience/en/sites/CX_5">'
                                        "Careers</a>", "https://acme.example/")])
    assert [(lead["provider"], lead["tenant"]) for lead in alert["untrusted_ats_leads"]] == [
        ("oracle", f"{ORACLE_HOST}/cx_5")]
    sent = []
    with httpx.Client(transport=httpx.MockTransport(lambda request: sent.append(request) or httpx.Response(404))) as client:
        assert untrusted_ats_candidates(alert, client) == []
    assert not sent


def test_verified_identity_recovery_gives_a_key_only_for_one_exact_posting():
    from src.enrichment.verified_identity_recovery import supported_specific_posting_key
    for case in CASES:
        assert supported_specific_posting_key(case.posting), case.site
        for url in case.lists:
            assert supported_specific_posting_key(url) == "", url
            assert supported_specific_posting_key(url, allow_employer=True) == "", url
    # A lookalike host is still no job site and no employer page.
    assert supported_specific_posting_key("https://jobs.jobvite.com.example.net/acme/job/oAbC1xyz",
                                          allow_employer=True) == ""


def test_hirebridge_is_still_not_recognised():
    url = "https://recruit.hirebridge.com/v3/Jobs/JobDetails.aspx?jid=613278"
    assert resolver.ats_type_for_url(url) is None
    assert resolver.discovery_url_decision(url, COMPANY) == (False, "unrecognized_ats_or_employer_domain")
