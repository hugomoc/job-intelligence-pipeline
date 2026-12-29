"""The screen of the job board search: checkbox, flag, boxes, button, lock and "Filtered out".

The real page with a made-up database and a made-up search: nothing is requested.
"""
import sys
from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src import daily_run, database, run_lock, run_summary
from src.ats_search import boards, run as board_search, settings, store
from src.test_one_run_at_a_time import app_world, db, open_app  # noqa: F401
from src.test_streamlit_labels import compact_card_app
from src.ui import daily_workflow_service as service, job_board_search

DAILY = "Ingest, enrich and score"


def report(**changes):
    row = dict(searched="2026-12-24 to 2026-12-25", search_failed=False, found=3, removed={"role": 1}, waiting=0,
               already=0, updated=1, new=1, problems={})
    return board_search.Report(credits={"tavily": 4, "serper": 0}, boards_read=2,
                               sites={"lever": row}, **changes)


@pytest.fixture
def steps(db, monkeypatch):  # noqa: F811
    """The page with recorded steps instead of real ones."""
    made = []

    def step(name, result):
        def run(*args, **options):
            made.append((name, options))
            return result
        return run
    ingestion = service.IngestionSummary(**{field: 0 if "int" in str(kind) else () for field, kind in
                                            service.IngestionSummary.__annotations__.items()})
    enrichment = SimpleNamespace(
        run_summary=None, rate_limit_guard=None, queue_coverage={}, recovery_record_keys=None, source_outcomes={}, queue_statistics={},
        log_lines=(), stopped_for_time_budget=False, elapsed_seconds=0.0,
        **{name: 0 for name in (
            "jobs_processed descriptions_updated jobs_selected eligible_for_enrichment never_attempted previously_attempted"
            " search_requests search_request_limit search_cache_hits paid_search_deferred rate_limit_deferred genuine_failures"
            " external_requests unprocessed_eligible search_circuit needs_official_resolution policy_skipped blocked no_description"
            " fetch_error persistence_error not_improved rule_matches_refreshed").split()})

    def boards_step(*args, **options):
        made.append(("boards", options))
        if options["enabled"] is False and not options["again"]:
            return board_search.Report("off", [board_search.OFF])
        return report()

    def scoring(*args, **options):
        made.append(("scoring", options))
        raise service.DailyWorkflowError("made up")
    with ExitStack() as stack:
        stack.enter_context(app_world(run_email_ingestion=step("emails", ingestion),
                                      run_description_enrichment=step("descriptions", enrichment),
                                      run_job_board_search=boards_step, run_unscored_job_backlog=scoring))
        yield made


def button(app, label):
    return next(item for item in app.button if item.label == label)


def names(steps):
    return [name for name, _ in steps]


def shown(app):
    return "\n".join(str(item.value) for kind in (app.markdown, app.caption, app.info, app.warning, app.error) for item in kind)


def test_the_checkbox_is_on_by_default_and_remembered(steps):
    app = open_app()
    box = app.sidebar.checkbox(key="ats-search-enabled")
    assert box.label == "Search job boards in this run" and box.value is True
    box.uncheck().run()
    assert settings.load().enabled is False
    assert open_app().sidebar.checkbox(key="ats-search-enabled").value is False


def test_the_search_runs_after_descriptions_and_before_scoring(steps):
    button(open_app(), DAILY).click().run()
    assert names(steps) == ["emails", "descriptions", "boards", "scoring"]
    assert steps[2][1]["enabled"] is True and steps[2][1]["again"] is False


def test_off_says_so_and_the_rest_still_runs(steps):
    app = open_app()
    app.sidebar.checkbox(key="ats-search-enabled").uncheck()
    button(app, DAILY).click()
    app.run()
    assert names(steps) == ["emails", "descriptions", "boards", "scoring"] and steps[2][1]["enabled"] is False
    assert "Job board search was off" in shown(app)


def test_the_flag_switches_it_off_in_the_app(steps, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["streamlit_app.py", job_board_search.FLAG])
    app = open_app()
    assert not [box for box in app.sidebar.checkbox if box.key == "ats-search-enabled"]
    button(app, DAILY).click().run()
    assert steps[2][1]["enabled"] is False and "scoring" in names(steps)


def test_a_failed_search_does_not_stop_scoring(steps, monkeypatch):
    def fails(*args, **options):
        raise service.DailyWorkflowError("The job board search stopped with an error (ValueError).")
    # Put back here: ``steps`` ends before ``monkeypatch``, which would leave its stand-in for later test files.
    with monkeypatch.context() as inner:
        inner.setattr(service, "run_job_board_search", fails)
        app = open_app()
        button(app, DAILY).click().run()
    assert names(steps)[-1] == "scoring" and "The next run continues it." in shown(app)


def test_boxes_are_saved_as_typed_and_the_button_runs_only_the_search(steps):
    app = open_app()
    assert button(app, "Search job boards now").disabled
    app.sidebar.checkbox(key="ats-search-enabled").uncheck()
    app.text_area(key="ats-search-roles").set_value("Data Engineer,  data engineer").run()
    assert settings.load().roles == "Data Engineer,  data engineer"
    button(app, "Search job boards now").click().run()
    assert not app.exception
    assert names(steps) == ["boards"] and steps[0][1]["again"] is True
    assert "Tavily: 4; Serper: 0" in shown(app)
    assert run_lock.acquire()
    run_lock.release()
    assert open_app().text_area(key="ats-search-roles").value == "Data Engineer,  data engineer"


def test_the_button_respects_one_run_at_a_time(steps, monkeypatch):
    app = open_app()
    app.text_area(key="ats-search-roles").set_value("Data Engineer").run()
    monkeypatch.setattr(run_lock, "acquire", lambda: False)
    button(app, "Search job boards now").click().run()
    assert not steps and run_lock.MESSAGE in shown(app)


def save_row(**changes):
    now = datetime(2026, 12, 25, tzinfo=timezone.utc)
    row = store.new_row(boards.Listing("greenhouse", "acme", str(changes.pop("n", 1)), "https://job-boards.greenhouse.io/acme/jobs/1"), now)
    row.update(title="Data Engineer", company="Acme *Analytics*", location="Austin, TX", description="Python " * 90, **changes)
    with database.get_connection() as connection:
        store.initialize(connection)
        store.save_rows(connection, [row])
    return row


def test_filtered_out_shows_the_reason_and_keeps_a_job(steps):
    row = save_row(reason_kind="must_have", reason="The description mentions none of: dbt")
    app = open_app()
    button(app, "Show saved jobs").click().run()
    assert "The description mentions none of: dbt" in shown(app) and "Acme \\*Analytics\\*" in shown(app)
    button(app, "Keep this one").click().run()
    assert not app.exception and "No job was filtered out." in shown(app)
    with database.get_connection() as connection:
        assert connection.execute("SELECT kept FROM ats_jobs").fetchall() == [(True,)]
        assert connection.execute("SELECT title, source FROM raw_jobs").fetchall() == [("Data Engineer", "greenhouse")]
    assert row["site"] == "greenhouse"


def test_changing_a_box_filters_the_saved_jobs_again(steps):
    save_row()
    app = open_app()
    app.text_area(key="ats-search-roles").set_value("Data Engineer")
    app.text_area(key="ats-search-must_have").set_value("dbt")
    app.run()
    assert not app.exception and not steps
    with database.get_connection() as connection:
        assert connection.execute("SELECT reason_kind FROM ats_jobs").fetchall() == [("must_have",)]


def test_the_card_shows_the_matched_skills():
    app = compact_card_app(nice_to_have=("dbt", "Airflow"))
    assert "Nice to have: dbt, Airflow" in [item.value for item in app.caption]


class Recorder:
    def __init__(self):
        self.lines, self.tables = [], []

    def markdown(self, text): self.lines.append(text)
    write = caption = markdown
    def dataframe(self, rows, **options): self.tables.append(rows)


def test_the_summary_names_credits_and_every_count():
    page = Recorder()
    run_summary.render_job_boards(page, report(notes=["Lever was left alone for now."]).data())
    ((row,),) = page.tables
    assert row == {"Site": "Lever", "Dates searched": "2026-12-24 to 2026-12-25", "Found": 3, "Closed": 0, "Location": 0, "Role": 1,
                   "Must have": 0, "Skip if required": 0, "Could not be read": 0, "Still to read": 0, "Already in the app": 0,
                   "Updated": 1, "New": 1}
    assert "Tavily: 4; Serper: 0" in page.lines[1] and page.lines[-1] == "Lever was left alone for now."


@pytest.mark.parametrize("arguments, enabled", [([], None), (["--skip-ats-search"], False)])
def test_the_command_line_run(db, monkeypatch, capsys, arguments, enabled):  # noqa: F811
    made = []

    def record(name, result):
        return lambda *args, **options: made.append((name, options)) or result
    monkeypatch.setattr(service, "run_email_ingestion", record("emails", SimpleNamespace(inserted_jobs=2)))
    monkeypatch.setattr(service, "run_description_enrichment", record("descriptions", SimpleNamespace(descriptions_updated=1)))
    monkeypatch.setattr(service, "run_job_board_search", record("boards", board_search.Report("off", [board_search.OFF])))
    monkeypatch.setattr(service, "run_unscored_job_backlog", record("scoring", SimpleNamespace(scores_saved=0)))
    monkeypatch.setattr(daily_run, "cli", lambda kind: lambda function: function)
    assert daily_run.main(arguments) == 0
    assert names(made) == ["emails", "descriptions", "boards", "scoring"] and made[2][1]["enabled"] is enabled
    assert "Job board search was off" in capsys.readouterr().out
    monkeypatch.setattr(run_lock, "acquire", lambda: False)
    assert daily_run.main(arguments) == 1 and run_lock.MESSAGE in capsys.readouterr().out


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
