"""One run at a time, a locked database, and runs that a crash left "running".

Offline, on a temporary database; "another process" is a real one.
December 23, 2026: two clicks on "Score unscored jobs" started two runs, and the second broke
in finish_scoring_run() because the first run's dbt process had the database open.
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import duckdb
import pytest
from streamlit.testing.v1 import AppTest

from src import database, run_lock, run_summary, scoring_run_repository
from src.repositories import recommendation_repository
from src.test_daily_workflow_service import disposable_enrichment_database
from src.ui import daily_workflow_service as service, job_recommendation_service

ROOT = Path(__file__).resolve().parents[1]
APP = str(ROOT / "streamlit_app.py")
RUN_BUTTONS = ["Ingest emails", "Enrich descriptions", "Score unscored jobs", "Ingest, enrich and score",
               "Check current postings"]


@pytest.fixture
def db(tmp_path, monkeypatch):
    with disposable_enrichment_database():
        monkeypatch.setattr(run_lock, "lock_path", lambda: tmp_path / "jobs.lock")
        monkeypatch.setattr(run_summary, "folder", lambda: tmp_path / "runs")
        yield Path(database.DATABASE_PATH)
    run_lock.release()


@contextmanager
def another_process(code, *arguments):
    """Runs until the block ends; ready once it has printed a line."""
    process = subprocess.Popen([sys.executable, "-c", code, *map(str, arguments)], cwd=ROOT, text=True,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert process.stdout.readline().strip() == "ready"
        yield process
    finally:
        process.kill()
        process.communicate()


def database_opened_elsewhere(path):
    return another_process("import duckdb, sys\nc = duckdb.connect(sys.argv[1])\nprint('ready', flush=True)\n"
                           "sys.stdin.read()", path)


@contextmanager
def app_world(**services):
    metrics = recommendation_repository.reviewable_job_metrics([])
    metrics.update(raw_jobs=0, exact_postings=0, enrichment_attempts={})
    with patch.object(recommendation_repository, "load_all_jobs", return_value=[]), \
            patch.object(recommendation_repository, "load_pipeline_operation_metrics", return_value=metrics), \
            patch("src.actionability.refresh_daily", return_value={"checks": 0}), \
            patch.multiple(service, **{"load_scoring_backlog_status":
                                       lambda *a, **k: service.ScoringBacklogStatus("test-resume", 0, 0, ()), **services}):
        yield


def open_app():
    app = AppTest.from_file(APP, default_timeout=60)
    app.session_state["resume_hash"] = "test-resume"
    app.run()
    assert not app.exception, str(app.exception)
    return app


def click(app, label):
    next(button for button in app.button if button.label == label).click().run()
    assert not app.exception, str(app.exception)
    return app


def warnings(app):
    return [item.value for item in app.warning]


# --- One run at a time -------------------------------------------------------------------

class Held:
    """A run in another tab: another thread of this app that has the lock."""

    def __enter__(self):
        self.stop, ready = threading.Event(), threading.Event()

        def run():
            assert run_lock.acquire()
            ready.set()
            self.stop.wait(30)
        self.thread = threading.Thread(target=run)
        self.thread.start()
        assert ready.wait(10)
        return self

    def __exit__(self, *_):
        self.stop.set()
        self.thread.join()


@pytest.mark.parametrize("label", RUN_BUTTONS)
def test_a_click_during_a_run_says_so_and_starts_nothing(db, label):
    started = []
    names = ("run_email_ingestion", "run_description_enrichment", "run_unscored_job_backlog")
    with app_world(**{name: lambda *a, _name=name, **k: started.append(_name) for name in names}), Held():
        app = click(open_app(), label)
        assert warnings(app) == ["A run is already in progress"] and started == []


def test_only_one_of_many_simultaneous_clicks_gets_the_lock(db):
    together, results = threading.Barrier(8), []

    def click_once():
        together.wait()
        results.append(run_lock.acquire())
        together.wait()                              # every tab is still there while the others try
    threads = [threading.Thread(target=click_once) for _ in range(8)]
    [thread.start() for thread in threads], [thread.join() for thread in threads]
    assert sorted(results) == [False] * 7 + [True]


def test_a_tab_that_broke_off_does_not_block_the_app(db):
    thread = threading.Thread(target=run_lock.acquire)       # ended without giving the lock back
    thread.start(), thread.join()
    assert run_lock.running_since() is None
    assert run_lock.acquire()


def test_a_crashed_app_does_not_block_the_next_one(db, tmp_path):
    code = ("import sys\nfrom pathlib import Path\nfrom src import run_lock\n"
            "run_lock.lock_path = lambda: Path(sys.argv[1])\nassert run_lock.acquire()\n"
            "print('ready', flush=True)\nsys.stdin.read()")
    before = datetime.now(timezone.utc) - timedelta(seconds=1)
    with another_process(code, tmp_path / "jobs.lock"):
        assert not run_lock.acquire()                        # another window of the app is running
        assert before <= run_lock.running_since() <= datetime.now(timezone.utc)
    assert run_lock.running_since() is None                  # killed: nothing to clean up
    assert run_lock.acquire()


@pytest.mark.parametrize("error", [service.DailyWorkflowError("broken"), RuntimeError("broken"), None])
def test_the_lock_is_free_after_a_run_even_a_failed_one(db, error):
    seen = []

    def ingest():
        seen.append(run_lock.running_since())
        raise error or service.DailyWorkflowError("x")
    with app_world(run_email_ingestion=ingest):
        app = open_app()
        next(button for button in app.button if button.label == "Ingest emails").click().run()
        assert seen[0] is not None and run_lock.running_since() is None
        next(button for button in app.button if button.label == "Ingest emails").click().run()
        assert len(seen) == 2 and warnings(app).count(run_lock.MESSAGE) == 0


def test_a_second_click_does_not_stop_the_daily_run_that_is_going(db, tmp_path, monkeypatch):
    """Streamlit stops the first script at its next st call when the same tab is clicked again."""
    from streamlit.runtime.pages_manager import PagesManager
    from streamlit.runtime.state import SessionState, SafeSessionState  # noqa: F401
    from streamlit.testing.v1.local_script_runner import LocalScriptRunner
    from unittest.mock import MagicMock
    monkeypatch.setattr("streamlit.runtime.runtime.Runtime._instance", MagicMock())
    script = tmp_path / "app.py"
    script.write_text(
        "import streamlit as st\nfrom src import run_lock\nfrom src.test_one_run_at_a_time import STEPS\n"
        "def steps():\n    with st.status('Working'):\n        STEPS.first()\n        st.write('first done')\n"
        "    STEPS.log.append('second')\n    st.write('second done')\n"
        "assert run_lock.acquire()\nrun_lock.run_to_the_end(steps)\nst.write('page')\nSTEPS.log.append('page')\n")
    STEPS.log = []
    runner = LocalScriptRunner(str(script), SafeSessionState(SessionState(), lambda: None), PagesManager(str(script)))

    def first():
        STEPS.log.append("first")
        runner.request_stop()                                # what the second click does
    STEPS.first = first
    runner.run()
    assert STEPS.log == ["first", "second"]                  # the run finished; only its page was replaced
    assert run_lock.running_since() is None


STEPS = SimpleNamespace(log=[], first=None)


def test_the_whole_daily_run_is_one_run_in_its_own_thread(db):
    seen = []

    def step(result):
        def run(*args, **kwargs):
            seen.append((threading.current_thread().name, run_lock.running_since()))
            return result
        return run
    ingested = service.IngestionSummary(0, 0, 0, 0, 0, 0, ())
    with app_world(run_email_ingestion=step(ingested), run_description_enrichment=step(None),
                   run_unscored_job_backlog=step(None)):
        # The made-up enrichment result breaks the page on purpose: its error must still end the run.
        app = open_app()
        next(button for button in app.button if button.label == "Ingest, enrich and score").click().run()
        assert app.exception
    assert [name for name, _ in seen] == ["job-run"] * 2 and len({since for _, since in seen}) == 1 and seen[0][1]
    assert run_lock.running_since() is None


# --- The database is locked by another process ---------------------------------------------

def run_scoring(**options):
    return service.run_unscored_job_backlog("test-resume", 5, 0, **options)


def scored(**_):
    return SimpleNamespace(resume_hash="test-resume", model_name="fixture", candidates_selected=1, already_scored=0,
                           scores_saved=1, jobs_failed=0, gemini_scores_saved=1, openai_scores_saved=0,
                           quota_exhausted=False, dbt_was_run=True)


def rows():
    with database.get_connection() as connection:
        return connection.execute("SELECT status, scores_saved FROM scoring_runs").fetchall()


def test_a_run_waits_for_the_other_process_and_then_saves(db, monkeypatch):
    opened = database_opened_elsewhere(db)
    pauses = []

    def pause(seconds):
        pauses.append(seconds)
        if len(pauses) == 3:
            opened.__exit__(None, None, None)

    def score(**options):
        opened.__enter__()
        return scored()
    monkeypatch.setattr(service, "score_backlog", score)
    monkeypatch.setattr(database.time, "sleep", pause)
    assert run_scoring().scores_saved == 1
    assert len(pauses) >= 3 and rows() == [("completed", 1)]


class Clock:
    now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    made = Clock()
    monkeypatch.setattr(database, "time", made, raising=False)
    return made


def test_after_60_seconds_the_run_says_what_is_wrong(db, monkeypatch, clock):
    with database_opened_elsewhere(db):
        with pytest.raises(service.DailyWorkflowError) as caught:
            run_scoring()
        assert str(caught.value) == database.LOCKED_MESSAGE and 60 <= clock.now < 62


def test_the_message_replaces_the_traceback_in_the_app(db, monkeypatch, clock):
    """The save at the end of the run, and everything the page reads after it."""
    elsewhere = database_opened_elsewhere(db)

    def score(**options):
        elsewhere.__enter__()
        return scored()
    monkeypatch.setattr(service, "score_backlog", score)
    try:
        with app_world():
            app = click(open_app(), "Score unscored jobs")
    finally:
        elsewhere.__exit__(None, None, None)
    assert [item.value for item in app.error] == [database.LOCKED_MESSAGE]
    assert 60 <= clock.now < 62                              # one wait, not one for each later read
    assert rows() == [("running", 0)]
    assert scoring_run_repository.load_latest_scoring_run().status == "interrupted"


def test_the_page_itself_waits_and_then_explains(db, clock):
    with app_world(), database_opened_elsewhere(db):         # first read: the candidate
        app = AppTest.from_file(APP, default_timeout=60).run()
        assert not app.exception and [item.value for item in app.error] == [database.LOCKED_MESSAGE]


def test_a_locked_database_in_the_sidebar_is_explained_too(db, clock):
    def status(*args, **kwargs):
        database.get_connection()
    with app_world(load_scoring_backlog_status=status), database_opened_elsewhere(db):
        app = AppTest.from_file(APP, default_timeout=60).run()
        assert not app.exception and [item.value for item in app.error] == [database.LOCKED_MESSAGE]


def test_other_database_errors_are_not_retried(db, monkeypatch, clock):
    def broken(path):
        raise duckdb.IOException("disk is broken")
    with database.waiting_for_lock():
        monkeypatch.setattr(database.duckdb, "connect", broken)
        with pytest.raises(duckdb.IOException, match="disk is broken"):
            database.get_connection()
    assert clock.now == 0


def test_dbt_waits_too_when_the_app_has_the_database_open(monkeypatch, clock):
    locked = SimpleNamespace(returncode=1, stdout='IO Error: Could not set lock on file "jobs.duckdb"', stderr="")
    answers = [locked, locked, SimpleNamespace(returncode=0, stdout="", stderr="")]
    monkeypatch.setattr(job_recommendation_service.subprocess, "run", lambda *a, **k: answers.pop(0))
    monkeypatch.setattr(job_recommendation_service, "time", clock, raising=False)
    job_recommendation_service.run_dbt_build()
    assert answers == [] and clock.now > 0
    answers[:] = [SimpleNamespace(returncode=1, stdout="a model is wrong", stderr="")]
    with pytest.raises(job_recommendation_service.JobRecommendationServiceError):
        job_recommendation_service.run_dbt_build()


# --- A run that a crash left "running" -------------------------------------------------------

def test_a_run_left_running_by_a_crash_is_shown_as_interrupted(db):
    scoring_run_repository.start_scoring_run("test-resume", "score_unscored")
    assert scoring_run_repository.load_latest_scoring_run().status == "interrupted"
    with app_world():
        app = open_app()
    assert any("Status: interrupted" in item.value for item in app.caption)
    with Held():                                             # a later run does not bring it back to life
        time.sleep(0.01)
        assert scoring_run_repository.load_latest_scoring_run().status == "interrupted"
        scoring_run_repository.start_scoring_run("test-resume", "score_unscored")
        assert scoring_run_repository.load_latest_scoring_run().status == "running"
    assert rows() == [("running", 0)] * 2                    # only shown so: no stored row is rewritten


def test_an_enrichment_run_that_was_cut_off_is_shown_as_interrupted(db):
    run_summary.RunSummary(selected=3, search_limit=5)
    (run,) = run_summary.saved_runs()
    assert run_summary.why_text(run) == run_summary.INTERRUPTED and "interrupted" in run_summary.INTERRUPTED
    with app_world():
        app = open_app()
    assert any(run_summary.INTERRUPTED in item.value for item in app.markdown)
    with Held():
        run_summary.RunSummary(selected=3, search_limit=5)
        assert run_summary.why_text(run_summary.saved_runs()[0]) == run_summary.STILL_RUNNING
