"""The alert's own page is read before a copy on another site (user decision, December 28, 2026).

A copy shows the same company, title and place, which can still be another job of that company.
The real planner, batch, resolver and save run against a scratch database and a synthetic web.
Nothing here contacts a live site, a paid API or the production database.
"""
import httpx
import pytest

from src import database, enrich_jobs
from src.enrichment.host_pauses import RateLimitGuard
from src.test_p16_independent_budgets import attempt
from src.test_r01_employer_first_recovery import ALERT, FULL_JD, World, page, recovery, run
from src.test_readable_copies import CITY, CLOSED, COPY, COMPANY, TITLE, copy_page, job

COPY_TEXT = FULL_JD + " This sentence is only on the copy."
ALERT_TEXT = FULL_JD + " This sentence is only on the alert page."
OTHER = "https://www.careercopies.test/job/lead-data-engineer-enterprise-platforms-raymond-james-financial-1"
RATE_LIMITED = httpx.Response(429, headers={"retry-after": "600"})


def alert_page(**changes):
    return page(**{**dict(title=TITLE, company=COMPANY, location=CITY, description=ALERT_TEXT), **changes})


def recover(monkeypatch, alert, copy=COPY, copy_answer=None, guard=None, alert_url=ALERT):
    """One run of one job whose search finds a copy. (requested pages, stored job, attempt, summary)"""
    if guard is not None:
        batch = enrich_jobs.process_enrichment_batch
        monkeypatch.setattr(enrich_jobs, "process_enrichment_batch",
                            lambda *args, **options: batch(*args, rate_limit_guard=guard, **options))
    world = World({copy: copy_answer or copy_page(description=COPY_TEXT), alert_url: alert}, hits=[copy])
    with recovery(monkeypatch, [job(url=alert_url)]):
        summary = run(world).summary
        with database.get_connection() as connection:       # a closed job is no longer in the queue
            text, source = connection.execute(
                "SELECT description, description_source FROM raw_jobs LEFT JOIN job_enrichment_attempts"
                " USING (record_key) WHERE record_key = 'job1'").fetchone()
        return world, dict(description=text or "", description_source=source), attempt("job1"), summary


@pytest.mark.parametrize("copy", [COPY, OTHER])
def test_a_readable_alert_page_gives_the_description_and_no_copy_is_opened(monkeypatch, copy):
    world, row, saved, _ = recover(monkeypatch, alert_page(), copy)
    assert "only on the alert page" in row["description"]
    assert not str(row["description_source"]).startswith("copy_") and saved["status"] == "enriched"
    assert world.order[-1] == "alert" and copy not in world.urls("search_result")


@pytest.mark.parametrize("alert", [
    pytest.param(httpx.Response(403), id="403"),
    pytest.param(RATE_LIMITED, id="429"),
    pytest.param(alert_page(description="Too short to be a job description."), id="too short"),
    pytest.param(alert_page(title="Payroll Accountant"), id="another job")])
def test_a_copy_is_read_only_after_the_alert_page_failed(monkeypatch, alert):
    world, row, saved, _ = recover(monkeypatch, alert)
    requested = [url for _, _, url in world.trace]
    assert requested.count(ALERT) == requested.count(COPY) == 1 and requested.index(ALERT) < requested.index(COPY)
    assert "only on the copy" in row["description"]
    assert row["description_source"] == "copy_builtin" and saved["status"] == "enriched"
    assert saved["official_url_status"] == "OFFICIAL_NOT_FOUND" and not saved["official_job_url"]


@pytest.mark.parametrize("alert", [
    pytest.param(httpx.Response(404), id="404"), pytest.param(httpx.Response(410), id="410"),
    pytest.param(alert_page(description="Too short.", extra=CLOSED), id="closed")])
def test_no_copy_is_read_when_the_alert_page_says_the_job_is_gone(monkeypatch, alert):
    world, row, saved, _ = recover(monkeypatch, alert)
    assert world.urls("alert") == [ALERT] and COPY not in world.urls("search_result")
    assert "only on" not in row["description"] and saved["status"] != "enriched"


def test_a_copy_after_a_rate_limited_alert_is_not_also_a_deferral(monkeypatch):
    guard = RateLimitGuard()
    _, row, saved, summary = recover(monkeypatch, RATE_LIMITED, guard=guard)
    assert row["description_source"] == "copy_builtin" and saved["status"] == "enriched"
    assert summary.accounting["rate_limit_deferred"] == 0 and guard.report()[0]["jobs_deferred"] == 0
    assert not guard.put_off["host_cooldown"] and guard.paused_until("alerts.jobfeed-one.test")   # still paused


def test_a_rate_limited_alert_without_a_usable_copy_stays_deferred(monkeypatch):
    guard = RateLimitGuard()
    _, row, saved, summary = recover(monkeypatch, RATE_LIMITED, guard=guard,
                                     copy_answer=copy_page(location="Denver, CO"))
    assert not row["description"] and saved["status"] == "official_resolution_only" and saved["attempt_count"] == 0
    assert summary.accounting["rate_limit_deferred"] == 1 and guard.report()[0]["jobs_deferred"] == 1


def test_a_protected_alert_link_is_still_never_opened(monkeypatch):
    world, row, _, _ = recover(monkeypatch, alert_page(), alert_url="https://www.ziprecruiter.com/ekm/example-token")
    assert world.urls("alert") == [] and row["description_source"] == "copy_builtin"
