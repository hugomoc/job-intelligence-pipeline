"""J-11, second half: nothing is spent on a New job far from home (user decision, December 29, 2026).

He will not relocate. The Jobs page already hides such a job; now it is not searched, not sent to
JSearch and not scored either. The page and the queues read it the same way, from every copy of the
job, again in each run. Offline: scratch databases, made-up answers, and no AI.
"""
from datetime import datetime, timedelta, timezone
import re
from types import SimpleNamespace

import httpx
import pytest

from src import daily_run, database, drain_enrichment_backlog, enrich_jobs, run_summary, score_backlog
from src.drain_scoring_backlog import drain_scores
from src.enrichment import jsearch_copies
from src.repositories import recommendation_repository as repo
from src.score_jobs_ai import load_candidate_jobs as command_line_jobs
from src.test_duplicate_jobs import RESUME, act, add, candidate, db, isolated_db, jd, rule_matches, snapshot  # noqa: F401
from src.test_far_jobs_hidden import names, switch, text
from src.test_host_pauses import Web, world  # noqa: F401 (fixture)
from src.test_jsearch_copies import KEY, Api, listing
from src.test_location_order import _resume
from src.test_p16_independent_budgets import seed_attempt
from src.test_p6b_similar_role_history import jobs_app  # noqa: F401 (fixture)
from src.ui import daily_workflow_service as service
from src.ui import job_recommendation_service

PLAN = service.load_daily_enrichment_plan        # the page fixture replaces it
FAR = "New York, NY (Hybrid)"
# Every place that must still be searched and scored, and two that must not.
KEPT = {"Remote": "Remote - US", "Near": "San Diego, CA (Hybrid)", "Untyped": "San Diego, CA", "Unclear": "Hybrid",
        "Farcity": "Denver, CO"}
SKIPPED = {"Hybridfar": FAR, "Onsitefar": "Charlotte, NC (On-site)"}


@pytest.fixture
def home(monkeypatch):
    """The address on the resume, which a test can change."""
    def live_at(header):
        monkeypatch.setattr("src.candidate_location._active_resume_text",
                            lambda resume_hash, *args: _resume(header) if resume_hash else None)
    live_at("San Diego, CA 92101")
    return live_at


def job(name, place, *, described=True, key=None, **fields):
    add(key or name, company=f"{name} Company", title=f"Data Engineer {name}", location=place,
        text=jd(name) if described else None, **fields)


def seed_places(described):
    for name, place in {**KEPT, **SKIPPED}.items():
        job(name, place, described=described)
    if described:
        rule_matches(*KEPT, *SKIPPED)


def to_score(**options):
    return {job["record_key"] for job in repo.load_candidate_jobs(RESUME, None, 100, 0, reuse_any_model=True, **options)}


def to_search():
    return {job["record_key"] for job in PLAN(resume_hash=RESUME)[0]}


def far_on_the_page():
    return {row["record_key"] for row in snapshot() if row["far_from_home"]}


# ---------------------------------------------------------------- the queues
def test_far_jobs_are_not_searched_and_the_plan_counts_them(db, home):  # noqa: F811
    seed_places(described=False)
    selected, stats = service.load_daily_enrichment_plan(resume_hash=RESUME, include_fresh_cohort=True)
    assert {job["record_key"] for job in selected} == set(KEPT)
    assert stats["far_from_home"] == len(SKIPPED) and stats["runnable"] == len(KEPT)
    assert far_on_the_page() == set(SKIPPED)
    assert {key for keys in stats["fresh_cohort"].values() for key in keys}.isdisjoint(SKIPPED)


def test_far_jobs_are_not_scored_or_screened(db, home):  # noqa: F811
    seed_places(described=True)
    assert to_score() == set(KEPT)
    assert {job["record_key"] for job in repo.load_unscreened_job_eligibility_candidates(RESUME, 100)} == set(KEPT)
    assert {job["record_key"] for job in command_line_jobs(100, 0, RESUME)} == set(KEPT)
    status = service.load_scoring_backlog_status(RESUME, 0)
    assert (status.unscored_candidates, status.far_from_home) == (len(KEPT), len(SKIPPED))


@pytest.mark.parametrize("described", [True, False])
def test_a_copy_that_offers_remote_brings_the_job_back(db, home, described):  # noqa: F811
    queue = to_score if described else to_search
    job("Wanted", FAR, described=described, days=3)
    if described:
        rule_matches("Wanted")
    assert queue() == set() and far_on_the_page() == {"Wanted"}
    job("Wanted", "New York, NY (Hybrid, remote optional)", described=described, key="copy", source="builtin")
    if described:
        rule_matches("Wanted", "copy")
    assert len(queue()) == 1 and far_on_the_page() == set()
    with database.get_connection() as connection:
        connection.execute("DELETE FROM raw_jobs WHERE record_key = 'copy'")
    assert queue() == set() and far_on_the_page() == {"Wanted"}


def test_a_copy_outside_the_queue_still_counts(db, home):  # noqa: F811
    """The remote copy cannot be scored itself (no text, no rule match), and the far one can."""
    job("Wanted", FAR, days=3)
    rule_matches("Wanted")
    assert to_score() == set()
    job("Wanted", "New York, NY (Hybrid, remote optional)", described=False, key="copy", source="builtin")
    assert to_score() == {"Wanted"}
    assert to_score(record_keys=("Wanted",)) == {"Wanted"}


def test_the_queues_read_a_repeated_posting_as_the_page_does(db, home):  # noqa: F811
    """The page shows one record of a posting that was sent twice. The queues use the same one."""
    for described_place, other_place in ((FAR, "Remote"), ("Remote", FAR)):
        with database.get_connection() as connection:
            connection.execute("DELETE FROM raw_jobs")
        job("Twice", described_place, key="first", days=4)
        job("Twice", other_place, described=False, key="second", days=1)
        with database.get_connection() as connection:
            connection.execute("UPDATE raw_jobs SET source_job_id = '77', apply_url = 'https://linkedin.example/77'")
        rule_matches("first", "second")
        shown, = snapshot()
        assert shown["record_key"] == "first" and shown["far_from_home"] is (described_place == FAR)
        assert to_score() == (set() if shown["far_from_home"] else {"first"})


def test_without_a_home_in_the_resume_nothing_is_skipped(db, home):  # noqa: F811
    home("[EMAIL REDACTED]")
    seed_places(described=True)
    job("Waitingfar", FAR, described=False)
    assert to_score() == {*KEPT, *SKIPPED} and "Waitingfar" in to_search()
    home("New York, NY 10001")                                      # another home: decided again, nothing was saved
    assert "Hybridfar" in to_score() and "Near" not in to_score()


def test_a_database_without_a_resume_skips_nothing(db, home):  # noqa: F811
    from src.candidate_assessments import initialize, register_candidate
    job("Waitingfar", FAR, described=False)
    with database.get_connection() as connection:
        assert repo.queue_resume_hash(connection) == RESUME
        initialize(connection)
        for person in ("One", "Two"):                                # nobody is selected
            register_candidate(connection, person, "Example")
        assert repo.queue_resume_hash(connection) == "" and repo.queue_resume_hash(connection, RESUME) == RESUME
        connection.execute("DELETE FROM candidates")
        connection.execute("DROP TABLE resume_profiles")
        assert repo.queue_resume_hash(connection) == ""
    assert {job["record_key"] for job in drain_enrichment_backlog.load_queue()} == {"Waitingfar"}


def test_applied_and_removed_jobs_do_not_change(db, home):  # noqa: F811
    for name, status in (("Applied", "applied"), ("Removed", "removed")):
        job(name, FAR)
        act(name, status)
    rows = {row["record_key"]: row["application_status"] for row in snapshot()}
    assert rows == {"Applied": "applied", "Removed": "removed"}
    assert service.load_daily_enrichment_plan(resume_hash=RESUME)[1].get("far_from_home", 0) == 0


# ---------------------------------------------------------------- the commands and the work by hand
def test_the_description_drain_leaves_them_out_and_a_forced_run_does_not(db, home):  # noqa: F811
    seed_places(described=False)
    assert {job["record_key"] for job in drain_enrichment_backlog.load_queue()} == set(KEPT)
    forced = enrich_jobs.load_jobs_to_enrich(limit=100, minimum_words=80, source=None, retry_failed=False, force=True,
                                             resume_hash=RESUME)
    assert {job["record_key"] for job in forced} == {*KEPT, *SKIPPED}


def score_everything(monkeypatch, module):
    """Replace the AI. Returns the records it was asked about."""
    asked = []

    def score(*args, **kwargs):
        asked.append((kwargs.get("job") or args[1])["record_key"])
        return SimpleNamespace(record_key=asked[-1], overall_score=80, recommendation="review",
                               analysis=SimpleNamespace(confidence="high"))
    monkeypatch.setattr(module, "score_resume_against_job", score)
    monkeypatch.setattr(module, "save_job_score", lambda **kwargs: None)
    return asked


def test_the_scoring_drain_never_asks_about_them(db, home):  # noqa: F811
    seed_places(described=True)
    asked = []
    report = drain_scores(RESUME, profile=object(), delay=0, emit=lambda line: None, max_attempts=20,
                          score=lambda **call: asked.append(call["job"]["record_key"]), save=lambda **call: None)
    assert sorted(set(asked)) == sorted(KEPT) and report["starting_eligible_unscored"] == len(KEPT)
    assert report["far_from_home"] == len(SKIPPED)


def test_one_far_job_can_still_be_scored_by_hand(db, home, monkeypatch):  # noqa: F811
    candidate()
    job("Wanted", FAR)
    monkeypatch.setattr(job_recommendation_service, "load_cached_profile", lambda *args: object())
    monkeypatch.setattr("src.score_jobs_ai.load_cached_resume_text", lambda *args: "resume")
    asked = score_everything(monkeypatch, job_recommendation_service)
    job_recommendation_service.rescore_saved_job("Wanted", RESUME)
    assert asked == ["Wanted"]


# ---------------------------------------------------------------- the daily run and the page
def test_the_daily_run_spends_nothing_on_them(world, db, home, monkeypatch):  # noqa: F811
    """Emails (replaced), descriptions, JSearch and scoring in one run, with every request recorded."""
    for name, place in (("Searchnear", KEPT["Near"]), ("Searchfar", FAR), ("Listednear", "San Diego, CA"), ("Listedfar", FAR)):
        job(name, place, described=False)
    for name, place in (("Scorenear", KEPT["Near"]), ("Scorefar", FAR)):
        job(name, place)
    recent = datetime.now(timezone.utc) - timedelta(days=1)
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET discovered_at = ?", [recent])
    for name in ("Listednear", "Listedfar"):                         # their site refused us after a finished search
        seed_attempt(name, status="blocked", http_status=403, official_status="OFFICIAL_NOT_FOUND",
                     official_source="search", official_at=recent, attempted_at=recent)
    rule_matches("Scorenear", "Scorefar")

    web, listings = Web(), Api(listing(employer_name="Nobody"))

    def client(*args, **kwargs):
        made = enrich_jobs.create_http_client()
        made._transport, made._mounts = httpx.MockTransport(web), {}
        return made
    monkeypatch.setattr(service, "create_http_client", client)
    monkeypatch.setenv("JSEARCH_API_KEY", KEY)
    monkeypatch.setattr(jsearch_copies, "_client", lambda: httpx.Client(transport=httpx.MockTransport(listings)))
    monkeypatch.setattr(service, "run_email_ingestion", lambda: SimpleNamespace(inserted_jobs=6))
    monkeypatch.setattr(score_backlog, "load_cached_profile", lambda **kwargs: object())
    monkeypatch.setattr(score_backlog, "load_cached_resume_text", lambda *args: "resume")
    monkeypatch.setattr(score_backlog, "run_dbt_build", lambda: None)
    asked = score_everything(monkeypatch, score_backlog)

    daily_run._steps(SimpleNamespace(search_limit=100, skip_ats_search=True, score_limit=20))

    requests = " ".join(web.sent).casefold()
    assert "searchnear" in requests and not re.search("(search|score|listed)far", requests)
    assert [query.split()[2] for query in listings.queries] == ["Listednear"]
    assert asked == ["Scorenear"]
    run, = run_summary.saved_runs()
    assert run["far_from_home"] == {"searches": 3, "google_listings": 1, "scoring": 1}
    shown = Screen()
    run_summary.render(shown, run)
    assert ("Skipped because they are far from home: 3 jobs for descriptions and links, "
            "1 for Google job listings, 1 for AI scoring") in shown.lines


class Screen:
    """Keeps every line that ``render`` writes."""
    def __init__(self):
        self.lines = []

    def columns(self, count):
        return [self] * count

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.lines.append(args[0]) if args and isinstance(args[0], str) else None


def test_an_older_saved_run_has_no_such_line():
    shown = Screen()
    run_summary.render(shown, dict(started="2026-12-24T10:00:00+00:00", finished="2026-12-24T10:05:00+00:00", why="Done."))
    assert not any("far from home" in line for line in shown.lines)


def test_a_far_card_does_not_say_that_it_waits():
    from src.ui.job_links import automatic_recovery_applies
    from src.ui.job_pipeline_state import derive_job_pipeline_state
    waiting = dict(title="Data Engineer", application_status="new", description_state="NEEDS_ENRICHMENT")
    for far, label in ((False, "Awaiting enrichment"), (True, "Not searched: far from home")):
        assert derive_job_pipeline_state(dict(waiting, far_from_home=far)).label == label
        assert automatic_recovery_applies(dict(waiting, far_from_home=far)) is not far
    ranked = derive_job_pipeline_state(dict(waiting, far_from_home=True, enrichment_queue_rank=1))
    assert not any("queue position" in name for name, _ in ranked.details)
    applied = dict(waiting, far_from_home=True, application_status="applied")
    assert derive_job_pipeline_state(applied).label == "Awaiting enrichment"


def test_what_the_jobs_page_hides_is_what_the_queues_skip(db, jobs_app, home):  # noqa: F811
    seed_places(described=True)
    job("Waitingfar", FAR, described=False)
    job("Waitingnear", KEPT["Near"], described=False)
    app = jobs_app()
    assert names(app) == set(KEPT) == to_score()
    assert names(app, 1) == {"Waitingnear"} and to_search() & {"Waitingnear", "Waitingfar"} == {"Waitingnear"}
    assert "2 jobs far from home are hidden" in text(app)
    switch(app).set_value(True).run()
    assert names(app) == {*KEPT, *SKIPPED} and names(app, 1) == {"Waitingnear", "Waitingfar"}
