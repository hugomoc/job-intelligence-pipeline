"""Descriptions from a company's own site whose page cannot be proven official.

The real planner, batch, resolver and save run against a scratch database and a synthetic web
shaped like the pages of the December 24, 2026 run. Nothing here contacts a live site.
"""
import httpx
import pytest

from src import database
from src.enrichment.company_pages import card_note, site_match
from src.test_p16_independent_budgets import attempt, loaded, planned
from src.test_r01_employer_first_recovery import ALERT, FULL_JD, World, page, recovery, run, snapshot_card, stored
from src.test_readable_copies import COPY, copy_page, job, recover
from src.ui.job_links import select_job_open_target

COSTAR = "https://careers.costargroup.com/careers/job/446718847163-senior-data-engineer-san-diego-california"
COSTAR_JOB = dict(title="Senior Data Engineer", company="CoStar Realty Information, Inc.", location="San Diego")
MANTECH = "https://careers.mantech.com/en_US/careers/JobDetail/Senior-Data-Platform-Engineer/67718"
MANTECH_JOB = dict(title="Senior Data Platform Engineer", company="MANTECH", location="Remote")
REMOTE = "This is a remote position. "
CLOSED = "<h1>Senior Data Engineer</h1><p>Sorry, this job is no longer accepting applications.</p>"


def costar(**changes):
    fields = dict(title="Senior Data Engineer", company="CoStar Group", location="San Diego, California, United States",
                  extra="<link rel='canonical' href='https://careers.costargroup.com/careers?pid=1'>")
    return page(**{**fields, **changes})


def plain(heading, text=REMOTE + FULL_JD, title=None):
    """A company page without structured data."""
    return f"<title>{title or heading}</title><h1>{heading}</h1><div class='job-description'>{text}</div>"


def used(row):
    return row["state"] == "FULL_JD" and row["description_source"] == "copy_company"


def test_costar_page_gives_the_description_and_no_job_link(monkeypatch):
    world = World({COSTAR: costar(), COPY: copy_page(), ALERT: page()}, hits=[COPY, COSTAR])
    with recovery(monkeypatch, [job(**COSTAR_JOB)]):
        run(world)
        row, saved, card = loaded("job1"), attempt("job1"), snapshot_card("job1")
        assert stored() == "FULL_JD" and row["description_source"] == "copy_company"
        assert saved["official_url_status"] == "OFFICIAL_NOT_FOUND" and not saved["official_job_url"]
        assert not row["resolved_candidate_url"] and not row["verified_posting_key"]
        assert select_job_open_target(card).url != COSTAR
        assert card_note(card) == f"Description from the company site: [open page]({COSTAR}) (not verified)"
    assert world.urls("search_result").count(COSTAR) == 1       # read once, checked again from memory
    assert world.urls("alert") == [] and COPY not in {url for _, _, url in world.trace}


def test_page_without_structured_data_needs_the_remote_statement(monkeypatch):
    heading = "Senior Data Platform Engineer - 67718 - MANTECH"
    _, row = recover(monkeypatch, [MANTECH], {MANTECH: plain(heading)}, **MANTECH_JOB)
    assert used(row)
    for text in ("The work is done in Herndon. " + FULL_JD.replace("remote work within the United States, ", ""),
                 "This role is on-site only. " + FULL_JD):
        assert not used(recover(monkeypatch, [MANTECH], {MANTECH: plain(heading, text)}, **MANTECH_JOB)[1])


def test_walker_job_in_the_us_is_accepted_by_its_remote_title(monkeypatch):
    title = "Senior Data Engineer – Mainframe to AWS Modernization | Remote | Contract"
    url = "https://walkerhealthforce.com/careers/opportunities/client/40478/senior-data-engineer-mainframe-to-aws/"
    fields = dict(title=title, company="Walker Healthforce", location="United States")
    _, row = recover(monkeypatch, [url], {url: plain(title, FULL_JD, title="Job Details | Walker Healthforce")}, **fields)
    assert used(row)


def test_workday_tenant_with_the_company_name(monkeypatch):
    url = "https://axos.wd5.myworkdayjobs.com/en-US/Axos/job/JBATA--Data-Engineer_JR5192-1"
    fields = dict(title="JBATA- Data Engineer", company="axosbank.com", location="San Diego")
    pages = {url: page(title="JBATA- Data Engineer", company="Axos Bank", location="San Diego, CA")}
    assert used(recover(monkeypatch, [url], pages, **fields)[1])


@pytest.mark.parametrize("changes", [
    dict(location="Richmond, Virginia, United States"), dict(title="Senior Data Engineer II"),
    dict(company="Another Employer"), dict(extra=CLOSED), dict(description="Too short to be a job description.")])
def test_another_place_title_company_or_a_closed_job_is_rejected(monkeypatch, changes):
    world, row = recover(monkeypatch, [COSTAR], {COSTAR: costar(**changes)}, **COSTAR_JOB)
    assert COSTAR in world.urls("search_result") and not used(row)


def test_epiroc_in_santiago_stays_rejected(monkeypatch):
    url = "https://www.careerprofile.epiroc.com/job/Santiago-Analytics-Engineer-Sant-8320000/1403554933/"
    fields = dict(title="Analytics Engineer", company="Epiroc Limited", location="San Jose")
    assert not used(recover(monkeypatch, [url], {url: plain("Analytics Engineer", FULL_JD)}, **fields)[1])


def test_two_different_texts_for_one_title_are_not_guessed(monkeypatch):
    other = COSTAR.replace("446718847163", "446718847999")
    pages = {COSTAR: costar(), other: costar(description="A second team. " + FULL_JD)}
    assert not used(recover(monkeypatch, [COSTAR, other], pages, **COSTAR_JOB)[1])


def test_which_sites_belong_to_a_company():
    for company, host, expected in (
            ("General Dynamics Information Technology", "www.gdit.com", "full"),
            ("BOOZ, ALLEN & HAMILTON, INC.", "careers.boozallen.com", "full"),
            ("Amentum", "www.amentumcareers.com", "full"), ("CoStar Realty Information, Inc.", "costar.eightfold.ai", "part"),
            ("Harris Computer", "careers.harris.com", "part"), ("Data Solutions Group", "www.data.com", ""),
            ("Acme Analytics", "acmeplumbing.com", ""), ("ClearanceJobs", "www.clearancejobs.com", ""),
            ("Walker Healthforce", "walkerhealthforce.example.com", "")):
        assert site_match(company, f"https://{host}/careers/job/1/x") == expected, (company, host)


def test_harris_computer_remote_job_is_not_read_from_harris(monkeypatch):
    url = "https://careers.harris.com/careers/job/1/data-engineer"
    fields = dict(title="Data Engineer", company="Harris Computer", location="Remote, US")
    assert not used(recover(monkeypatch, [url], {url: page(title="Data Engineer", company="Harris")}, **fields)[1])


def test_an_earlier_search_is_repeated_once_only_when_it_found_a_page(monkeypatch):
    world = World({COSTAR: costar(location="Richmond, Virginia, United States"), ALERT: httpx.Response(403)}, hits=[COSTAR])
    with recovery(monkeypatch, [job(**COSTAR_JOB)]):
        run(world)
        assert planned()[0] == [] and loaded("job1")["copies_searched"]
        with database.get_connection() as connection:       # searched before company pages were read
            connection.execute("DELETE FROM company_page_searches")
        assert [row["record_key"] for row in planned()[0]] == ["job1"]
        with database.get_connection() as connection:
            connection.execute("UPDATE job_enrichment_attempts SET official_url_validation_reason ="
                               " 'no official or known ATS candidates found'")
        assert planned()[0] == []
