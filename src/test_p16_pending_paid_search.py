"""P16 revision 2: pending paid search persisted in pending_paid_search.

Real save_enrichment_attempt, real load_jobs_to_enrich reloads and the real
plan_daily_enrichment, across separate executions. Deterministic stand-ins
only: no live HTTP, paid search or AI calls.
"""
from __future__ import annotations

from datetime import timedelta, timezone
from unittest.mock import patch

import duckdb
import httpx
import pytest

from src import database, enrich_jobs
from src.enrichment import official_job_resolver as resolver
from src.enrichment.job_description import JobDescriptionResult
from src.enrichment.public_search import SearchRequestBudget
from src.enrichment.rate_limit_cooldown import RATE_LIMIT_DEFERRED, LinkedInCooldown
from src.test_daily_workflow_service import disposable_enrichment_database
from src.test_p16_independent_budgets import (
    FULL_TEXT, MARKER, NOW, Source, Stages, attempt, daily_selection, enrichment_world, loaded, new_job,
    pending, planned, run_batch, seed, seed_attempt, seed_pending,
)

EARLIER = NOW - timedelta(days=9)
MATCHED_URL = "https://job-boards.greenhouse.io/acme/jobs/4012345"
CASES = {
    "A_no_prior": None,
    "B_not_found": dict(official_status="OFFICIAL_NOT_FOUND", reason="no official or known ATS candidates found"),
    "C_matched": dict(official_status="MATCHED_UNVERIFIED", final_url=MATCHED_URL,
                      reason="identity accepted; employer ownership of the ATS tenant not independently established"),
    "D_blocked": dict(official_status="BLOCKED", reason="all official candidates were blocked"),
}


def near(value, expected):
    return value is not None and abs(value.astimezone(timezone.utc) - expected) < timedelta(seconds=1)


class Sources(Source):
    """Adds a transport error (no response) and a partial description."""

    def __call__(self, url, client, **kwargs):
        kind = self.outcomes.get(url)
        if kind == "error":
            self.fetched.append(url)
            return JobDescriptionResult(requested_url=url, final_url=None, status="fetch_error", http_status=None,
                                        extraction_method=None, description="", word_count=0,
                                        error_message="ConnectTimeout")
        if kind == "partial":
            self.fetched.append(url)
            n = url.rsplit("/", 1)[-1]
            text = "Senior Data Engineer role building pipelines."
            return JobDescriptionResult(requested_url=url, final_url=url, status="enriched", http_status=200,
                                        extraction_method="json_ld", description=text,
                                        word_count=len(text.split()), error_message=None,
                                        resolved_title="Senior Data Engineer",
                                        resolved_company=f"Acme Analytics {n}", resolved_location="Remote")
        return super().__call__(url, client, **kwargs)


class TruncatedStages(Stages):
    """Employer discovery that runs out of its page allowance (did not complete)."""

    def __call__(self, job, client, stages=None, **kwargs):
        if resolver.DIRECT_STAGE in tuple(stages or ()):
            job.setdefault("employer_discovery_trace", []).append(
                dict(url="https://careers.example.test/", reason="public_request_budget_exhausted"))
        return super().__call__(job, client, stages=stages, **kwargs)


def run_with_circuit(world, jobs, circuit):
    client = httpx.Client(transport=httpx.MockTransport(world.network))
    client.search_request_budget = SearchRequestBudget(5)
    client.linkedin_cooldown = LinkedInCooldown()
    with client:
        return enrich_jobs.process_enrichment_batch(jobs, client, search_circuit=circuit)


# ------------------------------------------------ end-to-end cases A-D
@pytest.mark.parametrize("case", list(CASES))
def test_pending_search_survives_persistence_and_resumes(monkeypatch, case):
    prior = CASES[case]
    jobs = [new_job(1)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        if prior:
            seed_attempt("job1", status="blocked", attempt_count=2, attempted_at=EARLIER, official_source="search",
                         official_at=EARLIER, http_status=403, **prior)
        before = attempt("job1")
        # Execution 1: budget exhausted.
        run_batch(world, daily_selection({"job1"}), budget=0)
        row, owed = attempt("job1"), pending("job1")
        # 1-3: the earlier official outcome, reason and time are kept (none stays none).
        expected_status = prior["official_status"] if prior else None
        assert row["official_url_status"] == expected_status
        assert row["official_url_validation_reason"] == (prior["reason"] if prior else None)
        if prior:
            assert near(row["official_url_resolved_at"], EARLIER)
        else:
            assert row["official_url_resolved_at"] is None
        # 4: no failed-attempt increment.
        assert row["attempt_count"] == (before["attempt_count"] if before else 0)
        # 13: an earlier genuine source outcome is retained; R-01: none is invented,
        # and an exhausted search budget never opens the alert URL.
        assert (row["status"], row["http_status"]) == (("blocked", 403) if prior else ("official_resolution_only", None))
        assert world.source.fetched == []
        if case == "C_matched":
            assert row["official_job_url"] is None and loaded("job1")["resolved_candidate_url"] == MATCHED_URL
        # 6: pending state persisted with the stages that completed.
        assert owed["deferral_count"] == 1
        assert owed["employer_ats_completed_at"] is not None and owed["source_completed_at"] is None
        # 5: no new cooldown (fresh reload).
        assert enrich_jobs.needs_official_resolution(loaded("job1"))

        # Execution 2 (separate planning from the database), retry toggle OFF.
        selected = daily_selection({"job1"}, retry_failed=False)
        _, stats = planned(retry_failed=False)
        assert [j["record_key"] for j in selected] == ["job1"]                         # 7
        assert selected[0]["daily_queue_kind"] == "paid_search_deferred"               # 8
        assert stats["paid_search_deferred"] == 1 and stats["eligible_deferred_retries"] == 0
        world.stages.calls.clear()
        world.source.fetched.clear()
        run_batch(world, selected, budget=5)
        assert world.stages.stages_for("job1") == [(resolver.SEARCH_STAGE,)]           # 9: stages reused
        assert world.source.fetched == [jobs[0]["apply_url"]]                           # the alert, last
        assert len(world.network.paid()) == 1                                           # 10: search ran
        assert pending("job1") is None                                                  # 11: cleared
        final = attempt("job1")
        assert final["attempt_count"] == (before["attempt_count"] if before else 0) + 1
        assert final["official_url_status"] == ("MATCHED_UNVERIFIED" if case == "C_matched" else "OFFICIAL_NOT_FOUND")
        assert not enrich_jobs.needs_official_resolution(loaded("job1"))             # ordinary cooldown now


# ------------------------------------------------ 1, 2: pending survives non-completion
def test_1_pending_survives_an_unrelated_committed_source_failure():
    with disposable_enrichment_database():
        jobs = [new_job(1)]
        seed(jobs)
        seed_pending("job1", since=NOW - timedelta(days=1), employer_at=NOW - timedelta(days=1))
        before = pending("job1")
        failure = JobDescriptionResult(requested_url=jobs[0]["apply_url"], final_url=jobs[0]["apply_url"],
                                       status="blocked", http_status=403, extraction_method=None, description="",
                                       word_count=0, error_message="HTTP 403")
        saved = enrich_jobs.save_enrichment_attempt(job=dict(jobs[0], **{"paid_search_completed": False}),
                                                    result=failure, official_resolution=None)
        assert saved.status == "blocked" and attempt("job1")["attempt_count"] == 1
        assert pending("job1") == before


def advance_clock(days):
    """Equivalent to the clock moving ``days`` forward: every persisted time for
    the job moves back. The real planner and save code then run unchanged."""
    shift = f"INTERVAL {int(days)} DAY"
    with database.get_connection() as connection:
        connection.execute(f"UPDATE job_enrichment_attempts SET last_attempted_at = last_attempted_at - {shift},"
                           f" official_url_resolved_at = official_url_resolved_at - {shift}")
        connection.execute(f"UPDATE pending_paid_search SET pending_since = pending_since - {shift},"
                           f" last_deferred_at = last_deferred_at - {shift},"
                           f" employer_ats_completed_at = employer_ats_completed_at - {shift},"
                           f" source_completed_at = source_completed_at - {shift}")


def test_2_pending_survives_a_provider_circuit_and_resumes_next_run(monkeypatch):
    from src.ui.job_pipeline_state import derive_job_pipeline_state
    jobs = [new_job(1)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        # Execution A: paid-search budget exhausted -> pending work persisted.
        run_batch(world, daily_selection({"job1"}), budget=0)
        assert pending("job1") is not None and attempt("job1")["official_url_status"] is None

        # Execution B: the provider circuit prevents search.
        circuit = resolver.PublicSearchCircuit()
        circuit.state("tavily")["open"] = True
        run_with_circuit(world, daily_selection({"job1"}, retry_failed=False), circuit)
        assert world.network.paid() == []
        assert pending("job1") is not None                       # search never ran: still owed
        # R-01: the alert URL waits for this search, so a provider outage stays owed
        # work instead of starting a 7-day cooldown without a description. Nothing
        # new was retrieved, so nothing is written and no attempt is counted.
        assert world.source.fetched == []
        row = attempt("job1")
        assert row["official_url_status"] is None and row["attempt_count"] == 0
        assert pending("job1")["deferral_count"] == 1
        assert derive_job_pipeline_state(loaded("job1")).code == "PAID_SEARCH_PENDING"

        # Execution C: 8 days later; reload, real planner, retry toggle OFF.
        advance_clock(8)
        selected = daily_selection({"job1"}, retry_failed=False)
        assert [j["record_key"] for j in selected] == ["job1"]
        assert selected[0]["daily_queue_kind"] == "paid_search_deferred"
        world.stages.calls.clear()
        run_batch(world, selected, budget=5)
        # Stale (8-day-old) free stages were refreshed, not reused.
        assert world.stages.stages_for("job1") == [(resolver.DIRECT_STAGE,), (resolver.SEARCH_STAGE,)]
        assert world.source.fetched == [jobs[0]["apply_url"]]
        assert len(world.network.paid()) == 1                    # paid search executed
        assert pending("job1") is None                           # genuine completion cleared it
        assert attempt("job1")["official_url_status"] == "OFFICIAL_NOT_FOUND"


def test_2_an_outage_on_an_employer_only_job_stays_owed_without_a_cooldown(monkeypatch):
    """R-01 revision 2: an outage is unfinished work even when no alert is waiting."""
    jobs = [new_job(1)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        with database.get_connection() as connection:
            connection.execute("UPDATE raw_jobs SET description = ?", [FULL_TEXT])
        run_batch(world, daily_selection({"job1"}), budget=0)
        circuit = resolver.PublicSearchCircuit()
        circuit.state("tavily")["open"] = True
        run_with_circuit(world, daily_selection({"job1"}, retry_failed=False), circuit)
        assert pending("job1") is not None and attempt("job1")["official_url_status"] is None
        assert attempt("job1")["attempt_count"] == 0
        assert [j["daily_queue_kind"] for j in daily_selection({"job1"}, retry_failed=False)] == ["paid_search_deferred"]
        run_batch(world, daily_selection({"job1"}, retry_failed=False), budget=5)
        assert pending("job1") is None and attempt("job1")["official_url_status"] == "OFFICIAL_NOT_FOUND"


# ------------------------------------------------ 3, 4: clearing
def test_3_genuine_paid_search_outcome_clears_pending(monkeypatch):
    jobs = [new_job(1)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        run_batch(world, daily_selection({"job1"}), budget=0)
        assert pending("job1") is not None
        run_batch(world, daily_selection({"job1"}), budget=1)
        assert pending("job1") is None and attempt("job1")["official_url_status"] == "OFFICIAL_NOT_FOUND"


@pytest.mark.parametrize("kind", ["full", "partial"])
def test_4_the_alert_never_makes_the_owed_search_unnecessary(monkeypatch, kind):
    jobs = [new_job(1)]
    source = Sources({jobs[0]["apply_url"]: kind})
    with disposable_enrichment_database(), enrichment_world(monkeypatch, source) as world:
        seed(jobs)
        seed_attempt("job1", status="blocked", attempt_count=0, attempted_at=NOW - timedelta(days=1))
        # Employer stage completed yesterday; the source was never completed.
        seed_pending("job1", since=NOW - timedelta(days=1), employer_at=NOW - timedelta(days=1))
        run_batch(world, daily_selection({"job1"}), budget=5)
        # R-01: the owed search runs first, whatever the alert would supply.
        assert len(world.network.paid()) == 1 and source.fetched == [jobs[0]["apply_url"]]
        assert pending("job1") is None


# ------------------------------------------------ 5: only genuinely completed stages are stamped
def test_5_incomplete_stages_are_not_marked_completed(monkeypatch):
    jobs = [new_job(1)]
    source = Sources({jobs[0]["apply_url"]: "error"})
    with disposable_enrichment_database(), enrichment_world(monkeypatch, source) as world:
        monkeypatch.setattr(enrich_jobs, "resolve_official_job", TruncatedStages())
        seed(jobs)
        run_batch(world, daily_selection({"job1"}), budget=0)
        owed = pending("job1")
        assert owed is not None
        assert owed["employer_ats_completed_at"] is None          # discovery stopped early
        assert owed["source_completed_at"] is None                # alert not requested
        assert attempt("job1")["status"] == "official_resolution_only" and source.fetched == []


def test_5_policy_skipped_source_is_not_a_completed_stage():
    job = new_job(1)
    job.update(needs_description_enrichment=True, needs_official_resolution=True)
    skipped = JobDescriptionResult(requested_url=job["apply_url"], final_url=None, status="policy_skipped",
                                   http_status=None, extraction_method=None, description="", word_count=0,
                                   error_message="skipped")

    def fake_stage(job_, client, search_circuit, stages, deadline):
        if resolver.SEARCH_STAGE in stages:
            return resolver.OfficialJobResolutionResult(
                status=resolver.OFFICIAL_SEARCH_DEFERRED, official_job_url=None, official_url_source="search",
                official_url_resolved_at=NOW, official_url_confidence=None,
                official_url_validation_reason=MARKER, resolved_title=None, resolved_company=None,
                resolved_location=None)
        return None
    with patch.object(enrich_jobs, "_official_resolution_stage", fake_stage), \
         patch.object(enrich_jobs, "fetch_job_description", lambda **kw: skipped), \
         patch.object(enrich_jobs, "verify_known_official_candidate", lambda **kw: None):
        enrich_jobs.process_enrichment_job(job, client=None)
    stamps = job["paid_search_stages_completed"]
    assert enrich_jobs.STAGE_SOURCE not in stamps and enrich_jobs.STAGE_EMPLOYER_ATS in stamps


# ------------------------------------------------ 6, 12: repeated deferral
def test_6_repeated_deferral_with_nothing_new_writes_nothing(monkeypatch):
    jobs = [new_job(1)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        run_batch(world, daily_selection({"job1"}), budget=0)
        first_attempt, first_pending = attempt("job1"), pending("job1")
        writes = []
        original = enrich_jobs._write_pending_paid_search_state
        monkeypatch.setattr(enrich_jobs, "_write_pending_paid_search_state",
                            lambda *a, **k: (writes.append(a), original(*a, **k)))
        summary, _ = run_batch(world, daily_selection({"job1"}), budget=0)
        assert writes == []
        assert attempt("job1") == first_attempt and pending("job1") == first_pending
        assert "repeated deferral with nothing new retrieved: nothing written" in "\n".join(summary.log_lines)


def test_12_stale_stages_rerun_and_pending_since_is_kept(monkeypatch):
    jobs = [new_job(1)]
    stale = NOW - timedelta(days=8)
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        seed_attempt("job1", status="blocked", attempt_count=0, attempted_at=stale)
        seed_pending("job1", since=stale, employer_at=stale, source_at=stale)
        run_batch(world, daily_selection({"job1"}), budget=0)
        assert world.stages.stages_for("job1")[0] == (resolver.DIRECT_STAGE,)     # rerun, not reused
        assert world.source.fetched == []
        owed = pending("job1")
        assert near(owed["pending_since"], stale) and owed["deferral_count"] == 2
        assert owed["employer_ats_completed_at"].astimezone(timezone.utc) > NOW   # genuinely re-completed


# ------------------------------------------------ 7: transactional consistency
@pytest.mark.parametrize("prepare", ["deferral", "completion"])
def test_7_rollback_keeps_pending_state_and_evidence_consistent(monkeypatch, prepare):
    jobs = [new_job(1)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        if prepare == "completion":
            run_batch(world, daily_selection({"job1"}), budget=0)
        before_attempt, before_pending = attempt("job1"), pending("job1")

        def fail(*args, **kwargs):
            raise RuntimeError("simulated failure inside the save transaction")
        monkeypatch.setattr(enrich_jobs, "_write_pending_paid_search_state", fail)
        summary, _ = run_batch(world, daily_selection({"job1"}), budget=0 if prepare == "deferral" else 5)
        assert summary.accounting["persistence_errors"] == 1
        assert attempt("job1") == before_attempt and pending("job1") == before_pending


# ------------------------------------------------ 8: exact-posting groups
def test_8_group_resumes_the_member_that_owes_the_search(monkeypatch):
    # Same source posting ID: one exact-posting group with two records.
    owing = new_job(1, source_job_id="shared-77")
    other = new_job(2, source_job_id="shared-77", company="Acme Analytics 1")
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed([owing, other])
        seed_attempt("job1", status="blocked", attempt_count=0, attempted_at=NOW - timedelta(days=2))
        seed_pending("job1", since=NOW - timedelta(days=2), employer_at=NOW - timedelta(days=2),
                     source_at=NOW - timedelta(days=2))
        # The other member was attempted more recently, so it would be the representative.
        seed_attempt("job2", status="blocked", attempt_count=1, attempted_at=NOW - timedelta(days=1))
        inventory = enrich_jobs.load_jobs_to_enrich(limit=1, minimum_words=80, source=None, retry_failed=True,
                                                    force=False, deduplicate=False, inventory_only=True)
        groups = {j["record_key"]: j.get("application_status_group") for j in inventory}
        assert groups["job1"] == groups["job2"]
        selected, _ = planned(retry_failed=False)
        chosen = [j for j in selected if j["record_key"] in {"job1", "job2"}]
        assert [j["record_key"] for j in chosen] == ["job1"]
        assert chosen[0]["daily_queue_kind"] == "paid_search_deferred"
        run_batch(world, chosen, budget=5)
        assert world.stages.stages_for("job1") == [(resolver.SEARCH_STAGE,)]
        assert world.source.fetched == []                         # job2's evidence never used
        assert pending("job1") is None and pending("job2") is None
        assert attempt("job2")["attempt_count"] == 1              # the other member untouched


# ------------------------------------------------ 9: initialization
def test_9_initialization_is_idempotent_and_compatible_with_older_databases(tmp_path):
    path = tmp_path / "older.duckdb"
    with patch.object(database, "DATA_DIR", tmp_path), patch.object(database, "DATABASE_PATH", path):
        enrich_jobs.initialize_enrichment_tables()
        with database.get_connection() as connection:
            connection.execute("DROP TABLE pending_paid_search")   # a database from before P16
            connection.execute("INSERT INTO raw_jobs (record_key, job_fingerprint, source, title, company_name,"
                               " apply_url) VALUES ('old', 'old', 'lensa', 'Data Engineer', 'Acme', 'https://x.test/1')")
        # Read-only readers tolerate the missing table and write nothing.
        with duckdb.connect(str(path), read_only=True) as connection:
            assert not enrich_jobs.pending_paid_search_table_exists(connection)
            jobs = [dict(record_key="old")]
            enrich_jobs._annotate_pending_paid_search(connection, jobs)
            assert jobs == [dict(record_key="old")]
            from src.repositories.recommendation_repository import _pending_paid_search_by_posting
            assert _pending_paid_search_by_posting(connection) == {}
        for _ in range(2):                                         # idempotent
            enrich_jobs.initialize_enrichment_tables()
        with database.get_connection() as connection:
            columns = connection.execute(
                "SELECT column_name, data_type, is_nullable FROM information_schema.columns"
                " WHERE table_name = 'pending_paid_search' ORDER BY ordinal_position").fetchall()
            assert connection.execute("SELECT count(*) FROM raw_jobs").fetchone()[0] == 1
            assert connection.execute("SELECT count(*) FROM pending_paid_search").fetchone()[0] == 0
        assert [c[0] for c in columns] == ["record_key", "pending_since", "last_deferred_at", "deferral_count",
                                           "employer_ats_completed_at", "source_completed_at"]
        assert [c[2] for c in columns] == ["NO", "NO", "NO", "NO", "YES", "YES"]


# ------------------------------------------------ 10: visibility
def test_10_pending_search_is_visible_without_an_official_status():
    from src.ui.job_pipeline_state import PAID_SEARCH_PENDING_LABEL, derive_job_pipeline_state
    owed = dict(description_state="NEEDS_ENRICHMENT", pending_paid_search_since=NOW,
                pending_paid_search_last_deferred_at=NOW)
    state = derive_job_pipeline_state(owed)
    assert (state.code, state.label) == ("PAID_SEARCH_PENDING", PAID_SEARCH_PENDING_LABEL)
    assert ("Paid search", "pending since " + str(NOW)) in state.details
    assert "Official-resolution status" not in dict(state.details)
    # Kept on a preserved earlier outcome, and for legacy production markers.
    assert derive_job_pipeline_state(dict(owed, official_url_status="OFFICIAL_NOT_FOUND",
                                          official_url_resolved_at=EARLIER)).code == "PAID_SEARCH_PENDING"
    legacy = dict(description_state="NEEDS_ENRICHMENT", official_url_status="SEARCH_DEFERRED",
                  official_url_validation_reason=MARKER, official_url_resolved_at=NOW)
    assert derive_job_pipeline_state(legacy).code == "PAID_SEARCH_PENDING"
    # Description availability stays independent; verified postings never show it.
    assert derive_job_pipeline_state(dict(owed, description_state="FULL_JD")).code != "PAID_SEARCH_PENDING"
    assert derive_job_pipeline_state(dict(owed, official_url_status="FOUND_VERIFIED")).code != "PAID_SEARCH_PENDING"
    # A newer genuine outcome replaces it.
    assert derive_job_pipeline_state(dict(owed, official_url_status="OFFICIAL_NOT_FOUND",
                                          official_url_resolved_at=NOW + timedelta(minutes=1))).code \
        != "PAID_SEARCH_PENDING"


@pytest.mark.grouping_off
def test_10_dashboard_loader_attaches_pending_state():
    from src.repositories import recommendation_repository as repository
    from src.test_recommendation_repository import seed_review_job, with_temp_review_database

    def run():
        enrich_jobs.initialize_enrichment_tables()
        seed_review_job("job1", "Senior Data Engineer")
        seed_review_job("job2", "Senior Data Engineer")
        seed_pending("job1", since=NOW)
        rows = {row["record_key"]: row for row in repository.load_all_jobs(resume_hash=None)}
        assert rows["job1"]["pending_paid_search_since"] is not None
        assert rows["job1"].get("official_url_status") is None
        assert "pending_paid_search_since" not in rows["job2"]
    with_temp_review_database(run)


# ------------------------------------------------ 11: legacy markers end
def test_11_legacy_marker_stops_after_a_genuine_resolution(monkeypatch):
    jobs = [new_job(1)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(jobs)
        seed_attempt("job1", status="blocked", attempt_count=1, attempted_at=NOW - timedelta(days=2),
                     official_status="SEARCH_DEFERRED", official_source="search",
                     official_at=NOW - timedelta(days=2), reason=MARKER)
        assert resolver.paid_search_pending(loaded("job1"))
        selected = daily_selection({"job1"}, retry_failed=False)
        assert [j["daily_queue_kind"] for j in selected] == ["paid_search_deferred"]
        assert enrich_jobs.reusable_paid_search_stages(loaded("job1")) == frozenset()   # no stage times
        run_batch(world, selected, budget=5)
        row = attempt("job1")
        assert row["official_url_status"] == "OFFICIAL_NOT_FOUND" and pending("job1") is None
        assert not resolver.paid_search_pending(loaded("job1"))
        assert daily_selection({"job1"}) == []                    # ordinary cooldown, no loop


# ------------------------------------------------ 14, 15, 17: protections
@pytest.mark.parametrize("exclusion", ["applied", "expired", "verified"])
def test_14_genuine_exclusions_win_over_pending(monkeypatch, exclusion):
    jobs = [new_job(1)]
    with disposable_enrichment_database():
        seed(jobs)
        seed_pending("job1", since=NOW - timedelta(days=1))
        with database.get_connection() as connection:
            if exclusion == "applied":
                connection.execute("INSERT INTO application_status VALUES ('job1', 'applied', ?)", [NOW])
            elif exclusion == "expired":
                connection.execute(
                    "INSERT INTO job_enrichment_attempts (record_key, source, requested_url, status, http_status,"
                    " description_word_count, attempt_count, last_attempted_at) VALUES"
                    " ('job1', 'jobright', ?, 'fetch_error', 404, 0, 1, ?)", [jobs[0]["apply_url"], NOW])
            else:
                connection.execute(
                    "INSERT INTO job_enrichment_attempts (record_key, source, requested_url, status,"
                    " description_word_count, attempt_count, last_attempted_at, official_job_url,"
                    " official_url_status, official_url_source, official_url_resolved_at, verified_posting_key,"
                    " verified_posting_key_source, verified_posting_key_trust) VALUES ('job1', 'jobright', ?,"
                    " 'enriched', 0, 1, ?, 'https://job-boards.greenhouse.io/acme/jobs/555', 'FOUND_VERIFIED',"
                    " 'search', ?, 'greenhouse:555', 'official_found_verified', 'trusted')",
                    [jobs[0]["apply_url"], NOW, NOW])
        assert daily_selection({"job1"}, retry_failed=False) == []


def test_17_linkedin_cooldown_defers_only_the_page_after_the_owed_search(monkeypatch):
    jobs = [new_job(1, source="linkedin", apply_url="https://www.linkedin.com/jobs/view/4400000001/")]
    deferred = JobDescriptionResult(requested_url=jobs[0]["apply_url"], final_url=None, status=RATE_LIMIT_DEFERRED,
                                    http_status=None, extraction_method=None, description="", word_count=0,
                                    error_message="LinkedIn request not sent during cooldown")
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        monkeypatch.setattr(enrich_jobs, "fetch_job_description", lambda url, client, **kw: deferred)
        seed(jobs)
        seed_pending("job1", since=NOW - timedelta(days=1), employer_at=NOW - timedelta(days=1))
        summary, _ = run_batch(world, daily_selection({"job1"}), budget=5)
        # R-01: the owed search completes and is recorded; no failed attempt.
        assert len(world.network.paid()) == 1 and pending("job1") is None
        row = attempt("job1")
        assert (row["status"], row["attempt_count"], row["official_url_status"]) == (
            "official_resolution_only", 0, "OFFICIAL_NOT_FOUND")
        assert summary.totals[RATE_LIMIT_DEFERRED] == 1


def test_cli_and_targeted_entry_points_keep_pending_work():
    with disposable_enrichment_database():
        jobs = [new_job(1)]
        seed(jobs)
        seed_attempt("job1", status="blocked", attempt_count=2, attempted_at=EARLIER,
                     official_status="OFFICIAL_NOT_FOUND", official_source="search", official_at=EARLIER)
        seed_pending("job1", since=NOW - timedelta(days=1))
        cli = enrich_jobs.load_jobs_to_enrich(10, 80, None, False, False)
        assert [j["record_key"] for j in cli] == ["job1"] and cli[0]["needs_official_resolution"]
        targeted = enrich_jobs.load_jobs_to_enrich(10, 80, None, False, False, retry_official_search=True,
                                                   targeted_retry_only=True, deduplicate=False)
        assert [j["record_key"] for j in targeted] == ["job1"]
