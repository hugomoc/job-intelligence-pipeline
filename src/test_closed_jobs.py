"""Closed jobs: what a page says, whole-job effects, my own mark, the lists and the daily recheck.

Every page is a saved file in ``test_fixtures/closed_jobs`` (constructed, not a real capture) or
the saved employer posting in ``test_fixtures/r2_employer_provenance``. Nothing is requested.
"""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from src import closed_jobs, database, enrich_jobs
from src.actionability import Settings, refresh
from src.enrichment.closed_notice import CLOSED, OPEN, POSSIBLY_CLOSED, UNKNOWN, PageState, closed_sentence, page_state, saved_text_state
from src.enrichment.job_description import extract_job_description_from_html, fetch_job_description
from src.repositories import recommendation_repository as repo
from src.test_duplicate_jobs import (  # noqa: F401 (fixtures)
    NOW, OLD, RESUME, act, add, cards, db, isolated_db, jd, jobs_app, scoring_keys, search_keys, snapshot, stored_groups,
)
from src.ui.job_copies import closed_note, matches_status

PAGES = Path("test_fixtures/closed_jobs")
JOB = "https://careers.northwind.example/jobs/4711"
SITE = "https://careers.northwind.example"
EMPLOYER = "https://job-boards.greenhouse.io/northwind/jobs/4711"


def saved(name):
    return (PAGES / name).read_text()


def read(name, requested=JOB, final=None, status=200):
    return page_state(saved(name), requested_url=requested, final_url=final or requested, http_status=status, now=NOW)


# --- 1 and 2: the notice, and whether it is about this job -------------------------------

@pytest.mark.parametrize("name, where", [
    ("closed_near_title.html", "near the title"), ("closed_banner.html", "banner"),
    ("closed_replaces_apply.html", "in place of Apply"), ("closed_main_message.html", "main message"),
    ("closed_past_end_date.html", "end date"),
])
def test_a_notice_about_this_job_closes_it(name, where):
    found = read(name)
    assert (found.state, found.where) == (CLOSED, where) and found.notice


@pytest.mark.parametrize("name", [
    "open.html", "open_future_end_date.html", "open_similar_jobs_closed.html", "open_notice_in_footer_script_hidden.html",
    "open_conditional_wording.html", "open_notice_deep_in_text.html",
])
def test_other_jobs_footers_scripts_hidden_text_and_conditions_are_ignored(name):
    assert read(name).state == OPEN


def test_a_saved_real_open_posting_is_open():
    html = Path("test_fixtures/r2_employer_provenance/bask-posting.html").read_text()
    assert page_state(html, requested_url=JOB).state in (OPEN, UNKNOWN) and not closed_sentence("Apply for this job")


@pytest.mark.parametrize("text", [
    "No longer accepting applications", "This job has closed.", "This job has expired", "This position has been filled.",
    "This job posting has been removed by the employer.", "This listing is no longer available.", "Applications are now closed",
])
def test_the_phrase_list(text):
    assert closed_sentence(text)


@pytest.mark.parametrize("text", [
    "If this job is closed, see our other openings.", "Is this job no longer available?", "Some jobs have expired.",
    "Applications are accepted until the position is filled.", "This role is closed to agencies.",
    "We are not accepting candidates residing in the following states: Alaska.", "This role is filled with challenges.",
])
def test_wording_that_is_not_a_notice(text):
    assert not closed_sentence(text)


# --- 3 and 8: redirects, blocks, sign-in pages and errors ---------------------------------

@pytest.mark.parametrize("name, final, expected", [
    ("listing_without_notice.html", SITE + "/", POSSIBLY_CLOSED), ("listing_with_notice.html", SITE + "/", CLOSED),
    ("listing_without_notice.html", SITE + "/jobs/search?q=data", POSSIBLY_CLOSED),
    ("listing_other_job_closed.html", SITE + "/jobs/search?q=data", POSSIBLY_CLOSED),
])
def test_a_redirect_needs_a_notice_to_be_closed(name, final, expected):
    assert read(name, final=final).state == expected


@pytest.mark.parametrize("name, expected", [("different_job.html", POSSIBLY_CLOSED), ("different_job_with_notice.html", CLOSED)])
def test_a_redirect_to_a_different_job(name, expected):
    assert read(name, EMPLOYER, "https://job-boards.greenhouse.io/northwind/jobs/9900").state == expected


def test_an_alert_link_that_opens_its_job_page_is_an_ordinary_redirect():
    assert read("open.html", "https://alerts.example/click/abc", EMPLOYER).state == OPEN


@pytest.mark.parametrize("name, status", [
    ("not_found_without_notice.html", 404), ("sign_in.html", 200), ("blocked.html", 200), ("closed_banner.html", 403),
    ("closed_banner.html", 429), ("closed_banner.html", 503),
])
def test_a_block_sign_in_page_or_error_alone_is_unknown(name, status):
    assert read(name, status=status).state == UNKNOWN


def test_an_error_page_with_a_notice_is_closed_and_a_timeout_is_unknown():
    assert read("closed_main_message.html", status=404).state == CLOSED

    def timeout(request):
        raise httpx.ReadTimeout("offline", request=request)
    with httpx.Client(transport=httpx.MockTransport(timeout)) as client:
        assert closed_jobs.reading({"title": "Data Engineer"}, fetch_job_description(JOB, client)).state == UNKNOWN


def test_every_page_opened_for_a_job_carries_its_state():
    closed = extract_job_description_from_html(JOB, JOB, 200, saved("closed_near_title.html"))
    assert closed.page_state == CLOSED and closed.page_notice == "No longer accepting applications"
    with web({JOB: ("closed_main_message.html", 404)}) as client:
        assert fetch_job_description(JOB, client).page_state == CLOSED


# --- Records ---------------------------------------------------------------------------

def web(pages, requests=None):
    """A client that only knows these saved pages: {url: file or (file, status)}."""
    def handler(request):
        url = str(request.url)
        if requests is not None:
            requests.append(url)
        entry = pages[url]
        name, status = (entry, 200) if isinstance(entry, str) else entry
        return httpx.Response(status, text=saved(name), headers={"content-type": "text/html"})
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def copy_of(key, source="linkedin", *, url=None, text="shared", days=5, title="Data Engineer"):
    add(key, "Northwind Health", title, "Los Angeles, CA", text=jd(text) if text else None, days=days, source=source)
    url = url or f"https://{source}.example/jobs/{key}"
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET apply_url = ? WHERE record_key = ?", [url, key])
    return url


def employer_page(key, url=EMPLOYER):
    with database.get_connection() as connection:
        connection.execute("""INSERT INTO job_enrichment_attempts (record_key, source, requested_url, status, description_word_count,
            attempt_count, last_attempted_at, official_url_status, official_job_url, verified_posting_key,
            verified_posting_key_source, verified_posting_key_trust)
            VALUES (?, 'linkedin', ?, 'enriched', 260, 1, ?, 'FOUND_VERIFIED', ?, 'greenhouse:4711', 'official_found_verified',
            'trusted')""", [key, url, NOW, url])


def saw(key, url, state, notice="This job has closed.", at=NOW):
    from src import job_groups
    job_groups.refresh()
    with database.get_connection() as connection:
        closed_jobs.record_page(connection, key, url, PageState(state, notice), now=at)


def state_of(key, at=NOW):
    from src import job_groups
    job_groups.refresh()
    with database.get_connection() as connection:
        return closed_jobs.states(connection, now=at).get(key, closed_jobs.DEFAULTS)


def counts():
    with database.get_connection() as connection:
        return tuple(connection.execute(f"SELECT count(*) FROM {name}").fetchone()[0]
                     for name in ("raw_jobs", "job_enrichment_attempts", "application_status"))


# --- 4: my Closed button -----------------------------------------------------------------

def test_my_mark_covers_every_copy_and_undo_restores_it(db):  # noqa: F811
    copy_of("a")
    copy_of("b", "builtin")
    snapshot()
    before = counts()
    change = closed_jobs.mark_closed("b", NOW)
    assert change.saved and all(change.overlays[key]["job_closed"] for key in "ab")
    assert state_of("a")["job_closed_note"] == "Closed by you"
    assert not closed_jobs.undo_mark(change).overlays["a"]["job_closed"]
    assert not state_of("b")["job_closed"] and counts() == before


def test_closed_never_replaces_applied(db):  # noqa: F811
    copy_of("a")
    copy_of("b", "builtin")
    act("a", "applied", days=1)
    snapshot()
    assert not closed_jobs.mark_closed("b", NOW).saved
    saw("a", "https://linkedin.example/jobs/a", CLOSED)
    saw("b", "https://builtin.example/jobs/b", CLOSED)
    (card,) = cards().values()
    assert card["application_status"] == "applied" and card["job_closed"]
    assert matches_status(card, "Applied") and not matches_status(card, "Closed")
    with database.get_connection() as connection:
        assert connection.execute("SELECT record_key, status FROM application_status").fetchall() == [("a", "applied")]


def test_not_closed_stands_against_a_page_and_keeps_its_warning(db):  # noqa: F811
    url = copy_of("a")
    saw("a", url, CLOSED)
    assert state_of("a")["job_closed"]
    assert not closed_jobs.reopen("a", NOW).overlays["a"]["job_closed"]
    saw("a", url, CLOSED, at=NOW + timedelta(days=1))
    assert not state_of("a")["job_closed"] and state_of("a")["job_possibly_closed"]


# --- 5: which copies a closed page covers ------------------------------------------------

def test_the_verified_employer_page_closes_every_copy(db):  # noqa: F811
    copy_of("a")
    copy_of("b", "builtin")
    employer_page("a")
    saw("a", EMPLOYER, CLOSED)
    assert state_of("a")["job_closed"] and state_of("b")["job_closed"]
    assert "the employer's page" in state_of("b")["job_closed_note"]
    saw("a", EMPLOYER, OPEN, "", NOW + timedelta(hours=1))
    assert not state_of("b")["job_closed"]


def test_one_job_site_closes_only_its_copy_unless_no_usable_link_is_left(db):  # noqa: F811
    first = copy_of("a")
    second = copy_of("b", "builtin")
    saw("a", first, CLOSED)
    assert not state_of("a")["job_closed"] and state_of("a")["copy_closed"] and not state_of("b")["copy_closed"]
    saw("b", second, CLOSED)
    assert state_of("a")["job_closed"] and state_of("b")["job_closed"]


@pytest.mark.parametrize("protected", [
    "https://www.ziprecruiter.com/km/AAA", "https://lensa.com/cgw/abc", "https://cts.indeed.com/v3/abc"])
def test_a_protected_link_is_not_a_usable_link_and_is_never_opened(db, protected):  # noqa: F811
    first = copy_of("a")
    copy_of("b", "ziprecruiter", url=protected)
    saw("a", first, CLOSED)
    assert state_of("b")["job_closed"]                  # the only usable link says closed
    copy_of("only", "lensa", url=protected, title="Payroll Accountant", text="payroll")
    row = {job["record_key"]: job for job in snapshot()}["only"]
    assert closed_note(row).startswith("Not checked")
    assert run_recheck(["only"], {})[1] == []           # any request would fail: no page is known


def test_an_unproven_link_is_not_evidence(db):  # noqa: F811
    url = copy_of("a", "glassdoor")
    job = {"record_key": "a", "title": "Data Engineer", "company_name": "Northwind Health", "apply_url": url, "link_unproven": True,
           "opened_job_pages": [(url, extract_job_description_from_html(url, url, 200, saved("closed_banner.html")))]}
    closed_jobs.record_enrichment_pages(job)
    assert not state_of("a")["copy_closed"]


def test_an_inconclusive_check_never_reopens(db):  # noqa: F811
    url = copy_of("a")
    copy_of("same page", url=url)
    saw("a", url, CLOSED)
    for later, state in enumerate((UNKNOWN, POSSIBLY_CLOSED), 1):
        saw("a", url, state, at=NOW + timedelta(days=later))
        assert state_of("a")["job_closed"]
    saw("a", url, OPEN, "", NOW + timedelta(days=3))
    assert not state_of("a")["job_closed"]


# --- 1, 3 and 6: enrichment, lists, scoring and searches ---------------------------------

def enriched(key, name, final=None, status=200):
    url = f"https://linkedin.example/jobs/{key}"
    result = extract_job_description_from_html(url, final or url, status, saved(name))
    job = {"record_key": key, "source": "linkedin", "title": "Data Engineer", "company_name": "Northwind Health",
           "apply_url": url, "opened_job_pages": [(url, result)]}
    enrich_jobs.save_enrichment_attempt(job, result)


def test_enrichment_stores_the_closed_state_and_the_job_leaves_new_scoring_and_searches(db):  # noqa: F811
    copy_of("scored")
    copy_of("searched", title="Payroll Accountant", text=None)
    copy_of("kept", title="Analytics Engineer", text="kept")
    enriched("scored", "closed_near_title.html")
    plan = {job["record_key"]: job for job in enrich_jobs.load_jobs_to_enrich(
        limit=50, minimum_words=80, source=None, retry_failed=True, force=False, resume_hash=RESUME)}
    assert not enrich_jobs.skip_automatic_enrichment_dispatch(plan["searched"], {})
    saw("searched", "https://linkedin.example/jobs/searched", CLOSED)
    rows = {row["record_key"]: row for row in snapshot()}
    assert rows["scored"]["job_closed"] and "No longer accepting applications" in closed_note(rows["scored"])
    assert [matches_status(rows["scored"], name) for name in ("New", "Closed", "All", "Applied")] == [False, True, True, False]
    assert matches_status(rows["kept"], "New") and not matches_status(rows["kept"], "Closed")
    assert "scored" not in scoring_keys() and "searched" not in search_keys(inventory_only=True, deduplicate=False)
    assert enrich_jobs.skip_automatic_enrichment_dispatch(plan["searched"], {})


def test_the_closed_state_is_saved_before_scoring_reads_the_job(db):  # noqa: F811
    from src.test_duplicate_jobs import rule_matches
    copy_of("a")
    rule_matches("a")
    assert scoring_keys() == {"a"}
    enriched("a", "closed_banner.html")
    assert scoring_keys() == set()


@pytest.mark.parametrize("page, closed", [("closed_near_title.html", True), ("open.html", False)])
def test_the_page_opened_by_an_enrichment_run_closes_the_job(monkeypatch, page, closed):
    """The whole enrichment batch, with stand-ins for the network. The alert link is read last, as before."""
    from src.test_p16_independent_budgets import (
        Source, disposable_enrichment_database, enrichment_world, new_job, run_batch, seed)

    class SavedPage(Source):
        def __call__(self, url, client, **kwargs):
            super().__call__(url, client)
            return extract_job_description_from_html(url, url, 200, saved(page).replace("Northwind Health", "Acme Analytics 1"))
    jobs = [new_job(1, title="Data Engineer")]
    with disposable_enrichment_database(), enrichment_world(monkeypatch, SavedPage()) as world:
        seed(jobs)
        run_batch(world, jobs, budget=5)
        assert world.source.fetched
        with database.get_connection() as connection:
            assert closed_jobs.closed_records(connection) == ({"job1"} if closed else set())


def test_possibly_closed_stays_visible(db):  # noqa: F811
    copy_of("a")
    enriched("a", "listing_without_notice.html", "https://linkedin.example/")
    (row,) = snapshot()
    assert not row["job_closed"] and closed_note(row) == "Possibly closed" and matches_status(row, "New")


def test_existing_closed_employer_pages_are_taken_over_once(db):  # noqa: F811
    import json
    from src.actionability import SCHEMA
    copy_of("a")
    employer_page("a")
    with database.get_connection() as connection:
        connection.execute(SCHEMA)
        connection.execute("INSERT INTO job_actionability VALUES ('a', 'INACTIVE', ?, 'closed', 'greenhouse:4711', ?, ?, ?)",
                           [NOW.isoformat(), EMPLOYER, Settings().context,
                            json.dumps({"evidence_source": "fetched_posting_closed_state"})])
    assert state_of("a")["job_closed"]


# --- Descriptions saved before pages were checked ----------------------------------------

NOTICE = "No longer accepting applications"


def with_notice(key, notice=NOTICE, *, saved_days=4, text="shared", place="top", **fields):
    """A copy alerted 5 days ago whose saved description, read ``saved_days`` ago, holds a notice."""
    url = copy_of(key, text=text, **fields)
    body = jd(text)
    description = {"top": f"Data Engineer\nNorthwind Health\n{notice}\nReport this job\n{body}",
                   "own line": f"{body}\n{notice}\nMore about the team",
                   "inside": f"{body}\nThe team is friendly. {notice} Lunch is provided daily.",
                   "other jobs": f"{body}\nSimilar jobs\nPayroll Accountant\n{notice}"}[place]
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = ?, description_updated_at = ? WHERE record_key = ?",
                           [description, NOW - timedelta(days=saved_days), key])
    return url


@pytest.mark.parametrize("place, state, where", [
    ("top", CLOSED, "near the start"), ("own line", CLOSED, "own line"), ("inside", POSSIBLY_CLOSED, "inside the text"),
    ("other jobs", UNKNOWN, "")])
def test_where_a_notice_sits_in_a_saved_description(place, state, where):
    body = "Build data pipelines with SQL and Python. " * 20
    text = {"top": f"Data Engineer\nThis job has closed.\n{body}", "own line": f"{body}\n  This job has closed.  \nBenefits",
            "inside": f"{body}\nWe are a small team. This job has closed. Read on.",
            "other jobs": f"{body}\nSimilar jobs\nPayroll Accountant\nThis job has closed."}[place]
    found = saved_text_state(text)
    assert (found.state, found.where) == (state, where) and bool(found.notice) == (state != UNKNOWN)


def test_saved_descriptions_use_the_same_phrase_list():
    for text in ("If this job is closed, see our other openings.", "This role is closed to agencies.", "", None):
        assert saved_text_state(text).state == UNKNOWN


def test_a_saved_notice_closes_the_job_on_the_day_it_was_saved(db):  # noqa: F811
    with_notice("a")
    copy_of("kept", title="Analytics Engineer", text="kept")
    before = counts(), descriptions()
    rows = {row["record_key"]: row for row in snapshot()}
    assert rows["a"]["job_closed"] and rows["a"]["job_closed_at"] == NOW - timedelta(days=4)
    assert NOTICE in closed_note(rows["a"]) and matches_status(rows["a"], "Closed") and matches_status(rows["kept"], "New")
    assert scoring_keys() == set() and (counts(), descriptions()) == before


def descriptions():
    with database.get_connection() as connection:
        return connection.execute("SELECT record_key, description, description_updated_at FROM raw_jobs ORDER BY 1").fetchall()


def test_a_saved_notice_inside_a_paragraph_is_only_possibly_closed(db):  # noqa: F811
    with_notice("a", "This job has closed.", place="inside")
    (row,) = snapshot()
    assert closed_note(row) == "Possibly closed" and matches_status(row, "New")


def test_a_saved_notice_closes_only_its_copy_while_another_link_is_usable(db):  # noqa: F811
    with_notice("a")
    copy_of("b", "builtin")
    assert not state_of("a")["job_closed"] and state_of("a")["copy_closed"] and not state_of("b")["copy_closed"]


def test_a_saved_employer_description_closes_every_copy(db):  # noqa: F811
    with_notice("a")
    copy_of("b", "builtin")
    employer_page("a")
    with database.get_connection() as connection:
        connection.execute("UPDATE job_enrichment_attempts SET final_url = official_job_url")
    assert state_of("b")["job_closed"] and "employer" in state_of("b")["job_closed_note"]


@pytest.mark.parametrize("change", [
    "status = 'resolution_rejected'", "reused_description = true", "final_url = 'https://elsewhere.example/jobs/9'",
    "final_url = official_job_url, description_hash = 'the text of an earlier page', official_url_status = 'OFFICIAL_NOT_FOUND'"])
def test_a_text_of_another_page_is_not_evidence_for_the_wrong_link(db, change):  # noqa: F811
    with_notice("a")
    employer_page("a")
    with database.get_connection() as connection:
        connection.execute(f"UPDATE job_enrichment_attempts SET {change}")
    state = state_of("a")
    assert not state["job_closed"] and state["copy_closed"] is False


def test_a_saved_description_of_an_unproven_link_is_skipped(db):  # noqa: F811
    with_notice("a", source="glassdoor")
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET discovered_at = ? WHERE record_key = 'a'", [OLD["glassdoor"]])
    assert stored_groups()["a"]["unproven"] and state_of("a") == closed_jobs.DEFAULTS


def test_a_text_the_user_pasted_is_skipped(db, monkeypatch):  # noqa: F811
    from src import description_attachment
    with_notice("a")
    monkeypatch.setattr(description_attachment, "active_attachment_record_keys", lambda connection: {"a"})
    assert state_of("a") == closed_jobs.DEFAULTS


def test_applied_wins_over_a_saved_notice(db):  # noqa: F811
    with_notice("a")
    act("a", "applied")
    (row,) = snapshot()
    assert matches_status(row, "Applied") and not matches_status(row, "Closed")


@pytest.mark.parametrize("page, closed", [("open.html", False), ("closed_banner.html", True), ("blocked.html", False)])
def test_an_alert_after_the_saved_description_gives_one_check_instead(db, page, closed):  # noqa: F811
    url = with_notice("a", saved_days=6)                # alerted 5 days ago, after the description was saved
    (row,) = snapshot()
    assert not row["job_closed"] and matches_status(row, "New") and row["saved_check_due"]
    _, requests = run_recheck(["a"], {url: page}, recommended=False)
    assert requests == [url] and state_of("a")["job_closed"] is closed
    assert run_recheck(["a"], {}, NOW + timedelta(days=3), recommended=False)[1] == []


def test_an_alert_for_another_copy_after_the_saved_description_also_prevents_closing(db):  # noqa: F811
    url = with_notice("a")
    copy_of("again", url=url, days=1)
    state = state_of("a")
    assert not state["job_closed"] and state["saved_check_due"]


def test_a_job_with_a_stored_page_check_keeps_it(db):  # noqa: F811
    url = with_notice("a")
    copy_of("b", url=url)
    with database.get_connection() as connection:
        closed_jobs.record_page(connection, "b", url, PageState(OPEN), now=NOW)
    assert not state_of("a")["job_closed"]


@pytest.mark.parametrize("employer_url, closed", [(EMPLOYER, False), ("", True)])
def test_only_an_employer_check_that_opened_a_page_counts_as_stored(db, employer_url, closed):  # noqa: F811
    from src.actionability import SCHEMA
    with_notice("a")
    with database.get_connection() as connection:
        connection.execute(SCHEMA)
        connection.execute("INSERT INTO job_actionability VALUES ('a', 'UNKNOWN', ?, 'inconclusive', '', ?, '', '{}')",
                           [NOW.isoformat(), employer_url])
    assert state_of("a")["job_closed"] is closed


def test_saved_descriptions_are_read_only_once(db):  # noqa: F811
    copy_of("a")
    assert not state_of("a")["job_closed"]
    with_notice("later", title="Analytics Engineer", text="later")
    assert not state_of("later")["job_closed"]
    with database.get_connection() as connection:
        assert closed_jobs.read_saved_descriptions(connection) == {} and "" not in closed_jobs.states(connection)


def test_not_closed_brings_a_saved_notice_back(db):  # noqa: F811
    with_notice("a")
    copy_of("same link", url="https://linkedin.example/jobs/a")
    snapshot()
    assert state_of("a")["job_closed"]
    assert not any(state["job_closed"] for state in closed_jobs.reopen("same link").overlays.values())
    assert all(matches_status(row, "New") for row in snapshot())


# --- 6 and 7: the recheck ----------------------------------------------------------------

def run_recheck(keys, pages, at=NOW, recommended=True, **options):
    jobs = [job for job in repo.prepare_job_display(snapshot()) if job["record_key"] in keys]
    for job in jobs if recommended else ():
        job.update(has_current_complete_ai_assessment=True, ai_score=90, recommendation="apply")
    requests = []
    with (pytest.MonkeyPatch.context() as clock, web(pages, requests) as client,
          database.get_connection() as connection):
        clock.setattr(closed_jobs, "_now", lambda: at)      # the check's time, not today's
        metrics = refresh(jobs, connection, client, Settings(**options), at)
    return metrics, requests


def test_recommended_new_jobs_are_rechecked_once_in_24_hours(db):  # noqa: F811
    url = copy_of("a")
    metrics, requests = run_recheck(["a"], {url: "open.html"})
    assert metrics["job_site_checks"] == 1 and set(requests) == {url}
    assert run_recheck(["a"], {}, NOW + timedelta(hours=23))[1] == []
    metrics, _ = run_recheck(["a"], {url: "closed_banner.html"}, NOW + timedelta(hours=25))
    assert metrics["closed"] == 1 and state_of("a")["job_closed"]
    assert run_recheck(["a"], {}, NOW + timedelta(hours=60))[1] == []       # closed: no longer rechecked


def test_at_most_25_jobs_are_checked_per_run_and_the_rest_come_next(db):  # noqa: F811
    urls = {copy_of(f"job{i:02}", title=f"Data Engineer {name}", text=f"text {i}"): "open.html"
            for i, name in enumerate("Alpha Bravo Coral Delta Ember Flint Grove Haven Ivory Jade Karma Lotus Maple Noble Ocean Pearl "
                                     "Quartz River Stone Tiger Umber Velvet Willow Xenon Yellow Zephyr Amber Birch Cedar Dune".split())}
    keys = [url.rsplit("/", 1)[1] for url in urls]
    first, one = run_recheck(keys, urls)
    second, two = run_recheck(keys, urls, NOW + timedelta(minutes=5))
    assert first["job_site_checks"] == 25 and first["deferred"] == 5 and second["job_site_checks"] == 5
    assert set(one) | set(two) == set(urls) and not set(one) & set(two)


def test_applied_and_removed_jobs_are_not_rechecked(db):  # noqa: F811
    copy_of("a")
    act("a", "applied")
    assert run_recheck(["a"], {})[1] == []


@pytest.mark.parametrize("page, closed", [("open.html", False), ("closed_banner.html", True), ("blocked.html", True)])
@pytest.mark.parametrize("how", ["same link", "new link", "mine"])
def test_a_newer_alert_triggers_a_new_check(db, page, closed, how):  # noqa: F811
    url = copy_of("a", days=5)
    if how != "mine":
        saw("a", url, CLOSED, at=NOW - timedelta(days=3))
    else:
        snapshot()
        closed_jobs.mark_closed("a", NOW - timedelta(days=3))
    assert run_recheck(["a"], {})[1] == []              # no newer alert: nothing to check
    newer = copy_of("again", url=url if how == "same link" else None, days=1)
    # The job stays closed until the check, unless the alert brought a link that was never seen closed.
    assert state_of("a")["closed_check_due"] and state_of("a")["job_closed"] is (how != "new link")
    metrics, requests = run_recheck(["a", "again"], {url: page, newer: page})
    if how == "new link" and page == "blocked.html":
        closed = False                                  # a block is Unknown: the new link is not known to be closed
    assert requests[0] == newer and state_of("a", NOW + timedelta(hours=1))["job_closed"] is closed
    assert run_recheck(["a", "again"], {}, NOW + timedelta(hours=2))[1] == []


# --- The app -----------------------------------------------------------------------------

def test_the_app_has_the_button_undo_and_filter(db, jobs_app):  # noqa: F811
    copy_of("a", days=1)
    copy_of("b", "builtin", days=1)
    copy_of("mine", title="Analytics Engineer", text="mine", days=1)
    act("mine", "applied")
    app = jobs_app()
    (key,) = [button.key for button in app.button if str(button.key).startswith("closed-")]     # none on the applied job
    status = next(box for box in app.selectbox if box.label == "Status" and box.key is None)
    assert status.options == ["All", "New", "Applied", "Removed", "Closed"]
    app.button(key=key).click().run()
    assert not app.exception and any("marked closed" in item.value for item in app.success)
    assert not [button for button in app.button if button.key == key]
    next(box for box in app.selectbox if box.label == "Status" and box.key is None).set_value("Closed").run()
    assert [button.label for button in app.button if str(button.key).startswith("reopen-")] == ["Not closed"]
    app.button(key="closed-undo").click().run()
    assert not app.exception and not [button for button in app.button if str(button.key).startswith("reopen-")]
    next(box for box in app.selectbox if box.label == "Status" and box.key is None).set_value("New").run()
    assert [button for button in app.button if button.key == key] and not state_of("a")["job_closed"]
