"""Descriptions from any other public page of the same job that the search returned.

The real planner, batch, resolver and save run against a scratch database and a synthetic web
shaped like the results of the December 24, 2026 run. Nothing here contacts a live site.
"""
import httpx
import pytest

from src.enrichment.company_pages import card_note
from src.enrichment.other_copies import is_other_site
from src.test_p16_independent_budgets import attempt, loaded
from src.test_r01_employer_first_recovery import ALERT, FULL_JD, World, page, recovery, run, snapshot_card, stored
from src.test_readable_copies import job, recover
from src.ui.job_links import select_job_open_target

LADDERS = "https://www.careercopies.test/job/data-engineer-finance-r6329-shieldai-san-diego-ca_90349955"
SHIELD = dict(title="Data Engineer, Finance", company="Shield AI", location="San Diego")
STEP = "https://step.test/careers/senior-data-analytics-engineer"
BEAST = dict(title="Senior Data Analytics Engineer", company="Beast Industries", location="Remote")


def shield(**changes):
    return page(**{**dict(title="Data Engineer, Finance (R6329)", company="Shield AI", location="San Diego, CA"), **changes})


def plain(heading, text):
    return f"<title>{heading}</title><h1>{heading}</h1><div class='job-description'>{text}</div>"


def used(row):
    return row["state"] == "FULL_JD" and row["description_source"] == "copy_other"


def test_a_page_of_the_same_job_gives_the_description_and_no_job_link(monkeypatch):
    world = World({LADDERS: shield(), ALERT: page()}, hits=[LADDERS])
    with recovery(monkeypatch, [job(**SHIELD)]):
        run(world)
        row, saved, card = loaded("job1"), attempt("job1"), snapshot_card("job1")
        assert stored() == "FULL_JD" and row["description_source"] == "copy_other"
        assert saved["official_url_status"] == "OFFICIAL_NOT_FOUND" and not saved["official_job_url"]
        assert not row["resolved_candidate_url"] and not row["verified_posting_key"]
        assert select_job_open_target(card).url != LADDERS
        assert card_note(card) == f"Description from another site: [open page]({LADDERS}) (not verified)"
    assert world.urls("alert") == [ALERT] and world.trace[-1][2] == LADDERS     # last, after the alert showed another job


def test_step_page_names_beast_industries(monkeypatch):
    text = "Step is a Beast Industries company. This is a remote position in the United States. " + FULL_JD
    pages = {STEP: page(title=BEAST["title"], company="Step", description=text)}
    assert used(recover(monkeypatch, [STEP], pages, **BEAST)[1])
    pages = {STEP: page(title=BEAST["title"], company="Step", description=text.replace("Beast Industries", "bank"))}
    assert not used(recover(monkeypatch, [STEP], pages, **BEAST)[1])


def test_a_page_without_structured_data(monkeypatch):
    url = "https://rockets.test/us/company/harriscomputer/jobs/data-engineer-united-states-remote/"
    fields = dict(title="Data Engineer", company="Harris Computer", location="Remote, US")
    remote = "This is a remote position in the United States. " + FULL_JD
    for heading, expected in (("Data Engineer at Harris Computer", True), ("Data Engineer at Harris", False),
                              ("Senior Data Engineer at Harris Computer", False)):
        assert used(recover(monkeypatch, [url], {url: plain(heading, remote)}, **fields)[1]) is expected


@pytest.mark.parametrize("changes", [
    dict(location="Denver, CO"), dict(title="Senior Data Engineer, Finance"), dict(company="Another Employer"),
    dict(description="Too short to be a job description."),
    dict(extra="<p>Sorry, this job is no longer accepting applications.</p>")])
def test_another_place_title_company_or_a_closed_job_is_rejected(monkeypatch, changes):
    world, row = recover(monkeypatch, [LADDERS], {LADDERS: shield(**changes)}, **SHIELD)
    assert LADDERS in world.urls("search_result") and not used(row)


def test_a_site_that_refuses_is_asked_once_in_the_whole_run(monkeypatch):
    second = LADDERS.replace("90349955", "90349956")
    world = World({LADDERS: httpx.Response(403), second: shield(), ALERT: httpx.Response(403)}, hits=[LADDERS, second])
    with recovery(monkeypatch, [job(1, **SHIELD), job(2, **{**SHIELD, "company": "Shield Analytics"})]):
        run(world)
        assert stored("job1") != "FULL_JD"
    assert [url for url in world.urls("search_result") if "careercopies" in url] == [LADDERS]


def test_sites_that_refuse_or_need_an_account_are_never_opened():
    for url in ("https://www.linkedin.com/jobs/view/data-engineer-1", "https://www.glassdoor.com/job/data-engineer",
                "https://bebee.com/us/jobs/data-engineer", "https://www.ziprecruiter.com/c/X/Job/Data-Engineer",
                "https://www.indeed.com/viewjob/data-engineer", "https://lensa.com/job-v1/data-engineer",
                "https://us.experteer.com/career/view-jobs/data-engineer", "https://www.clearancejobs.com/jobs/1/data-engineer",
                "https://job-boards.greenhouse.io/acme/jobs/1", "http://plain.test/data-engineer", "https://x.test/data-engineer.pdf"):
        assert not is_other_site(url), url
    assert is_other_site(LADDERS)
