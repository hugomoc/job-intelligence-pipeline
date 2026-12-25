"""P16: independent processing budgets and safe paid-search deferrals.

Deterministic only: scratch databases, httpx.MockTransport, stand-in resolver
stages and fake providers. No live HTTP, paid search or AI model calls.
"""
from __future__ import annotations

import io
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from src import database, enrich_jobs, job_screening
from src.enrichment import official_job_resolver as resolver
from src.enrichment import public_search
from src.enrichment.job_description import JobDescriptionResult
from src.enrichment.readable_copies import record_search
from src.enrichment.public_search import SearchRequestBudget, provider_metrics
from src.enrichment.rate_limit_cooldown import RATE_LIMIT_DEFERRED, LinkedInCooldown
from src.posting_association import measured_posting_identity, posting_identity_metrics
from src.score_backlog import BacklogSummary
from src.targeted_enrichment import plan_daily_enrichment
from src.test_daily_workflow_service import disposable_enrichment_database
from src.test_enrich_jobs_official_retry import create_supporting_tables
from src.ui import daily_workflow_service as service

NOW = datetime.now(timezone.utc)
MARKER = resolver.PAID_SEARCH_BUDGET_DEFERRAL
FULL_TEXT = (
    "Responsibilities: design and operate batch and streaming data pipelines, model warehouse "
    "tables in dbt, review SQL for correctness and performance, and partner with analysts. "
    "Requirements: five years of data engineering experience, strong SQL and Python, cloud "
    "warehouses such as Snowflake or BigQuery, orchestration with Airflow, testing data quality, "
    "and clear written communication with stakeholders across product, finance and operations. "
    "Benefits: remote work within the United States, health coverage, retirement matching and "
    "a learning budget for courses and conferences every year."
)


# ------------------------------------------------------------------ fixtures
def new_job(n, *, source="jobright", title="Senior Data Engineer", company=None, **extra):
    job = dict(record_key=f"job{n}", job_fingerprint=f"fp{n}", source=source, source_job_id=f"s{n}",
               title=title, company_name=company or f"Acme Analytics {n}", location="Remote",
               apply_url=f"https://jobs.example-source.test/view/{n}", application_status="new",
               discovered_at=NOW - timedelta(hours=n), description="", description_state="NEEDS_ENRICHMENT",
               current_word_count=0, needs_description_enrichment=True, needs_official_resolution=True,
               requires_trusted_posting_key=True, rule_score=90)
    job.update(extra)
    return job


def seed(jobs):
    create_supporting_tables()
    with database.get_connection() as connection:
        for job in jobs:
            connection.execute(
                "INSERT INTO raw_jobs (record_key, job_fingerprint, source, source_job_id, title, company_name,"
                " location, apply_url, discovered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [job[k] for k in ("record_key", "job_fingerprint", "source", "source_job_id", "title",
                                  "company_name", "location", "apply_url", "discovered_at")])


def seed_attempt(record_key, *, status="no_description", attempt_count=1, attempted_at=None,
                 official_status=None, official_source=None, official_at=None, reason=None,
                 official_url=None, final_url=None, http_status=None):
    with database.get_connection() as connection:
        connection.execute(
            "INSERT INTO job_enrichment_attempts (record_key, source, requested_url, final_url, status,"
            " http_status, description_word_count, attempt_count, last_attempted_at, official_url_status,"
            " official_url_source, official_url_resolved_at, official_url_validation_reason, official_job_url)"
            " VALUES (?, 'jobright', 'https://jobs.example-source.test/', ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)",
            [record_key, final_url, status, http_status, attempt_count, attempted_at or NOW - timedelta(days=9),
             official_status, official_source, official_at, reason, official_url])


def attempt(record_key):
    with database.get_connection() as connection:
        row = connection.execute(
            "SELECT status, http_status, attempt_count, official_url_status, official_url_source,"
            " official_url_resolved_at, official_url_validation_reason, official_job_url"
            " FROM job_enrichment_attempts WHERE record_key = ?", [record_key]).fetchone()
    if row is None:
        return None
    return dict(zip(("status", "http_status", "attempt_count", "official_url_status", "official_url_source",
                     "official_url_resolved_at", "official_url_validation_reason", "official_job_url"), row))


def pending(record_key):
    """The persisted pending_paid_search row (revision 2), or None."""
    with database.get_connection() as connection:
        row = connection.execute(
            "SELECT pending_since, last_deferred_at, deferral_count, employer_ats_completed_at, source_completed_at"
            " FROM pending_paid_search WHERE record_key = ?", [record_key]).fetchone()
    return None if row is None else dict(zip(("pending_since", "last_deferred_at", "deferral_count",
                                              "employer_ats_completed_at", "source_completed_at"), row))


def seed_pending(record_key, *, since, employer_at=None, source_at=None, count=1):
    with database.get_connection() as connection:
        connection.execute(
            "INSERT INTO pending_paid_search VALUES (?, ?, ?, ?, ?, ?)",
            [record_key, since, since, count, employer_at, source_at])


def loaded(record_key):
    """The job as the production loader sees it (no cap, no filtering)."""
    inventory = enrich_jobs.load_jobs_to_enrich(limit=1, minimum_words=80, source=None, retry_failed=True,
                                                force=False, deduplicate=False, inventory_only=True)
    return next(job for job in inventory if job["record_key"] == record_key)


def planned(retry_failed=True):
    inventory = enrich_jobs.load_jobs_to_enrich(limit=1, minimum_words=80, source=None, retry_failed=retry_failed,
                                                force=False, deduplicate=False, inventory_only=True)
    return plan_daily_enrichment(inventory, 100, retry_failed=retry_failed, minimum_words=80)


class Network:
    """Mock transport. Tavily returns no results; anything else is a 404 page."""

    def __init__(self):
        self.sent: list[str] = []

    def __call__(self, request):
        url = str(request.url)
        self.sent.append(url)
        if url == public_search.TAVILY_URL:
            return httpx.Response(200, json={"results": []}, request=request)
        return httpx.Response(404, text="missing", request=request)

    def paid(self):
        return [url for url in self.sent if url == public_search.TAVILY_URL]


class Stages:
    """Stands in for employer/ATS discovery (inconclusive) and runs the REAL
    search stage, so the real budget, circuit, cache and provider code apply."""

    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []

    def __call__(self, job, client, stages=None, search_circuit=None, deadline=None, **kwargs):
        stages = tuple(stages or ())
        self.calls.append((job["record_key"], stages))
        if resolver.SEARCH_STAGE not in stages:
            return None
        return resolver._resolve_search_stage(job, client, search_circuit, deadline,
                                              job.setdefault("enrichment_timing", {}))

    def stages_for(self, record_key):
        return [stages for key, stages in self.calls if key == record_key]


class EmployerStages(Stages):
    """The company's own ATS posting is found for the listed records."""

    def __init__(self, *found):
        super().__init__()
        self.found = found

    def __call__(self, job, client, stages=None, **kwargs):
        if job["record_key"] not in self.found or resolver.DIRECT_STAGE not in tuple(stages or ()):
            return super().__call__(job, client, stages=stages, **kwargs)
        self.calls.append((job["record_key"], tuple(stages)))
        n = job["record_key"].removeprefix("job")
        url = f"https://boards.greenhouse.io/acmeanalytics{n}/jobs/{n}"
        fetched = JobDescriptionResult(
            requested_url=url, final_url=url, status="enriched", http_status=200, extraction_method="json_ld",
            description=FULL_TEXT, word_count=len(FULL_TEXT.split()), error_message=None,
            resolved_title=job["title"], resolved_company=job["company_name"], resolved_location="Remote",
            resolved_company_source="jobposting_json_ld", resolved_title_source="jobposting_json_ld",
            resolved_location_source="jobposting_json_ld")
        return resolver.OfficialJobResolutionResult(
            status=resolver.OFFICIAL_MATCHED_UNVERIFIED, official_job_url=None, official_url_source="greenhouse",
            official_url_resolved_at=datetime.now(timezone.utc), official_url_confidence=0.95,
            official_url_validation_reason="matched", resolved_title=job["title"],
            resolved_company=job["company_name"], resolved_location="Remote", description_result=fetched,
            identity_validation=enrich_jobs.validate_enrichment_identity(job=job, result=fetched))


class Source:
    """Stands in for the source-page fetch; records every fetch."""

    def __init__(self, outcomes=None):
        self.outcomes = dict(outcomes or {})
        self.fetched: list[str] = []

    def __call__(self, url, client, **kwargs):
        self.fetched.append(url)
        kind = self.outcomes.get(url, "blocked")
        if kind == "full":
            n = url.rsplit("/", 1)[-1]
            return JobDescriptionResult(
                requested_url=url, final_url=url, status="enriched", http_status=200,
                extraction_method="json_ld", description=FULL_TEXT, word_count=len(FULL_TEXT.split()),
                error_message=None, resolved_title="Senior Data Engineer",
                resolved_company=f"Acme Analytics {n}", resolved_location="Remote")
        return JobDescriptionResult(
            requested_url=url, final_url=url, status="blocked", http_status=403, extraction_method=None,
            description="", word_count=0, error_message="HTTP 403")


@contextmanager
def enrichment_world(monkeypatch, source=None):
    """Real batch + save + resolver search stage; stand-ins for the network."""
    monkeypatch.setenv("TAVILY_API_KEY", "test-only-key")
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    monkeypatch.delenv("PUBLIC_SEARCH_PROVIDER", raising=False)
    stages, source, network = Stages(), source or Source(), Network()
    monkeypatch.setattr(enrich_jobs, "resolve_official_job", stages)
    monkeypatch.setattr(enrich_jobs, "fetch_job_description", source)
    monkeypatch.setattr(enrich_jobs, "verify_known_official_candidate", lambda **kwargs: None)
    yield SimpleNamespace(stages=stages, source=source, network=network)


def run_batch(world, jobs, budget):
    client = httpx.Client(transport=httpx.MockTransport(world.network))
    client.search_request_budget = SearchRequestBudget(budget)
    client.linkedin_cooldown = LinkedInCooldown()
    with client:
        summary = enrich_jobs.process_enrichment_batch(jobs, client, search_circuit=resolver.PublicSearchCircuit())
    return summary, client


def daily_selection(record_keys, retry_failed=True):
    selected, _ = planned(retry_failed)
    return [job for job in selected if job["record_key"] in record_keys]


# -------------------------------------------- 1, 2: scoring alone is scoring
def no_scores(**kwargs):
    return BacklogSummary(resume_hash="resume", model_name="m", candidates_selected=0, already_scored=0,
                          scores_saved=0, jobs_failed=0, gemini_scores_saved=0, openai_scores_saved=0,
                          quota_exhausted=False, dbt_was_run=False, screening_limit=0)


@contextmanager
def scoring_only():
    reservations = []
    with patch.object(service, "run_description_enrichment",
                      side_effect=AssertionError("scoring must not start enrichment")), \
         patch.object(service, "create_http_client", side_effect=AssertionError("scoring must not fetch")), \
         patch.object(service, "process_enrichment_batch", side_effect=AssertionError("no enrichment batch")), \
         patch.object(public_search, "reserve_search_request",
                      side_effect=lambda client, provider: reservations.append(provider)), \
         patch.object(httpx.Client, "send", side_effect=AssertionError("no external request")), \
         patch.object(service, "start_scoring_run", return_value=None), \
         patch.object(service, "load_scoring_backlog_status",
                      return_value=service.ScoringBacklogStatus("resume", 0, 3)), \
         redirect_stdout(io.StringIO()):
        yield reservations


@pytest.mark.parametrize("limit", [20, 50, None])
def test_1_scoring_unscored_jobs_does_not_start_enrichment(limit):
    with scoring_only(), patch.object(service, "capture_stdout_lines",
                                      return_value=(no_scores(), ())) as scoring:
        result = service.run_unscored_job_backlog(resume_hash="resume", limit=limit, minimum_rule_score=0)
    assert scoring.call_count == 1
    assert result.enrichment_jobs_processed == 0
    assert not any("Description enrichment" in line for line in result.log_lines)
    assert result.run_report["attempts"] == 0


def test_2_scoring_consumes_no_paid_search_budget():
    with scoring_only() as reservations, patch.object(service, "capture_stdout_lines",
                                                      return_value=(no_scores(), ())):
        service.run_unscored_job_backlog(resume_hash="resume", limit=100, minimum_rule_score=0)
    assert reservations == []
    import inspect
    # The scoring entry point no longer accepts a search budget at all.
    assert "search_request_limit" not in inspect.signature(service.run_unscored_job_backlog).parameters


def test_scoring_alone_with_recent_recovery_plans_scope_without_fetching():
    plan = Mock(return_value=([], {"recovery_record_keys": ("job1",)}))
    with scoring_only(), patch.object(service, "load_daily_enrichment_plan", plan), \
         patch.object(service, "capture_stdout_lines", return_value=(no_scores(), ())) as scoring:
        result = service.run_unscored_job_backlog(resume_hash="resume", limit=20, minimum_rule_score=0,
                                                  enrichment_limit=40, recent_hidden_days=5)
    assert plan.call_args.kwargs["limit"] == 40 and plan.call_args.kwargs["recent_hidden_days"] == 5
    assert scoring.call_args.kwargs["record_keys"] == ("job1",)
    assert result.recovery_record_keys == ("job1",)


# -------------------------------------------- 3, 4, 13: enrichment / daily
@contextmanager
def service_enrichment(jobs, world):
    def client():
        c = httpx.Client(transport=httpx.MockTransport(world.network))
        c.linkedin_cooldown = LinkedInCooldown()
        return c
    stats = dict(runnable=len(jobs), fresh_description=len(jobs), eligible_deferred_retries=0,
                 employer_verification_pending=len(jobs))
    with patch.object(service, "load_daily_enrichment_plan", return_value=(jobs, stats)), \
         patch.object(service, "load_verified_reuse_candidates", return_value=[]), \
         patch.object(service, "create_http_client", side_effect=client), \
         patch.object(service, "refresh_rule_matches", return_value=0), \
         patch("src.score_backlog.score_backlog", side_effect=AssertionError("enrichment must not score")), \
         patch.object(job_screening, "screen_unscreened_jobs", side_effect=AssertionError("no screening")), \
         patch.object(service, "score_backlog", side_effect=AssertionError("enrichment must not score")), \
         redirect_stdout(io.StringIO()):
        yield


def test_3_enrichment_alone_does_not_score(monkeypatch):
    jobs = [new_job(1), new_job(2)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world, \
         service_enrichment(jobs, world):
        seed(jobs)
        summary = service.run_description_enrichment(limit=5, resume_hash="resume", search_request_limit=1)
    assert summary.jobs_processed == 2
    assert summary.search_requests == 1 and summary.paid_search_deferred == 1


def test_4_and_13_daily_stages_use_independent_budgets(monkeypatch):
    jobs = [new_job(1), new_job(2), new_job(3)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        with service_enrichment(jobs, world):
            enrichment = service.run_description_enrichment(limit=10, resume_hash="resume", search_request_limit=1)
        # Paid search is exhausted after one request, yet every selected job ran
        # its free stages; scoring then uses only its own limit (zero here).
        assert enrichment.jobs_processed == 3 and len(world.network.paid()) == 1
        assert enrichment.paid_search_deferred == 2
        with patch.object(service, "start_scoring_run", return_value=None), \
             patch.object(service, "load_scoring_backlog_status",
                          return_value=service.ScoringBacklogStatus("resume", 0, 7)), \
             patch.object(service, "capture_stdout_lines",
                          side_effect=AssertionError("zero scoring budget: no scoring")), \
             patch.object(service, "run_description_enrichment", side_effect=AssertionError("no second pass")), \
             redirect_stdout(io.StringIO()):
            zero = service.run_unscored_job_backlog(resume_hash="resume", limit=0, minimum_rule_score=0,
                                                    enrichment_summary=enrichment,
                                                    workflow="ingest_enrich_score")
        assert zero.effective_limit == 0 and zero.scoring_attempts == 0
        assert zero.enrichment_jobs_processed == 3
        # A positive scoring budget is not reduced by the exhausted search budget.
        with patch.object(service, "start_scoring_run", return_value=None), \
             patch.object(service, "load_scoring_backlog_status",
                          return_value=service.ScoringBacklogStatus("resume", 0, 7)), \
             patch.object(service, "capture_stdout_lines", return_value=(no_scores(), ())) as scoring, \
             redirect_stdout(io.StringIO()):
            service.run_unscored_job_backlog(resume_hash="resume", limit=20, minimum_rule_score=0,
                                             enrichment_summary=enrichment, workflow="ingest_enrich_score")
        assert scoring.call_args.kwargs["limit"] == 20
        assert scoring.call_args.kwargs["screening_budget"].limit == 0


# -------------------------------------------- 5, 6, 7, 10, 12: deferral semantics
def test_5_and_12_zero_paid_budget_still_recovers_free_descriptions(monkeypatch):
    jobs = [new_job(1), new_job(2), new_job(3)]
    source = Source({jobs[0]["apply_url"]: "full"})
    with disposable_enrichment_database(), enrichment_world(monkeypatch, source) as world:
        world.stages = EmployerStages("job2")
        monkeypatch.setattr(enrich_jobs, "resolve_official_job", world.stages)
        seed(jobs)
        summary, client = run_batch(world, jobs, budget=0)
        assert {key for key, _ in world.stages.calls} == {"job1", "job2", "job3"}   # nothing stopped
        assert source.fetched == []      # R-01: an exhausted budget never opens the alert URL
        assert world.network.paid() == []                                 # no paid request
        assert summary.descriptions_updated == 1
        # The employer posting recovered job2 without search; the other two
        # are deferred, not failed.
        assert summary.accounting["paid_search_deferred"] == 2
        recovered = attempt("job2")
        assert recovered["status"] == "enriched" and recovered["attempt_count"] == 1
        assert recovered["official_url_status"] == "MATCHED_UNVERIFIED"
        assert attempt("job1")["official_url_status"] is None and pending("job1") is not None
        with database.get_connection() as connection:
            assert connection.execute("SELECT description FROM raw_jobs WHERE record_key='job2'").fetchone()[0] \
                == FULL_TEXT


def test_6_job_needing_paid_search_after_exhaustion_is_deferred_not_failed(monkeypatch):
    jobs = [new_job(1)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        summary, _ = run_batch(world, jobs, budget=0)
        row = attempt("job1")
        # Revision 2: no official outcome is fabricated; the pending table owns it.
        assert row["official_url_status"] is None and row["official_url_validation_reason"] is None
        assert pending("job1")["deferral_count"] == 1
        assert row["attempt_count"] == 0                                  # no attempt counted
        assert row["status"] == "official_resolution_only" and row["http_status"] is None   # alert not requested
        assert world.source.fetched == []
        assert summary.accounting == dict(paid_search_deferred=1, rate_limit_deferred=0, genuine_failures=0,
                                          persistence_errors=0, other_outcomes=0)
        job = loaded("job1")
        assert enrich_jobs.needs_official_resolution(job)                 # no cooldown
        assert not enrich_jobs.confirmed_expired(job)
        assert "Paid search deferred" in "\n".join(summary.log_lines)


def test_7_budget_deferral_keeps_prior_attempts_outcome_and_retry_time(monkeypatch):
    jobs = [new_job(1)]
    earlier = NOW - timedelta(days=9)
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        seed_attempt("job1", status="no_description", attempt_count=2, attempted_at=earlier,
                     official_status="OFFICIAL_NOT_FOUND", official_source="search", official_at=earlier,
                     reason="no official or known ATS candidates found")
        selected = daily_selection({"job1"})
        assert selected and selected[0]["daily_queue_kind"] == "deferred_retry"
        run_batch(world, selected, budget=0)
        row = attempt("job1")
        assert row["attempt_count"] == 2                                  # unchanged
        assert row["official_url_status"] == "OFFICIAL_NOT_FOUND"         # history kept
        assert row["official_url_validation_reason"] == "no official or known ATS candidates found"
        assert abs(row["official_url_resolved_at"].astimezone(timezone.utc) - earlier) < timedelta(seconds=1)
        assert enrich_jobs.needs_official_resolution(loaded("job1"))      # still due: no new cooldown


def test_8_and_9_deferred_job_resumes_at_paid_search_next_run(monkeypatch):
    jobs = [new_job(1), new_job(2)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        run_batch(world, daily_selection({"job1", "job2"}), budget=0)
        stages = pending("job1")
        # R-01: only the employer stages ran; the alert waits for the search.
        assert stages["employer_ats_completed_at"] is not None and stages["source_completed_at"] is None
        # Next run, without deferred retries enabled: still selected, as pending work.
        selected = daily_selection({"job1", "job2"}, retry_failed=False)
        assert {job["daily_queue_kind"] for job in selected} == {"paid_search_deferred"}
        _, stats = planned(retry_failed=False)
        assert stats["paid_search_deferred"] == 2 and stats["retry_disabled"] == 0
        world.stages.calls.clear()
        world.source.fetched.clear()
        summary, client = run_batch(world, selected, budget=5)
        # Completed free stages were reused: only the search stage ran.
        assert world.stages.stages_for("job1") == [(resolver.SEARCH_STAGE,)]
        # R-01: with its search finished, each alert URL is read once, last.
        assert sorted(world.source.fetched) == [job["apply_url"] for job in jobs]
        assert len(world.network.paid()) == 2        # one search per job, now that budget exists
        row = attempt("job1")
        assert row["official_url_status"] == "OFFICIAL_NOT_FOUND" and row["attempt_count"] == 1
        assert row["status"] == "blocked" and row["http_status"] == 403
        # A genuine negative outcome now has the ordinary cooldown.
        assert not enrich_jobs.needs_official_resolution(loaded("job1"))


def test_9_stale_or_legacy_deferrals_rerun_free_stages(monkeypatch):
    jobs = [new_job(1), new_job(2)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        # Legacy marker (no stage note) written two days ago, as in production rows.
        seed_attempt("job1", status="blocked", attempt_count=1, attempted_at=NOW - timedelta(days=2),
                     official_status="SEARCH_DEFERRED", official_source="search",
                     official_at=NOW - timedelta(days=2), reason=MARKER)
        # Pending row whose completed stages are older than the retry window.
        seed_attempt("job2", status="blocked", attempt_count=0, attempted_at=NOW - timedelta(days=8))
        seed_pending("job2", since=NOW - timedelta(days=8), employer_at=NOW - timedelta(days=8),
                     source_at=NOW - timedelta(days=8))
        for key in ("job1", "job2"):
            assert enrich_jobs.needs_official_resolution(loaded(key))
            assert enrich_jobs.reusable_paid_search_stages(loaded(key)) == frozenset()
        selected = daily_selection({"job1", "job2"})
        assert {job["record_key"] for job in selected} == {"job1", "job2"}
        run_batch(world, selected, budget=5)
        assert world.stages.stages_for("job1")[0] == (resolver.DIRECT_STAGE,)
        assert sorted(world.source.fetched) == sorted(job["apply_url"] for job in jobs)


def test_9_redeferral_after_reuse_keeps_the_original_deferral(monkeypatch):
    jobs = [new_job(1)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        run_batch(world, daily_selection({"job1"}), budget=0)
        first, first_pending = attempt("job1"), pending("job1")
        world.source.fetched.clear()
        again = daily_selection({"job1"})
        assert [job["record_key"] for job in again] == ["job1"]     # still eligible
        run_batch(world, again, budget=0)
        assert world.source.fetched == []
        assert attempt("job1") == first           # nothing rewritten, window not renewed
        assert pending("job1") == first_pending


def test_10_genuine_failures_and_time_budget_deferrals_keep_their_semantics(monkeypatch):
    jobs = [new_job(1)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        run_batch(world, daily_selection({"job1"}), budget=5)
        row = attempt("job1")
        assert row["status"] == "blocked" and row["http_status"] == 403
        assert row["official_url_status"] == "OFFICIAL_NOT_FOUND" and row["attempt_count"] == 1
        assert not enrich_jobs.needs_official_resolution(loaded("job1"))
    timed_out = dict(official_url_status="SEARCH_DEFERRED", official_url_resolved_at=NOW - timedelta(days=1),
                     official_url_validation_reason="official resolution time budget exceeded; retry safely")
    assert not enrich_jobs.needs_official_resolution(timed_out)   # unchanged: not a budget deferral


def test_resolver_without_circuit_defers_instead_of_reporting_an_error(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "test-only-key")
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    network = Network()
    client = httpx.Client(transport=httpx.MockTransport(network))
    client.search_request_budget = SearchRequestBudget(0)
    job = new_job(1)
    with client:
        result = resolver._resolve_search_stage(job, client, None, 10 ** 12, {})
    assert result.status == resolver.OFFICIAL_SEARCH_DEFERRED
    assert result.official_url_validation_reason == MARKER and network.sent == []


# -------------------------------------------- 11: LinkedIn cooldown unchanged
def test_11_linkedin_cooldown_defers_only_the_linkedin_page(monkeypatch):
    jobs = [new_job(1, source="linkedin", apply_url="https://www.linkedin.com/jobs/view/4400000001/")]
    deferred = JobDescriptionResult(requested_url=jobs[0]["apply_url"], final_url=None, status=RATE_LIMIT_DEFERRED,
                                    http_status=None, extraction_method=None, description="", word_count=0,
                                    error_message="LinkedIn request not sent during cooldown")
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        monkeypatch.setattr(enrich_jobs, "fetch_job_description", lambda url, client, **kw: deferred)
        seed(jobs)
        summary, _ = run_batch(world, jobs, budget=0)
        # R-01: search is owed first, so LinkedIn is not reached at all.
        assert world.stages.stages_for("job1") == [(resolver.DIRECT_STAGE,), (resolver.SEARCH_STAGE,)]
        assert pending("job1") is not None and attempt("job1")["attempt_count"] == 0
        assert summary.accounting["rate_limit_deferred"] == 0 and summary.accounting["paid_search_deferred"] == 1
        # With the search completed, the P8 cooldown defers only the LinkedIn page.
        summary, _ = run_batch(world, daily_selection({"job1"}), budget=1)
        assert summary.totals[RATE_LIMIT_DEFERRED] == 1
        assert summary.accounting["rate_limit_deferred"] == 1 and summary.accounting["paid_search_deferred"] == 0
        assert pending("job1") is None and attempt("job1")["attempt_count"] == 0
        assert [job["record_key"] for job in daily_selection({"job1"}, retry_failed=False)] == ["job1"]


# -------------------------------------------- 14, 15: screening
def test_14_screening_stays_disabled_by_default(monkeypatch):
    monkeypatch.delenv(job_screening.SCREENING_MAX_PER_RUN_ENV, raising=False)
    assert job_screening.screening_max_per_run() == 0
    assert job_screening.ScreeningBudget.from_config().limit == 0
    with scoring_only(), patch.object(service, "capture_stdout_lines",
                                      return_value=(no_scores(), ())) as scoring:
        result = service.run_unscored_job_backlog(resume_hash="resume", limit=20, minimum_rule_score=0)
    assert scoring.call_args.kwargs["screening_budget"].limit == 0 and result.screening_limit == 0


@pytest.mark.parametrize("screening,scoring_limit", [("0", 20), ("3", 20), ("3", 1)])
def test_15_screening_budget_is_independent_of_scoring_limit(monkeypatch, screening, scoring_limit):
    monkeypatch.setenv(job_screening.SCREENING_MAX_PER_RUN_ENV, screening)
    with scoring_only(), patch.object(service, "capture_stdout_lines",
                                      return_value=(no_scores(), ())) as scoring:
        service.run_unscored_job_backlog(resume_hash="resume", limit=scoring_limit, minimum_rule_score=0)
    assert scoring.call_args.kwargs["limit"] == scoring_limit
    assert scoring.call_args.kwargs["screening_budget"].limit == int(screening)


# -------------------------------------------- 16: cache hits vs paid requests
def test_16_cache_hits_are_not_paid_requests_or_budget_deferrals(monkeypatch):
    same = dict(company="Acme Analytics", title="Senior Data Engineer")
    jobs = [new_job(1, **same), new_job(2, **same), new_job(3)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        summary, client = run_batch(world, jobs, budget=1)
        metrics = provider_metrics(client)["tavily"]
        assert len(world.network.paid()) == 1 == metrics["search_requests"] == client.search_request_budget.attempted
        assert metrics["cache_hits"] == 1
        # The identical query was answered from the run's cache even though the
        # budget was then exhausted; only the third, different query was deferred.
        assert attempt("job2")["official_url_status"] == "OFFICIAL_NOT_FOUND"
        assert attempt("job3")["official_url_status"] is None and pending("job3") is not None
        assert summary.accounting["paid_search_deferred"] == 1


# -------------------------------------------- 17: raw records vs identities
def greenhouse(n, record_key, source, status, **extra):
    url = f"https://job-boards.greenhouse.io/industrialelectricmanufacturing/jobs/{n}"
    job = dict(record_key=record_key, source=source, official_url_status=status,
               exact_posting_key=f"{source}|{record_key}-id")
    if status == "FOUND_VERIFIED":
        job.update(official_job_url=url, verified_posting_key=f"greenhouse:{n}",
                   verified_posting_key_source="official_found_verified", verified_posting_key_trust="trusted")
    else:
        job.update(resolved_candidate_url=url)
    job.update(extra)
    return job


def test_17_duplicate_raw_records_do_not_inflate_posting_identities():
    iem = [greenhouse(4526002009, "bebee-iem", "bebee", "MATCHED_UNVERIFIED"),
           greenhouse(4526002009, "remotehunter-iem", "remotehunter", "MATCHED_UNVERIFIED")]
    metrics = posting_identity_metrics(iem)
    assert (metrics["raw_records"], metrics["established_posting_identities"]) == (2, 1)
    # The verified records of the same posting are the same established identity.
    everything = iem + [greenhouse(4526002009, f"{s}-iem", s, "FOUND_VERIFIED")
                        for s in ("glassdoor", "linkedin", "wellfound")]
    metrics = posting_identity_metrics(everything)
    assert (metrics["raw_records"], metrics["established_posting_identities"]) == (5, 1)
    assert metrics["verified_posting_identities"] == 1 and metrics["matched_only_posting_identities"] == 0
    # LinkedIn cooldown cohort: fifteen records, eight LinkedIn posting IDs.
    ids = [4400000001, 4400000002, 4400000003, 4400000004, 4400000005, 4400000006, 4400000007, 4400000008]
    cohort = [dict(record_key=f"li{i}", source="linkedin", exact_posting_key=f"linkedin|{ids[i % 8]}")
              for i in range(15)]
    metrics = posting_identity_metrics(cohort)
    assert (metrics["raw_records"], metrics["source_posting_identities"]) == (15, 8)
    assert metrics["established_posting_identities"] == 0


def test_17_similar_postings_are_never_merged_and_unresolved_are_separate():
    lookalikes = [dict(record_key=f"r{i}", source="lensa", title="Data Engineer", company_name="Acme",
                       location="Remote", exact_posting_key=f"lensa|record:r{i}") for i in range(3)]
    other_sources = [dict(record_key="z1", source="ziprecruiter", exact_posting_key="ziprecruiter|9"),
                     dict(record_key="b1", source="bebee", exact_posting_key="bebee|9")]
    tracking = [dict(record_key="t1", source="ladders", exact_posting_key="ladders|https://t.example/f/a/x")]
    metrics = posting_identity_metrics(lookalikes + other_sources + tracking)
    assert metrics["raw_records"] == 6 and metrics["unresolved_records"] == 4
    assert metrics["source_posting_identities"] == 2 and metrics["established_posting_identities"] == 0
    # An unverified match with an unusable URL is not an established identity.
    weak = dict(record_key="w", source="bebee", official_url_status="MATCHED_UNVERIFIED",
                resolved_candidate_url="https://boards-api.greenhouse.io/v1/boards/acme",
                exact_posting_key="bebee|record:w")
    assert measured_posting_identity(weak)[0] == "unresolved"


# -------------------------------------------- 18: protections preserved
def test_18_budget_deferral_never_demotes_or_renews_a_matched_posting(monkeypatch):
    jobs = [new_job(1)]
    matched = "https://job-boards.greenhouse.io/acme/jobs/4012345"
    earlier = NOW - timedelta(days=8)
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        seed_attempt("job1", status="enriched", attempt_count=3, attempted_at=earlier,
                     official_status="MATCHED_UNVERIFIED", official_source="search", official_at=earlier,
                     reason="identity accepted; employer ownership of the ATS tenant not independently established",
                     final_url=matched, http_status=200)
        selected = daily_selection({"job1"})
        run_batch(world, selected, budget=0)
        row = attempt("job1")
        assert row["official_url_status"] == "MATCHED_UNVERIFIED" and row["attempt_count"] == 3
        assert abs(row["official_url_resolved_at"].astimezone(timezone.utc) - earlier) < timedelta(seconds=1)
        assert enrich_jobs.needs_official_resolution(loaded("job1"))


def test_18_budget_deferral_writes_no_identity_or_ownership_evidence(monkeypatch):
    jobs = [new_job(1)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        run_batch(world, jobs, budget=0)
        with database.get_connection() as connection:
            row = connection.execute(
                "SELECT official_job_url, verified_posting_key, verified_posting_key_source,"
                " verified_posting_key_trust, ownership_registry_entry_id FROM job_enrichment_attempts"
                " WHERE record_key='job1'").fetchone()
        assert row == (None, None, None, None, None)


def test_planner_counts_budget_deferrals_separately_from_failed_retries(monkeypatch):
    with disposable_enrichment_database():
        jobs = [new_job(1), new_job(2)]
        seed(jobs)
        seed_attempt("job1", status="blocked", attempt_count=1, attempted_at=NOW - timedelta(days=1),
                     official_status="SEARCH_DEFERRED", official_source="search",
                     official_at=NOW - timedelta(days=1), reason=MARKER)
        seed_attempt("job2", status="blocked", attempt_count=1, attempted_at=NOW - timedelta(days=1),
                     official_status="OFFICIAL_NOT_FOUND", official_source="search",
                     official_at=NOW - timedelta(days=1), reason="nothing")
        record_search("job2")   # its one more search is already used
        selected, stats = planned()
        assert [job["record_key"] for job in selected] == ["job1"]
        assert stats["paid_search_deferred"] == 1 and stats["eligible_deferred_retries"] == 0
        assert stats["cooldown"] == 1


def test_9_partial_reuse_lists_only_this_runs_stages(monkeypatch):
    jobs = [new_job(1)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        # An earlier deferral completed only the employer/ATS stage, a day ago.
        seed_attempt("job1", status="blocked", attempt_count=0, attempted_at=NOW - timedelta(days=1))
        seed_pending("job1", since=NOW - timedelta(days=1), employer_at=NOW - timedelta(days=1))
        selected = daily_selection({"job1"})
        run_batch(world, selected, budget=0)
        assert world.stages.stages_for("job1") == [(resolver.SEARCH_STAGE,)]   # employer stage reused
        assert world.source.fetched == []                                        # R-01: alert waits for search
        row, stages = attempt("job1"), pending("job1")
        assert row["attempt_count"] == 0 and row["official_url_status"] is None
        # The reused employer stage keeps its original time. Nothing new was
        # retrieved, so the earlier deferral stands as written.
        assert abs(stages["employer_ats_completed_at"].astimezone(timezone.utc)
                   - (NOW - timedelta(days=1))) < timedelta(seconds=1)
        assert stages["source_completed_at"] is None
        assert stages["deferral_count"] == 1
