"""Run logs: saved whole with the run, downloadable, and plain words for jobs that wait."""
from __future__ import annotations

import dataclasses
import errno
from unittest.mock import MagicMock

import pytest

from src import run_summary, workflow_observability as obs
from src.test_consolidated_workflow import recording  # noqa: F401 (fixture)
from src.test_duplicate_jobs import add, db, jd  # noqa: F401 (fixture)
from src.test_host_pauses import Web, publishes, world  # noqa: F401 (fixture)
from src.test_p16_independent_budgets import new_job
from src.test_p5b_duplicate_identity import isolated_db  # noqa: F401 (fixture)
from src.test_p6b_similar_role_history import jobs_app  # noqa: F401 (fixture)
from src.ui import daily_workflow_service as service

LONG = tuple(f"line {n}" for n in range(1, 1001))


def diagnose(run, count):
    for n in range(count):
        run.event("diagnostic", source="linkedin", record=run.token("record", n),
                  detail={"kind": "Ownership", "http_status": 100 + n % 400, "candidates_found": n})


def saved(run, name="workflow"):
    """A step's file, all of its parts (J-07); the recorder's final report is in 14-finish."""
    from src import run_journal
    return "\n".join(run_journal.read_lines(run.directory, "14-finish" if name == "workflow" else name)) + "\n"


# --- 1. The daily log -------------------------------------------------------------------------

def test_a_daily_log_over_one_megabyte_is_saved_whole(recording):  # noqa: F811
    diagnose(recording, 8000)
    recording.finish()
    assert recording.consolidated_publication == "published", recording.problem
    text = recording.consolidated_log
    assert len(text.encode()) > obs.SUMMARY_LIMIT and text.count("\nOwnership | ") == 8000
    assert "Final workflow report" in text and "were cut" not in text
    # J-07: the report is in 14-finish; its candidate lines are in each step's own file instead.
    assert "Final workflow report" in saved(recording) and "Ownership" not in saved(recording)
    assert not (recording.directory / "workflow.log").exists()


def test_a_long_report_is_never_cut(recording, monkeypatch):  # noqa: F811
    monkeypatch.setattr(obs, "LOG_LIMIT", 40_000)
    diagnose(recording, 500)
    recording.finish()
    text = recording.consolidated_log
    kept = [int(line.split("candidates_found=")[1].split(" ")[0]) for line in text.splitlines() if line.startswith("Ownership")]
    assert kept == list(range(500)) and "were cut" not in text
    assert "Daily workflow | run_id=" in text and "Final workflow report" in text and "\nSearch | " in text


@pytest.mark.parametrize("error, reason", [
    (OSError(errno.ENOSPC, "No space left on device"), "No space left on device"),
    (ValueError("larger than the 16 MB limit"), "larger than the 16 MB limit"),
    (KeyError("x"), "KeyError: 'x'"),
])
def test_a_failed_save_keeps_its_reason(recording, monkeypatch, error, reason):  # noqa: F811
    from src import run_journal
    write = run_journal._Stream.write

    def fails(stream, data):
        if stream.stem == "14-finish" and b"final report" in data:
            raise error
        write(stream, data)
    monkeypatch.setattr(run_journal._Stream, "write", fails)
    recording.finish()
    assert recording.consolidated_publication == "failed" and reason in recording.problem


def test_reports_keep_their_own_limit(tmp_path):
    with pytest.raises(ValueError, match="1 MB"):
        obs._publish(tmp_path / "summary.json", b"x" * (obs.SUMMARY_LIMIT + 1))
    with pytest.raises(ValueError, match="16 MB"):
        obs._publish(tmp_path / "workflow.log", b"x" * (obs.LOG_LIMIT + 1))


def test_a_recorder_that_never_started_says_why(monkeypatch, tmp_path):
    monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "1")
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "file" / "telemetry"))
    run = obs.Workflow("daily")
    run.finish()
    assert run.consolidated_publication == "unavailable" and run.problem == "Not a directory"


# --- 2. The other logs in the run folder ------------------------------------------------------

def test_the_full_enrichment_log_is_saved_with_the_run(world, recording):  # noqa: F811
    """J-07: its lines are written to the step files while it works; no copy is saved at the end."""
    with obs.bind(recording):
        result = world(Web(pages=publishes(1)), [new_job(1), new_job(2)])
    assert len(result.log_lines) > 5 and not (recording.directory / "enrichment.log").exists()
    selection = saved(recording, "03-selection")
    assert "Turn 1 of 2: work on this job starts" in selection and "Turn 2 of 2" in selection
    assert "Company site: Opened https://acmeanalytics1.com/" in saved(recording, "04-company-site")
    assert (recording.directory / "04-company-site.log").stat().st_mode & 0o777 == 0o600


def test_a_log_that_cannot_be_saved_never_fails_the_run(recording, monkeypatch):  # noqa: F811
    from src import run_journal
    monkeypatch.setattr(run_journal._Stream, "write",
                        lambda *args: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left on device")))
    with obs.bind(recording):
        obs.save_run_log("enrichment", LONG)                    # its lines are already in the step files
        run_journal.note("a line", step="05-ats")
    assert any("No space left on device" in problem for problem in recording.journal.problems)
    obs.save_run_log("enrichment", LONG)                        # no run is being recorded: nothing to do


def test_a_long_log_is_never_cut_it_goes_on_in_parts(tmp_path, monkeypatch):
    from src import run_journal
    monkeypatch.setattr(obs, "LOG_LIMIT", 2_000)
    obs._publish_parts(tmp_path, "ingestion", "\n".join(LONG) + "\n")
    assert len(run_journal.parts(tmp_path, "ingestion")) > 3
    assert list(run_journal.read_lines(tmp_path, "ingestion")) == list(LONG)


# --- 3. Download ------------------------------------------------------------------------------

def test_the_screen_shows_the_end_and_the_download_has_everything():
    from src.ui.run_logs import show_log
    st = MagicMock()
    show_log(st, "enrichment", LONG, place="results", file_name="enrichment.log")
    (shown,), _ = st.code.call_args
    assert shown.splitlines() == list(LONG[-300:])
    assert "last 300 of 1,000 lines" in st.caption.call_args[0][0]
    (label,), options = st.download_button.call_args
    assert label == "Download description enrichment log" and options["on_click"] == "ignore"
    assert options["data"].decode().splitlines() == list(LONG) and options["file_name"] == "enrichment.log"
    st = MagicMock()
    show_log(st, "enrichment", LONG[:300], place="results")
    assert not st.caption.called and st.download_button.called
    st = MagicMock()
    show_log(st, "enrichment", (), place="results")
    assert not st.method_calls


def downloads(block):
    return {button.proto.label: button.proto for button in block.get("download_button")}


def summary_of(kind, **values):
    counts = {field.name: 0 for field in dataclasses.fields(kind)
              if field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING}
    return kind(**{**counts, **values})


@pytest.fixture
def telemetry(monkeypatch, tmp_path):
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "1")
    monkeypatch.setattr(run_summary, "folder", lambda: tmp_path / "runs")
    monkeypatch.setattr("src.actionability.refresh_daily", lambda jobs, guard=None: {"checks": 0})


def press(app, label):
    app = next(button for button in app.sidebar.button if button.label == label).click().run()
    assert not app.exception
    return app


def test_every_log_can_be_downloaded_from_the_results_and_from_operations(isolated_db, jobs_app, monkeypatch, telemetry):  # noqa: F811
    from src.ui.daily_workflow_service import EnrichmentSummary, IngestionSummary, UiBacklogSummary

    def step(name, kind, **values):
        def run(**options):
            obs.save_run_log(name, LONG)
            return summary_of(kind, log_lines=LONG, **values)
        return run
    monkeypatch.setattr(service, "run_email_ingestion", step("ingestion", IngestionSummary))
    monkeypatch.setattr(service, "run_description_enrichment", step("enrichment", EnrichmentSummary))
    monkeypatch.setattr(service, "run_unscored_job_backlog", step("scoring", UiBacklogSummary, resume_hash="r"))
    app = press(jobs_app(), "Ingest, enrich and score")
    every = {f"Download {name} log" for name in ("email ingestion", "description enrichment", "AI scoring", "daily workflow")}
    results = {label: proto for block in (*app.status, app.tabs[0]) for label, proto in downloads(block).items()}
    # December 30: the zip at the top of the page replaces the daily workflow and AI scoring boxes of a run that has one.
    assert every - {"Download AI scoring log", "Download daily workflow log"} <= results.keys()
    assert not {"Download AI scoring log", "Download daily workflow log"} & results.keys()
    assert any(label.startswith("Download all logs (zip, ") for label in downloads(app.main))
    operations = downloads(app.tabs[-1])
    assert any(label.startswith("Download all logs (zip, ") for label in operations)
    assert "Download 00-summary · Summary" in operations
    assert all(proto.ignore_rerun for proto in [*results.values(), *operations.values()])

    app = jobs_app()                                            # as after a restart
    operations = downloads(app.tabs[-1])
    assert any(label.startswith("Download all logs (zip, ") for label in operations) and not downloads(app.tabs[0])
    assert all(len(code.value.splitlines()) <= 300 for code in app.tabs[-1].code)


def test_the_saved_scoring_log_can_be_downloaded(isolated_db, jobs_app, monkeypatch):  # noqa: F811
    from datetime import datetime, timezone
    run = MagicMock(completed_at=datetime(2026, 12, 23, tzinfo=timezone.utc), log_lines=LONG)
    monkeypatch.setattr("src.scoring_run_repository.load_latest_scoring_run", lambda **options: run)
    assert downloads(jobs_app().main)["Download AI scoring log"].ignore_rerun


def test_the_app_says_why_the_daily_log_was_not_saved(isolated_db, jobs_app, monkeypatch, telemetry):  # noqa: F811
    from src import run_journal
    monkeypatch.setattr(run_journal._Stream, "write",
                        lambda *args: (_ for _ in ()).throw(OSError(errno.ENOSPC, "No space left on device")))
    monkeypatch.setattr(service, "run_email_ingestion", lambda: summary_of(service.IngestionSummary, log_lines=LONG))
    monkeypatch.setattr(service, "run_description_enrichment", lambda **options: summary_of(service.EnrichmentSummary, log_lines=LONG))
    monkeypatch.setattr(service, "run_unscored_job_backlog",
                        lambda **options: summary_of(service.UiBacklogSummary, log_lines=LONG, resume_hash="r"))
    app = press(jobs_app(), "Ingest, enrich and score")
    warnings = [warning.value for warning in app.warning]
    assert any(text.startswith("The daily workflow log was not saved: ") and "No space left on device" in text
               for text in warnings)
    assert any(text.startswith("The log of this run is incomplete: ") for text in warnings)


# --- 4. Plain words ---------------------------------------------------------------------------

def report(status="incomplete", reason=None, remaining_eligible=0, **postings):
    names = ("pending_paid_search", "provider_deferred", "host_cooldown", "rate_limit", "manual_limit", "persistence_error", "unfinished")
    counts = {**dict.fromkeys(names, 0), **postings}
    return dict(status=status, stop_reason=reason, remaining_eligible=remaining_eligible, continuation_warning=False,
                postings={**counts, "remaining": sum(counts.values())})


@pytest.mark.parametrize("coverage, text, failed", [
    (report("complete"), "complete", False),
    (report(pending_paid_search=26, host_cooldown=16), "26 jobs wait for a search, 16 for a limited site", False),
    (report(pending_paid_search=1), "1 job waits for a search", False),
    (report(provider_deferred=2, manual_limit=3), "2 jobs wait for the search provider, 3 for a later run", False),
    (report(host_cooldown=2, persistence_error=1), "2 jobs wait for a limited site, 1 could not be saved", True),
    (report(persistence_error=1), "1 job could not be saved", True),
    (report("interrupted", "time_limit", unfinished=4), "the time limit was reached, 4 jobs wait for a later run", False),
    (report("interrupted", "global_rate_limit", rate_limit=4),
     "several sites limited us, so the run stopped early, 4 jobs wait for a later run", True),
    (report(remaining_eligible=None), "the jobs still waiting could not be counted", True),
])
def test_plain_words_for_jobs_that_wait(coverage, text, failed):
    from src.enrichment.queue_coverage import something_failed, status_text
    assert (status_text(coverage), something_failed(coverage)) == (text, failed)


@pytest.mark.parametrize("counts, state", [(dict(pending_paid_search=26, host_cooldown=16), "complete"),
                                           (dict(persistence_error=1), "error")])
def test_waiting_jobs_are_not_an_error_on_screen(isolated_db, jobs_app, monkeypatch, telemetry, counts, state):  # noqa: F811
    monkeypatch.setattr(service, "run_description_enrichment", lambda **options: summary_of(
        service.EnrichmentSummary, log_lines=(), queue_coverage=report(**counts)))
    app = press(jobs_app(), "Enrich descriptions")
    (box,) = app.status
    assert box.state == state
    if state == "complete":
        assert box.label == "Description enrichment: 26 jobs wait for a search, 16 for a limited site"
    assert "incomplete" not in " ".join([box.label, *(part.value for part in box.markdown), *(part.value for part in box.json)]).lower()


def test_the_logs_use_the_same_words(world, recording):  # noqa: F811
    with obs.bind(recording):
        result = world(Web(), [new_job(1), new_job(2)], budget=0)
    recording.finish()
    assert result.queue_coverage["postings"]["pending_paid_search"] == 2
    words = "2 jobs wait for a search"
    assert f"Enrichment coverage / status={words}" in saved(recording)
    assert words in result.log_lines[-1] and "incomplete" not in result.log_lines[-1]


# --- 5. Search --------------------------------------------------------------------------------

def search(app, text):
    app = next(box for box in app.tabs[0].text_input if box.key == "jobs-search").set_value(text).run()
    assert not app.exception
    return app


def titles(tab):
    return [heading.value for heading in tab.subheader][1:]


def test_the_search_also_filters_the_waiting_tab(db, jobs_app):  # noqa: F811
    for n in range(30):
        add(f"w{n}", company=f"Company {n:02}", title=f"Data Engineer {n:02}", days=n % 9 + 1)
    add("sony", company="Sony Electronics", title="Senior Data Engineer", days=3)
    add("full", company="Sony Electronics", title="Data Engineer Billing", text=jd("full"))
    app = jobs_app()
    waiting = app.tabs[1]
    assert len(titles(waiting)) == 25
    app = next(box for box in waiting.number_input if box.key == "waiting-page").set_value(2).run()
    app = search(app, "SONY data")
    assert titles(app.tabs[1]) == ["Senior Data Engineer"] and titles(app.tabs[0]) == ["Data Engineer Billing"]
    assert any('"SONY data"' in caption.value for caption in app.tabs[1].caption)
    app = search(app, "data engineer")
    assert next(box for box in app.tabs[1].number_input if box.key == "waiting-page").value == 1
    app = search(app, "")
    assert len(titles(app.tabs[1])) == 25 and not any("search box" in caption.value for caption in app.tabs[1].caption)


def test_a_search_before_the_jobs_are_loaded_says_so(isolated_db, jobs_app):  # noqa: F811
    app = jobs_app()
    app.session_state["show_saved_jobs"] = False
    app = search(app.run(), "sony")
    for tab in app.tabs[:2]:
        assert any(info.value.startswith("Load your jobs first") for info in tab.info)
    assert not any("No jobs match" in info.value for info in app.tabs[0].info)
    assert not any("found here" in caption.value for caption in app.tabs[0].caption)
