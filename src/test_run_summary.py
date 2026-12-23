"""The run summary: built from a real offline run, saved with it, shown in the app after a restart."""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import httpx
import pytest
from streamlit.testing.v1 import AppTest

from src import run_summary
from src.enrichment.host_pauses import RateLimitGuard
from src.test_host_pauses import GREENHOUSE, LEVER, Web, greenhouse_pages, publishes, world  # noqa: F401 (fixture)
from src.test_p16_independent_budgets import new_job
from src.test_p6b_similar_role_history import isolated_db, jobs_app  # noqa: F401 (fixtures)
from src.ui import daily_workflow_service as service

APP = str(Path(__file__).resolve().parents[1] / "streamlit_app.py")


def test_a_run_saves_what_it_did(world):  # noqa: F811
    web = Web(limited={LEVER}, pages={**publishes(1), **greenhouse_pages(1)})
    result = world(web, [new_job(1), new_job(2), new_job(3)], budget=1)
    (run,) = run_summary.saved_runs()                      # read back from disk, as after a restart
    assert run == json.loads(json.dumps(result.run_summary.data))
    assert run["why"] == "All 3 selected jobs were processed." and run["finished"]
    assert (run["processed"], run["not_reached"]) == (3, 0)
    assert run["put_off"] == {"Search limit used up": 1}
    assert run["descriptions"] == {"jobright": 1}
    assert run["searches"] == {"used": 1, "limit": 1}
    assert run["boards"] == {"Greenhouse": 1}
    (limited,) = run["limited_sites"]
    assert limited["site"] == LEVER and limited["times_limited"] == 1
    assert limited["jobs_put_off"] == 0 and limited["jobs_went_on"] == 2 and limited["pause"].startswith("Until 20")
    assert {row["site"]: row["requests"] for row in run["requests"]}[GREENHOUSE] == len(web.to(GREENHOUSE))
    assert sum(row["requests"] for row in run["requests"]) == result.external_requests == len(web.sent)


def test_a_job_that_waits_for_a_site_is_counted_as_put_off(world):  # noqa: F811
    run = world(Web(limited={GREENHOUSE}, pages=publishes(1)), [new_job(1)]).run_summary.data
    assert run["put_off"] == {"A site limited us": 1} and run["limited_sites"][0]["jobs_put_off"] == 1


def test_the_reason_when_many_sites_limit_the_run(world):  # noqa: F811
    web = Web()

    def everything_is_busy(request):
        return web(request) if request.url.host == "api.tavily.com" else httpx.Response(429, request=request)
    run = world(everything_is_busy, [new_job(n) for n in range(1, 5)]).run_summary.data
    assert run["why"] == "5 different sites limited us within a minute, so the run stopped early."
    assert run["processed"] < 4 and run["processed"] + run["not_reached"] == 4


@pytest.mark.parametrize("error, why", [
    (KeyboardInterrupt(), "The run was interrupted, for example because it was stopped or the page was reloaded."),
    (RuntimeError("secret detail"), "An error stopped the run (RuntimeError)."),
])
def test_a_run_that_breaks_off_is_saved_too(world, monkeypatch, error, why):  # noqa: F811
    batch = service.process_enrichment_batch

    def breaks(jobs, **options):
        batch(jobs=jobs[:1], **options)
        raise error
    monkeypatch.setattr(service, "process_enrichment_batch", breaks)
    with pytest.raises(BaseException):
        world(Web(), [new_job(1), new_job(2)])
    (run,) = run_summary.saved_runs()
    assert run["why"] == why and (run["processed"], run["not_reached"]) == (1, 1)


def test_a_run_cut_off_without_warning_says_so(world, monkeypatch):  # noqa: F811
    seen = []
    monkeypatch.setattr(service, "process_enrichment_batch",
                        lambda *args, **kwargs: seen.extend(run_summary.saved_runs()) or (_ for _ in ()).throw(RuntimeError()))
    with pytest.raises(Exception):
        world(Web(), [new_job(1)])
    assert [run["why"] for run in seen] == [run_summary.NOT_FINISHED]


@pytest.mark.parametrize("reason, selected, outside, words", [
    ("time_limit", 5, 0, "The time limit was reached."),
    (None, 0, 0, "No job was waiting."),
    (None, 20, 398, "All 20 selected jobs were processed; the batch size left 398 for a later run."),
])
def test_plain_words(reason, selected, outside, words):
    assert run_summary.why_ended(reason, selected=selected, outside_limit=outside) == words


def test_posting_checks_after_the_run_are_added(world):  # noqa: F811
    result = world(Web(), [new_job(1)])
    guard = result.rate_limit_guard
    with httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(429, request=request))) as client:
        guard.install(client)
        client.get("https://later.example/job")
    result.run_summary.add_posting_checks()
    (run,) = run_summary.saved_runs()
    assert [row["site"] for row in run["limited_sites"]] == ["later.example"]
    assert {"site": "later.example", "requests": 1} in run["requests"] and run["processed"] == 1


def test_linkedin_shows_its_own_cooldown_and_the_jobs_it_put_off(world):  # noqa: F811
    """The job that met the 429 has a failed attempt, as before; the next one is put off."""
    web = Web(limited={"www.linkedin.com"})
    run = world(web, [new_job(n, apply_url=f"https://www.linkedin.com/jobs/view/123456789{n}/") for n in (1, 2)]).run_summary.data
    (row,) = run["limited_sites"]
    assert row["site"] == "www.linkedin.com" and row["jobs_put_off"] == 1 and row["pause"].startswith("Until 20")
    assert run["put_off"] == {"A site limited us": 1}


def test_a_damaged_file_or_an_unwritable_folder_never_fails_a_run(world, monkeypatch, tmp_path):  # noqa: F811
    world(Web(), [new_job(1)])
    (run_summary.folder() / "99999999T000000-bad.json").write_text("{torn")
    assert len(run_summary.saved_runs()) == 1
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(run_summary, "folder", lambda: tmp_path / "file" / "runs")
    assert world(Web(), [new_job(2)]).jobs_processed == 1


class Budget:
    attempted, maximum = 7, 400


def finished(n):
    guard = RateLimitGuard()
    guard.jobs_processed = n
    summary = run_summary.RunSummary(selected=n, search_limit=400, guard=guard)
    summary.finish(reason=None, coverage={}, budget=Budget)
    return summary


def words(block):
    return " ".join(part.value for part in block.markdown)


def test_the_operations_tab_shows_the_saved_runs_after_a_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(run_summary, "folder", lambda: tmp_path / "runs")
    finished(1), finished(2)
    app = AppTest.from_file(APP, default_timeout=60).run()
    assert not app.exception
    operations = app.tabs[-1]
    assert "All 2 selected jobs were processed." in words(operations) and "Sites that limited us" in words(operations)
    shown = {metric.label: metric.value for metric in operations.metric}
    assert shown["Jobs processed"] == "2" and shown["Searches used"] == "7 of 400"
    app = next(box for box in operations.selectbox if box.label == "Run").select_index(1).run()
    assert "All 1 selected jobs were processed." in words(app.tabs[-1])


def test_the_run_results_show_the_summary(isolated_db, jobs_app, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(run_summary, "folder", lambda: tmp_path / "runs")
    monkeypatch.setattr("src.actionability.refresh_daily", lambda jobs, guard=None: {"checks": 0})
    counts = {field.name: 0 for field in dataclasses.fields(service.EnrichmentSummary)
              if field.default is dataclasses.MISSING and field.default_factory is dataclasses.MISSING}
    result = service.EnrichmentSummary(**{**counts, "log_lines": ()}, run_summary=finished(3))
    monkeypatch.setattr(service, "run_description_enrichment", lambda **options: result)
    app = jobs_app()
    next(button for button in app.sidebar.button if button.label == "Enrich descriptions").click().run()
    assert not app.exception
    assert "All 3 selected jobs were processed." in words(app.status[0])
