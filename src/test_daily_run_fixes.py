"""Four corrections after the daily run of December 30, 2026 (user approval, December 31, 2026).

J-29: a posting that states a shorter company name, on a job board that the company's named website links to.
J-30: the posting check reads a Workday legal name by the rule that accepted the posting (J-03).
J-31: HTTP 410 at one exact posting address says that this posting is gone. A 404 alone says nothing.
J-32: the run log names each New job that the residency rules close, with the sentence that decided it.

Companies, pages and boards are invented. Nothing here contacts a live site or an AI.
"""
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest

from src import closed_jobs, database, run_journal as rj, run_journal_steps as steps
from src.actionability import check_job
from src.board_state import BoardCheck
from src.enrichment.closed_notice import CLOSED, OPEN, POSSIBLY_CLOSED, UNKNOWN, page_state
from src.enrichment.job_description import extract_job_description_from_html, fetch_job_description
from src.test_actionability import job as actionable_job
from src.test_duplicate_jobs import RESUME, act, add, candidate, db, isolated_db, jd, rule_matches  # noqa: F401 (fixtures)
from src.test_far_jobs_not_searched import score_everything
from src.test_named_careers_page import API, BOARD, CAREERS, POST, SITE, board, careers, home, look, requests_to
from src.test_named_company_website import CLOSED as NOTICE, assert_jobright, assert_matched, jobright
from src.test_posting_check_answers import log_of, run, site_job, stored, verified, web
from src.test_r01_employer_first_recovery import FULL_JD, page
from src.test_readable_run_logs import journal_in, lines
from src.test_state_limits import configured

SHORT = "Northfield"                    # the board's own name for "Northfield Senate Credit Union"
TITLE = "Data Engineer"


@pytest.fixture
def journal(tmp_path):
    return journal_in(tmp_path)


# --- J-29: a shorter company name on the board that the named website links to ---------------

def site_and_board(links=None, **changes):
    return {SITE: home(), CAREERS: careers(*([links] if links else [])), **board(**{**dict(company=SHORT), **changes})}


def test_a_shorter_name_on_the_board_of_the_named_website_is_matched_and_never_verified(monkeypatch):
    found = look(monkeypatch, site_and_board())
    assert_matched(found, POST)
    assert "a shorter company name" in found.attempt["official_url_validation_reason"]
    assert found.asked(API) == found.asked(POST) == 1


def test_an_ashby_posting_that_states_the_first_word_of_the_name(monkeypatch):
    """The shape of the posting that was refused: Ashby states "maplewick" for Maplewick Health."""
    company, site = "Maplewick Health", "https://www.maplewick-care.org/"
    jobs = "https://jobs.ashbyhq.com/maple-team"
    post = jobs + "/09aa55bb-d79b-43d7-bcd0-4157c8676e7a"
    listed = {"jobs": [{"id": post.rsplit("/", 1)[1], "title": TITLE, "jobUrl": post, "location": "Remote, US"}]}
    found = look(monkeypatch, {
        site: home(f"<a href='{jobs}'>Careers</a>", company=company),
        "https://api.ashbyhq.com/posting-api/job-board/maple-team": listed,
        post: page(title=TITLE, company="maplewick", location="Remote, US")}, website=site, company=company)
    assert_matched(found, post)


def test_a_board_that_another_page_of_the_company_had_shown_first(monkeypatch):
    """The usual careers search finds the same board first and refuses the short name (J-09). The website
    that JobRight names must still be able to accept it."""
    company, site = "Maplewick Health", "https://www.maplewickhealth.com/"
    careers_page = site + "careers"
    found = look(monkeypatch, {
        site: home(f"<a href='{careers_page}'>Careers</a>", company=company),
        careers_page: careers(company=company), **board(company="Maplewick")}, website=site, company=company)
    assert_matched(found, POST)


@pytest.mark.parametrize("changes", [
    dict(company="Northfield Harbor"),                          # another company with the same first word
    dict(company="Senate Credit"),                              # not the leading words
    dict(titles=("Senior Accountant",)),                        # another job
    dict(titles=(TITLE, TITLE)),                                # two equal openings: none is chosen
    dict(description="On behalf of our client, we are hiring. " + FULL_JD),      # written for another employer
    dict(posting=f"<h1>{TITLE}</h1>{NOTICE}" + page(title=TITLE, company=SHORT, location="Remote, US"))])
def test_the_other_checks_still_refuse_a_shorter_name(monkeypatch, changes):
    assert_jobright(look(monkeypatch, site_and_board(**changes)))


@pytest.mark.parametrize("place, matched", [("Boston, MA", True), ("Denver, CO", False), ("", False)])
def test_the_place_must_be_confirmed(monkeypatch, place, matched):
    text = "The work is done on-site only. " + FULL_JD.replace("remote work within the United States, ", "")
    found = look(monkeypatch, site_and_board(location=place, description=text), location="Boston, MA", alert=jobright(
        SITE, title=TITLE, company="Northfield Senate Credit Union", place="Boston, MA", text=text))
    assert_matched(found, POST) if matched else assert_jobright(found)


def test_a_general_word_alone_is_no_company_name(monkeypatch):
    company = "National Harbor Bank"
    found = look(monkeypatch, {SITE: home(company=company), CAREERS: careers(company=company),
                               **board(company="National")}, company=company)
    assert found.asked(POST) == 1
    assert_jobright(found)


def test_a_shorter_name_without_the_named_website_is_still_refused(monkeypatch):
    """The same board, found only by the search: nothing says that it is this company's."""
    found = look(monkeypatch, {**site_and_board()}, website=None, hits=[POST])
    assert found.asked(POST) == 1 and not requests_to(found, "www.nsfcu.org")
    assert_jobright(found)


def test_a_website_that_does_not_name_the_company_gives_no_exception(monkeypatch):
    found = look(monkeypatch, {SITE: home(company="Other Bank"), CAREERS: careers(company="Other Bank"),
                               **board(company=SHORT)})
    assert_jobright(found)
    assert found.asked(API) == 0


def test_the_save_refuses_a_short_name_without_the_board_that_was_checked():
    """The save reads the rule again from the fetched page. A changed or missing board is refused."""
    from datetime import datetime, timezone
    from src.enrich_jobs import _validate_official_identity_for_save, validate_description_update
    from src.enrichment import official_job_resolver as resolver, short_company_names
    from src.enrichment.job_identity import JobIdentityValidation
    job = dict(record_key="job1", title=TITLE, company_name="Northfield Senate Credit Union", location="Remote",
               apply_url="https://jobright.ai/jobs/info/1", source="jobright")
    read = extract_job_description_from_html(requested_url=POST, final_url=POST, http_status=200,
                                             html_text=page(title=TITLE, company=SHORT, location="Remote, US"))
    linked = short_company_names.LinkedBoard(SITE, CAREERS, "greenhouse", "nsfcujobs", "standard")
    right = resolver.OfficialJobResolutionResult(
        status=resolver.OFFICIAL_MATCHED_UNVERIFIED, official_job_url=None, official_url_source="ats",
        official_url_resolved_at=datetime.now(timezone.utc), official_url_confidence=0.9,
        official_url_validation_reason=short_company_names.ACCEPTED, resolved_title=TITLE, resolved_company=SHORT,
        resolved_location="Remote, US", description_result=read, linked_board=linked,
        identity_validation=JobIdentityValidation(
            accepted=True, confidence=0.9, title_similarity=1.0, company_similarity=0.5, occupation_match=True, reason=short_company_names.ACCEPTED))
    assert _validate_official_identity_for_save(job, read, right.identity_validation, right).accepted
    assert validate_description_update(job, read, right, right.identity_validation, True) is False       # never trusted
    for wrong in (None, replace(linked, account="another"), replace(linked, published_on="https://www.other.example/careers"),
                  replace(linked, website="https://www.linkedin.com/company/northfield")):
        changed = replace(right, linked_board=wrong)
        with pytest.raises(ValueError):
            _validate_official_identity_for_save(job, read, right.identity_validation, changed)
        with pytest.raises(ValueError):
            validate_description_update(job, read, changed, right.identity_validation, False)


# --- J-30: the Workday legal name in the posting check ---------------------------------------

ACCOUNT = "https://larkmoor.wd5.myworkdayjobs.com"
WORKDAY = ACCOUNT + "/en-US/External/job/Austin-TX/Senior-BI-Developer_R0005001"
DATA = ACCOUNT + "/wday/cxs/larkmoor/External/job/Senior-BI-Developer_R0005001"
ABOUT = "<p>Larkmoor of Avon makes kitchen tools.</p>" + FULL_JD


def workday(company="Larkmoor of Avon L P (Texas L P)", *, title="Senior BI Developer", place="Austin, TX", text=ABOUT,
            closed=False):
    return {"jobPostingInfo": {"title": title, "location": place, "country": {"descriptor": "United States of America"},
                               "jobDescription": text, "canApply": not closed, "posted": not closed},
            "hiringOrganization": {"name": company}}


def asked(answer, **fields):
    job = {**dict(record_key="w", title="Senior BI Developer", company_name="Larkmoor", location="Austin, TX",
                  source="linkedin", apply_url=WORKDAY), **fields}
    with web({DATA: answer}.__getitem__, []) as client:
        return BoardCheck(client).ask(WORKDAY, job)


def test_the_posting_check_reads_a_workday_legal_name_as_the_company():
    assert asked(workday()).state == OPEN


def test_a_workday_posting_with_a_legal_name_can_be_closed():
    assert asked(workday(closed=True)).state == CLOSED


@pytest.mark.parametrize("answer, fields", [
    (workday("Brindle Foods, Inc."), {}),                                   # another employer in the same account
    (workday(title="Office Manager"), {}),                                  # another job
    (workday(place="Denver, CO"), {}),                                      # another place
    (workday(text=FULL_JD, company="Texas Holdings L P"), {}),              # nothing names the company
    (workday(text="Our client, a leading bank, is hiring. " + ABOUT), {}),  # written for another employer
    (workday(), dict(company_name="Larkspur"))])                            # the account is not this company's
def test_the_rule_of_the_posting_check_is_not_wider(answer, fields):
    found = asked(answer, **fields)
    assert found.state == UNKNOWN and "another job or company" in found.reason


# --- J-31: HTTP 410 at one exact posting address ---------------------------------------------

EXACT = ["https://careers.larkmoor.example/global/en/job/R5040799/Staff-Data-Engineer",
         "https://careers.larkmoor.example/us/en/job/JP-006334899/Business-Intelligence-Analyst",
         "https://job-boards.greenhouse.io/acme/jobs/123", "https://www.linkedin.com/jobs/view/4505500001/"]
NOT_EXACT = ["https://careers.larkmoor.example/", "https://careers.larkmoor.example/careers",
             "https://careers.larkmoor.example/jobs/search?q=data", "https://careers.larkmoor.example/jobs/page/2",
             "https://careers.larkmoor.example/category/data-jobs/185/55856/1", "https://job-boards.greenhouse.io/acme",
             "https://careers.larkmoor.example/locations/92618/jobs", "https://careers.larkmoor.example/careers/data-engineer"]


@pytest.mark.parametrize("html", ["", "<title>Gone</title><h1>This page is gone</h1>"])
@pytest.mark.parametrize("url", EXACT)
def test_410_at_an_exact_posting_is_closed_and_404_is_not(url, html):
    gone = page_state(html, requested_url=url, final_url=url, http_status=410)
    assert gone.state == CLOSED and "410" in gone.notice
    assert page_state(html, requested_url=url, final_url=url, http_status=404).state == UNKNOWN


@pytest.mark.parametrize("url", NOT_EXACT)
def test_410_at_a_list_a_home_page_or_an_unclear_address_says_nothing(url):
    assert page_state("", requested_url=url, final_url=url, http_status=410).state == UNKNOWN


def test_410_after_a_redirect_away_from_the_posting_is_not_closed():
    for html in ("", "<h1>Gone</h1>"):
        for final in ("https://careers.larkmoor.example/", "https://job-boards.greenhouse.io/acme/jobs/999"):
            assert page_state(html, requested_url=EXACT[2] if "acme" in final else EXACT[0], final_url=final,
                              http_status=410).state in (UNKNOWN, POSSIBLY_CLOSED)


def test_a_block_page_with_410_says_nothing():
    html = "<title>Just a moment...</title><h1>Verify you are human</h1><p>Complete the captcha to continue.</p>"
    assert page_state(html, requested_url=EXACT[0], final_url=EXACT[0], http_status=410).state == UNKNOWN


def test_the_page_request_keeps_410_and_404_apart():
    with web({EXACT[0]: 410, EXACT[1]: 404}.__getitem__, []) as client:
        gone, missing = fetch_job_description(EXACT[0], client), fetch_job_description(EXACT[1], client)
    assert (gone.status, gone.page_state, missing.page_state) == ("fetch_error", CLOSED, UNKNOWN)


def test_a_verified_posting_that_answers_410_is_inactive_and_404_stays_unknown():
    job = actionable_job()
    for code, status in ((410, "INACTIVE"), (404, "UNKNOWN")):
        with web(lambda url: code, []) as client:                                                   # noqa: B023
            assert check_job(job, client).status == status


def test_410_closes_only_its_own_copy(db):  # noqa: F811
    """Another copy with an open page keeps the job, by the rules for copies of December 22."""
    from src.test_posting_check_answers import checked_cards
    for key, url in (("gone", EXACT[0]), ("other", "https://jobs.example/open")):
        add(key, company="Larkmoor", title="Staff Data Engineer", text=jd("larkmoor"), source=f"site-{key}")
        with database.get_connection() as connection:
            connection.execute("UPDATE raw_jobs SET apply_url = ? WHERE record_key = ?", [url, key])
    metrics = checked_cards(["gone", "other"], lambda url: 410 if url == EXACT[0] else 500)
    with database.get_connection() as connection:
        found = closed_jobs.states(connection, ["gone", "other"])
        assert stored(connection, "gone") == [(CLOSED,)]
    assert found["gone"]["copy_closed"] and not found["other"]["copy_closed"]
    assert not found["other"]["job_closed"] and metrics is not None


def test_the_log_shows_410_as_closed(journal):
    metrics, found = log_of(journal, [site_job("gone", EXACT[0], title="Staff Data Engineer"),
                                      site_job("lost", EXACT[1], title="Business Intelligence Analyst")],
                            {EXACT[0]: 410, EXACT[1]: 404})
    by_key = {line.record_key: line.text for line in found if line.record_key}
    assert "HTTP 410" in by_key["gone-0"] and "Posting: closed." in by_key["gone-0"]
    assert "HTTP 404" in by_key["lost-0"] and "(no answer)" in by_key["lost-0"]
    assert (metrics["closed"], metrics["no_answer"]) == (1, 1)


# --- J-32: the residency rules in the run log -------------------------------------------------

LIMIT = ("Remote candidates must reside in one of the following states: Arizona, Colorado, Delaware, Florida, Georgia, "
         "Illinois, Indiana, Kansas, Kentucky, Maryland, Michigan, Missouri, Montana, Nebraska, Nevada, New York, Ohio, "
         "Oklahoma, Pennsylvania, Tennessee, Texas, Virginia, or West Virginia")


@pytest.fixture
def states(db):  # noqa: F811
    candidate()
    for number, (key, text) in enumerate(dict(closed=LIMIT, removed=LIMIT, filtered=LIMIT, scored=LIMIT, open="").items()):
        title = "Software Engineer" if key == "filtered" else f"Data Engineer {key.capitalize()}"
        add(key, company=f"{key.capitalize()} Works", title=title, location="Remote", days=number + 1,
            text=f"This is a remote position. {text}.\n{jd(key)}")
    rule_matches("closed", "removed", "filtered", "scored", "open")
    act("removed", "removed")
    with configured("CA, US"):
        yield


def test_each_new_job_that_the_residency_rules_close_is_reported_with_its_sentence(states):
    from src.repositories import recommendation_repository as repo
    found = {job["record_key"]: job["residency_evidence"] for job in repo.load_residency_closed_jobs()}
    assert set(found) == {"closed", "scored"} and all("West Virginia" in sentence for sentence in found.values())
    queue = {job["record_key"] for job in repo.load_candidate_jobs(RESUME, None, 100, 0, reuse_any_model=True)}
    assert queue == {"open"}                                                            # no decision changed


def test_a_description_that_is_not_scored_still_counts_and_a_closed_job_does_not(states, monkeypatch):
    """The Jobs page reads the first one's description too. The second one is no longer in the New list."""
    from src import job_groups
    from src.repositories import recommendation_repository as repo
    monkeypatch.setattr(job_groups, "withheld_descriptions", lambda connection: {"closed"})
    monkeypatch.setattr(closed_jobs, "closed_records", lambda connection: {"scored"})
    assert [job["record_key"] for job in repo.load_residency_closed_jobs()] == ["closed"]


def test_a_job_that_is_open_to_the_configured_state_is_not_reported(states):
    from src.repositories import recommendation_repository as repo
    with configured("TX, US"):
        assert repo.load_residency_closed_jobs() == []


def test_the_log_line_holds_the_whole_sentence_and_keeps_a_saved_score(journal):
    closed = dict(record_key="closed", title="Data Engineer", company_name="Closed Works", source="linkedin",
                  residency_evidence=LIMIT)
    scored = dict(closed, record_key="scored", company_name="Scored Works")
    with rj.bound(journal):
        rj.set_results(scored, assessment=rj.HAD_SCORE)
        steps.residency_closed([closed, scored])
    journal.finish("completed")
    found = {line.record_key: line.text for line in lines(journal.directory, "11-ai-scoring") if line.record_key}
    assert set(found) == {"closed", "scored"}
    assert "closed to where you live by the posting's own words: 2." in lines(journal.directory, "11-ai-scoring")[-2].text
    assert all("INELIGIBLE" in text and LIMIT in text for text in found.values())
    summary = {line.record_key: line.text for line in lines(journal.directory, rj.SUMMARY) if line.record_key}
    assert "Assessment: already had a score" in summary["scored"]


def daily_run_with(monkeypatch, tmp_path):
    from src import daily_run, score_backlog
    from src import workflow_observability as obs
    from src.ui import daily_workflow_service as service
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "1")
    no_plan = ([], service.load_daily_enrichment_plan(resume_hash=RESUME, include_fresh_cohort=True)[1])
    monkeypatch.setattr(service, "run_email_ingestion", lambda: SimpleNamespace(inserted_jobs=5))
    monkeypatch.setattr(service, "load_daily_enrichment_plan", lambda **options: no_plan)      # no web requests here
    monkeypatch.setattr(score_backlog, "load_cached_profile", lambda **kwargs: object())
    monkeypatch.setattr(score_backlog, "load_cached_resume_text", lambda *args: "resume")
    monkeypatch.setattr(score_backlog, "run_dbt_build", lambda: None)
    sent = score_everything(monkeypatch, score_backlog)
    obs.cli("daily")(daily_run._steps)(SimpleNamespace(search_limit=100, skip_ats_search=True, score_limit=20))
    return sent, max((tmp_path / "runs").glob("run-*"), key=lambda path: path.stat().st_mtime)


def test_the_daily_run_writes_the_lines_and_scores_the_same_jobs(states, monkeypatch, tmp_path):
    sent, folder = daily_run_with(monkeypatch, tmp_path)
    found = {line.record_key: line.text for line in lines(folder, "11-ai-scoring") if line.record_key}
    assert sent == ["open"]
    assert "INELIGIBLE" in found["closed"] and "West Virginia" in found["closed"] and "INELIGIBLE" in found["scored"]
    assert "INELIGIBLE" not in found.get("open", "") and "removed" not in found and "filtered" not in found


def test_a_failure_of_this_report_never_stops_the_run(states, monkeypatch, tmp_path):
    from src.repositories import recommendation_repository as repo

    def broken():
        raise RuntimeError("made up")
    monkeypatch.setattr(repo, "load_residency_closed_jobs", broken, raising=False)
    sent, folder = daily_run_with(monkeypatch, tmp_path)
    assert sent == ["open"] and lines(folder, rj.SUMMARY)
