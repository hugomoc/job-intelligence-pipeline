"""Offline whole-queue controls. No live providers, scoring or ingestion."""
from datetime import timedelta
from unittest.mock import Mock

import httpx
import pytest

from src import enrich_jobs, job_screening, workflow_observability as obs
from src.enrichment.daily_queue import Continuation, geographic_priority
from src.enrichment.queue_coverage import Coverage, OUTCOMES
from src.enrichment.public_search import SearchRequestBudget
from src.enrichment.rate_limit_cooldown import RATE_LIMIT_DEFERRED
from src.candidate_location import ResumeLocation, resolve_home_area
from src.residency_eligibility import Residency
from src.targeted_enrichment import plan_daily_enrichment
from src.test_daily_workflow_service import disposable_enrichment_database
from src.test_enrichment_recovery import job, retry, NOW
from src.test_p16_independent_budgets import (
    attempt, enrichment_world, new_job, pending, seed, seed_pending,
)
from src.ui import daily_workflow_service as service


# P17B: a candidate whose active resume says San Diego, CA (resolved from Census data).
SAN_DIEGO = resolve_home_area(ResumeLocation("San Diego", "CA"))
US_CA = Residency("US", "CA")


def keys(jobs):
    return [row["record_key"] for row in jobs]


def test_large_single_source_without_a_diagnostic_or_lensa_ceiling():
    rows = [job(f"{i:05}") for i in range(10003)]
    planned, stats = plan_daily_enrichment(rows, now=NOW)
    assert stats["runnable"] == stats["selected"] == len(rows)
    assert keys(planned) == keys(rows)


def test_uneven_sources_and_stable_within_lane_priority():
    rows = [job(f"{source}{i:03}", source=source)
            for source, n in (("a", 115), ("b", 4), ("c", 1)) for i in range(n)]
    planned, _ = plan_daily_enrichment(rows, now=NOW)
    assert "".join(j["source"] for j in planned[:11]) == "aaabbbcaaab"
    assert keys(planned) == keys(plan_daily_enrichment(rows[::-1], now=NOW)[0])
    assert sorted(keys(planned)) == keys(rows)
    assert keys(plan_daily_enrichment(rows, 7, now=NOW)[0]) == keys(planned)[:7]


@pytest.mark.parametrize("location, expected", [
    ("United States (Remote)", "remote_open"), ("Remote - US", "remote_open"),
    ("Sacramento, CA (Remote)", "remote_open"), ("San Diego, CA (Hybrid)", "hybrid_local"),
    ("Hybrid - Carlsbad, CA", "hybrid_local"), ("San Diego, TX (Hybrid)", "elsewhere"),
    ("San Diego, CA (On-site)", "onsite_local"),
    ("San Diego, CA (Onsite)", "onsite_local"),
    ("On site - Oceanside, CA", "onsite_local"),
    ("Chula Vista, CA (In-office)", "onsite_local"),
    ("In-office - Greater San Diego Area", "onsite_local"),
    ("San Diego County (Hybrid)", "hybrid_local"),
    ("Escondido, CA (Hybrid)", "hybrid_local"),
    ("Los Angeles, CA (On-site)", "accepted_state"), ("Los Angeles, CA (Hybrid)", "accepted_state"),
    ("San Diego, TX (Onsite)", "elsewhere"), ("CA (Onsite)", "accepted_state"),
    ("San Diego, CA", "local_type_unknown"), ("San Diego, CA (Not onsite)", "local_type_unknown"),
    ("San Diego, CA (Hybrid / Onsite)", "hybrid_local"),
    ("San Diego, CA (Hybrid Onsite)", "hybrid_local"),
    ("San Diego, CA (Remote, Onsite)", "unclear"),
    ("San Diego, CA (Onsite) / Los Angeles, CA", "onsite_local"),
    ("San Diego or Los Angeles, CA (Hybrid)", "hybrid_local"),
    ("Remote", "remote_check"), ("Remote - MX", "not_open"),
    ("Remote US / Canada", "remote_open"), ("", "unclear"), (None, "unclear"),
])
def test_geography_never_filters(location, expected):
    row = job(location=location)
    candidate = Residency("US", "CA")
    assert geographic_priority(row, candidate, SAN_DIEGO) == expected
    assert len(plan_daily_enrichment([row], residency=candidate, home=SAN_DIEGO)[0]) == 1
    row.update(description="Applicants must reside in Texas.")
    assert geographic_priority(row, candidate, SAN_DIEGO) == "not_open"


def test_geography_then_fresh_recent_retry_old_and_matched_backfill():
    old = NOW - timedelta(days=40)
    recent = NOW - timedelta(days=9)
    rows = [job("other", discovered_at=NOW), job("hybrid", location="San Diego, CA (Hybrid)"),
            job("old", discovered_at=old), retry("retry", discovered_at=recent),
            job("recent", discovered_at=recent), job("new", discovered_at=NOW),
            retry("matched", full=True, status="MATCHED_UNVERIFIED", discovered_at=old)]
    for row in rows[2:]:
        row["location"] = "Remote - United States"
    planned, stats = plan_daily_enrichment(rows, now=NOW, residency=US_CA, home=SAN_DIEGO)
    # "other" is a bare "Remote": remote, but it does not say where they hire.
    assert keys(planned) == ["new", "recent", "retry", "old", "matched", "other", "hybrid"]
    assert stats["selected_by_geography"] == {"remote_open": 5, "remote_check": 1, "hybrid_local": 1}


def test_local_modes_are_ordered_and_reported_separately():
    rows = [
        job("first", source="a", location="San Diego, CA (Onsite)"),
        job("second", source="a", location="San Diego, CA (Hybrid)"),
        job("third", source="a", location="Oceanside, CA (In-office)"),
        job("fourth", source="a", location="Carlsbad, CA (Hybrid)"),
        job("peer", source="b", location="Chula Vista, CA (Hybrid)"),
        job("remote", source="b", location="Remote - US"),
        job("other", source="b", location="Los Angeles, CA (Onsite)"),
    ]
    # Hybrid before on-site (user decision, December 23); each keeps the usual tie-breakers and source turns.
    for score, row in enumerate(reversed(rows), 1):
        row["rule_score"] = score
    ledger = Coverage()
    planned, stats = plan_daily_enrichment(rows, now=NOW, coverage=ledger, residency=US_CA, home=SAN_DIEGO)
    assert keys(planned) == ["remote", "second", "fourth", "peer", "first", "third", "other"]
    counts = {"remote_open": 1, "onsite_local": 2, "hybrid_local": 3, "accepted_state": 1}
    assert stats["selected_by_geography"] == stats["eligible_by_geography"] == counts
    report = ledger.finish(SearchRequestBudget(0))
    for unit in ("records", "postings"):
        assert {place: row[unit]["selected"] for place, row in report["by_geography"].items()} == counts
    reconcile(report)


@pytest.mark.parametrize("location", ["San Diego, CA (Onsite)", "San Diego, CA (Hybrid)"])
def test_local_modes_respect_existing_residency_exclusion(location):
    row = job(location=location, residency_status="INELIGIBLE")
    planned, _ = plan_daily_enrichment([row], now=NOW, residency=Residency("US", "CA"), home=SAN_DIEGO)
    assert len(planned) == 1 and planned[0]["geographic_priority"] == "not_open"


def test_repeated_interruptions_do_not_starve_backlog_or_reinstate_exclusions(tmp_path):
    cursor = Continuation(tmp_path / "order")
    rows = [job("old"), job("closed"), job("early", location="Remote US", discovered_at=NOW)]
    visited = []
    for n in range(4):
        planned, _ = plan_daily_enrichment(rows, now=NOW, resume_order=cursor.remaining())
        cursor.start(planned)
        visited.append(keys(planned)[0])
        cursor.advance()
        cursor.close()
        rows[1]["application_status"] = "removed"
        rows.append(job(f"fresh{n}", location="Remote US", discovered_at=NOW))
    assert visited[0:2] == ["early", "old"]
    assert "closed" not in visited and "fresh0" in visited
    assert "early" not in cursor.path.read_text()


def test_aliases_disputes_and_raw_record_reconciliation():
    rows = [job("one", application_status_group="verified:a"),
            job("alias", application_status_group="verified:a", source="builtin"),
            job("other", application_status_group="verified:b"),
            job("disputed", application_status_group="record:c", conflicting_posting_identity=True),
            job("removed", application_status="removed")]
    for row in rows:
        row["exact_posting_key"] = "same-contested-native"
    ledger = Coverage()
    selected, stats = plan_daily_enrichment(rows, 2, coverage=ledger)
    assert len(selected) == 2 and stats["runnable"] == 3
    report = ledger.finish(SearchRequestBudget(0), "time_limit")
    assert report["records"]["inventory"] == 5 and report["records"]["eligible"] == 4
    assert report["postings"]["inventory"] == 4 and report["postings"]["manual_limit"] == 1
    assert report["postings"]["unfinished"] == 2 and report["status"] == "interrupted"
    reconcile(report)


def reconcile(report):
    for unit in ("postings", "records"):
        row = report[unit]
        assert row["inventory"] == row["eligible"] + row["policy_excluded"]
        assert sum(row[k] for k in OUTCOMES) == row["eligible"]
        for axis in ("by_source", "by_geography"):
            for k in row:
                assert sum(cell[unit][k] for cell in report[axis].values()) == row[k]


@pytest.fixture
def offline(monkeypatch, tmp_path):
    monkeypatch.setattr(service, "checkpoint_path", lambda: tmp_path / "cursor")
    monkeypatch.setattr(service, "load_verified_reuse_candidates", lambda **kw: [])
    monkeypatch.setattr(service, "refresh_rule_matches", lambda: 0)
    monkeypatch.setattr(service, "score_backlog", Mock(side_effect=AssertionError("unexpected scoring")))
    monkeypatch.setattr(job_screening, "screen_unscreened_jobs", Mock(side_effect=AssertionError("screening")))
    monkeypatch.setattr(enrich_jobs.time, "sleep", lambda _: None)
    monkeypatch.setenv("ENRICHMENT_LENSA_DAILY_CAP", "1")
    rows = []
    monkeypatch.setattr(service, "load_jobs_to_enrich", lambda **kw: list(rows))
    monkeypatch.setattr(service, "create_http_client", lambda: httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(429, request=req))))
    yield rows
    service.score_backlog.assert_not_called()
    job_screening.screen_unscreened_jobs.assert_not_called()


def fake_result(status):
    result = enrich_jobs.existing_description_result(job())
    return enrich_jobs.EnrichmentProcessingResult(result=result, stored_status=status, stored_error=None,
                                                  identity_validation=None, official_resolution=None,
                                                  updated=False)


def test_preview_matches_execution_across_batches_and_empty(offline, monkeypatch):
    assert service.run_description_enrichment(resume_hash="x").queue_coverage["status"] == "complete"
    offline.extend(job(str(i)) for i in range(134))
    preview, stats = service.load_daily_enrichment_plan(resume_hash="x")
    assert len(preview) == stats["selected"] == 134
    seen = []
    def work(job, client, search_circuit, **kw):
        seen.append((job["record_key"], id(client), id(search_circuit), id(client.search_request_budget)))
        if len(seen) == 1:
            offline.append(dict(job, record_key="later", exact_posting_key="later"))
        if client.search_request_budget.attempted < 67:
            client.search_request_budget.reserve("tavily")
        return fake_result("no_description")
    monkeypatch.setattr(enrich_jobs, "process_enrichment_job", work)
    monkeypatch.setattr(enrich_jobs, "save_enrichment_attempt", lambda **kw: None)
    summary = service.run_description_enrichment(resume_hash="x", search_request_limit=67)
    assert [item[0] for item in seen] == keys(preview) == list(summary.processed_record_keys)
    assert len({item[1:] for item in seen}) == 1
    assert summary.search_requests == 67 and summary.queue_coverage["postings"]["unsuccessful"] == 134
    assert summary.queue_coverage["status"] == "complete"
    assert "later" in keys(service.load_daily_enrichment_plan(resume_hash="x")[0])
    reconcile(summary.queue_coverage)


@pytest.mark.parametrize("budget", [0, 2])
def test_real_pending_persistence_and_free_routes_continue(offline, monkeypatch, budget):
    rows = [new_job(n) for n in range(1, 5)]
    from src.test_p16_independent_budgets import NOW as current
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(rows)
        seed_pending("job1", since=current - timedelta(days=10))
        monkeypatch.setattr(service, "load_jobs_to_enrich", enrich_jobs.load_jobs_to_enrich)
        monkeypatch.setattr(service, "create_http_client", lambda: httpx.Client(
            transport=httpx.MockTransport(world.network)))
        result = service.run_description_enrichment(resume_hash="x", search_request_limit=budget)
        assert len(world.network.paid()) == result.search_requests == budget
        # R-01: every posting is processed; an alert is read only after its search.
        assert result.jobs_processed == 4 and len(world.source.fetched) == budget
        assert result.queue_coverage["postings"]["pending_paid_search"] == 4-budget
        assert result.queue_coverage["status"] == "incomplete"
        waiting = [key for key in keys(rows) if pending(key)]
        assert len(waiting) == 4-budget
        assert all(attempt(key)["attempt_count"] == 0 for key in waiting)
        reconcile(result.queue_coverage)


def test_host_deferral_then_other_source_save_failure_and_manual_limit(offline, monkeypatch):
    offline.extend([job("a", source="linkedin"), job("b", source="indeed"), job("c", source="dice")])
    def work(job, **kw):
        return fake_result(RATE_LIMIT_DEFERRED if job["source"] == "linkedin" else "blocked")
    def save(status, **kw):
        if status == "blocked":
            raise ValueError("guard")
    monkeypatch.setattr(enrich_jobs, "process_enrichment_job", work)
    monkeypatch.setattr(enrich_jobs, "save_enrichment_attempt", save)
    report = service.run_description_enrichment(limit=2, resume_hash="x").queue_coverage
    assert report["postings"]["host_cooldown"] == report["postings"]["persistence_error"] == 1
    assert report["postings"]["manual_limit"] == 1 and report["postings"]["remaining"] == 3
    assert report["postings"]["unsuccessful"] == 0
    reconcile(report)


def test_global_guard_and_durable_resume(offline, monkeypatch):
    offline.extend(job(str(n)) for n in range(9))
    hosts = iter(range(9))                               # five different hosts, one per job
    def limited(client, **kw):
        client.get(f"https://host{next(hosts)}.offline.invalid/example")
        return fake_result("blocked")
    monkeypatch.setattr(enrich_jobs, "process_enrichment_job", limited)
    monkeypatch.setattr(enrich_jobs, "save_enrichment_attempt", lambda **kw: None)
    report = service.run_description_enrichment(resume_hash="x").queue_coverage
    assert report["stop_reason"] == "global_rate_limit" and report["status"] == "interrupted"
    assert report["postings"]["attempted"] == 5 and report["postings"]["rate_limit"] == 4
    assert keys(service.load_daily_enrichment_plan(resume_hash="x")[0])[:4] == ["5", "6", "7", "8"]
    reconcile(report)


def test_interrupted_stage_records_observed_counts(offline, monkeypatch, tmp_path):
    offline.extend([job("a"), job("b")])
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "observability"))
    monkeypatch.setattr(enrich_jobs, "process_enrichment_job", Mock(side_effect=KeyboardInterrupt))
    run = obs.Workflow("daily")
    with obs.bind(run), pytest.raises(KeyboardInterrupt):
        service.run_description_enrichment(resume_hash="x")
    run.finish()
    events, _ = obs.read_prefix(run.directory / "events.jsonl")
    counts, = [e["metrics"] for e in events if "queue_interrupted" in e.get("metrics", {})]
    assert counts["queue_postings_unfinished"] == 2 and counts["queue_postings_attempted"] == 1
    assert counts["queue_interrupted"] == 1


def test_two_dispatch_chunks_share_the_same_budget_and_recover_free_work(monkeypatch):
    from src.test_p16_independent_budgets import EmployerStages
    jobs = [new_job(i) for i in range(1, 5)]
    ledger = Coverage()
    planned, _ = plan_daily_enrichment(jobs, coverage=ledger)
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        # The last posting is recovered free of charge from the employer's ATS.
        monkeypatch.setattr(enrich_jobs, "resolve_official_job", EmployerStages("job4"))
        seed(jobs)
        circuit, guard = service.PublicSearchCircuit(), service.RateLimitGuard()
        with httpx.Client(transport=httpx.MockTransport(world.network)) as client:
            client.search_request_budget = SearchRequestBudget(2)
            client.event_hooks["response"].append(guard.observe)
            for chunk in (planned[:2], planned[2:]):
                enrich_jobs.process_enrichment_batch(chunk, client, search_circuit=circuit,
                                                     rate_limit_guard=guard, coverage=ledger)
            report = ledger.finish(client.search_request_budget)
        assert len(world.network.paid()) == report["search_requests"] == 2
        assert report["postings"]["pending_paid_search"] == 1
        assert report["postings"]["recovered"] == 1
        assert report["by_source"]["jobright"]["search_requests"] == 2
        assert len(world.source.fetched) == 2 and pending(jobs[-1]["record_key"]) is None
        reconcile(report)


def test_recheck_does_not_admit_later_arrivals_or_count_cooling_records():
    ledger = Coverage()
    plan_daily_enrichment([job("a"), job("b"), job("c")], now=NOW, coverage=ledger)
    after = [retry("a", when=NOW), job("b"), job("c", application_status="applied"), job("new")]
    assert ledger.remaining_eligible(after, now=NOW) == dict(records=1, postings=1)


def test_checkpoint_damage_never_suppresses_work(tmp_path):
    path = tmp_path / "queue"
    cursor = Continuation(path)
    rows = [job("a"), job("b"), job("c")]
    planned, _ = plan_daily_enrichment(rows)
    cursor.start(planned)
    cursor.advance()
    cursor.close()
    with path.open("ab") as file:
        file.write(b"+")
    resumed, _ = plan_daily_enrichment(rows, resume_order=cursor.remaining())
    assert cursor.warning and keys(resumed) == ["b", "c", "a"]
    path.write_text("bad header\n")
    assert keys(plan_daily_enrichment(rows, resume_order=cursor.remaining())[0]) == keys(planned)


def test_global_stop_carries_into_another_chunk(monkeypatch):
    ledger = Coverage()
    planned, _ = plan_daily_enrichment([job("a"), job("b")], coverage=ledger)
    guard = service.RateLimitGuard()
    work = Mock(return_value=fake_result("blocked"))
    monkeypatch.setattr(enrich_jobs, "process_enrichment_job", work)
    monkeypatch.setattr(enrich_jobs, "save_enrichment_attempt", lambda **kw: None)
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(429))) as client:
        client.search_request_budget = SearchRequestBudget(0)
        enrich_jobs.process_enrichment_batch(planned[:1], client, rate_limit_guard=guard, coverage=ledger)
        guard.stopped = True
        enrich_jobs.process_enrichment_batch(planned[1:], client, rate_limit_guard=guard, coverage=ledger)
        report = ledger.finish(client.search_request_budget, "global_rate_limit")
    assert work.call_count == 1
    assert report["postings"]["rate_limit"] == 1
    reconcile(report)


@pytest.mark.parametrize("location", [
    "Not remote - United States", "Non-remote - United States",
    "United States (No remote option)",
])
def test_revision2_negated_remote_keeps_eligibility(location):
    planned, _ = plan_daily_enrichment([job(location=location)], now=NOW)
    assert len(planned) == 1 and planned[0]["geographic_priority"] == "unclear"


@pytest.mark.parametrize("state", ["applied", "removed", "expired", "new"])
def test_revision2_late_alias_informs_but_never_enlarges_cohort(state):
    ledger = Coverage()
    original = job("a", application_status_group="source:1")
    plan_daily_enrichment([original], now=NOW, coverage=ledger)
    alias = dict(original, record_key="z")
    if state == "expired":
        alias.update(previous_http_status=404, previous_requested_url=alias["apply_url"])
    else:
        alias["application_status"] = state
    expected = int(state == "new")
    assert ledger.remaining_eligible([original, alias, job("outside")], now=NOW) == {
        "records": expected, "postings": expected}


def test_revision2_due_age_source_turns_and_cooldown():
    rows = [job(str(i), source="first" if i < 4 else "second",
                pending_paid_search_since=NOW - timedelta(days=10-i),
                pending_paid_search_last_deferred_at=NOW - timedelta(minutes=i))
            for i in range(6)]
    cooling = retry("cooling", when=NOW, pending_paid_search_since=NOW - timedelta(days=30))
    ordinary = [job("local"), job("remote", location="US Remote", discovered_at=NOW)]
    planned, _ = plan_daily_enrichment([cooling, *ordinary, *reversed(rows)], now=NOW)
    assert keys(planned)[0] == "0"
    assert [k for k in keys(planned) if k.isdigit()] == ["0", "1", "2", "4", "5", "3"]
    assert [k for k in keys(planned) if not k.isdigit()] == ["remote", "local"]


@pytest.mark.grouping_off
@pytest.mark.parametrize("interrupted", [False, True])
def test_revision2_five_passes_with_new_arrivals(offline, monkeypatch, interrupted):
    """One request per pass. Arrivals outpace capacity even after an interruption."""
    from src.test_p16_independent_budgets import NOW as current
    old = [new_job(i, discovered_at=current - timedelta(days=45)) for i in (91, 92)]
    arrivals = [new_job(i, location="United States (Remote)") for i in range(1, 11)]
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed(old + arrivals)
        for i in (91, 92):
            seed_pending(f"job{i}", since=current - timedelta(days=100-i))
        visible = set(keys(old))
        def inventory(**kwargs):
            return [j for j in enrich_jobs.load_jobs_to_enrich(**kwargs) if j["record_key"] in visible]
        monkeypatch.setattr(service, "load_jobs_to_enrich", inventory)
        monkeypatch.setattr(service, "create_http_client", lambda: httpx.Client(
            transport=httpx.MockTransport(world.network)))
        process = enrich_jobs.process_enrichment_job
        def bounded(job, **kwargs):
            if interrupted and len(visited) == 3:
                raise KeyboardInterrupt
            visited.append(job["record_key"])
            return process(job=job, **kwargs)
        monkeypatch.setattr(enrich_jobs, "process_enrichment_job", bounded)
        completed = []
        for n in range(5):
            visible.update(keys(arrivals[2*n:2*n+2]))
            visited = []
            preview, _ = service.load_daily_enrichment_plan(resume_hash="x")
            if interrupted:
                with pytest.raises(KeyboardInterrupt):
                    service.run_description_enrichment(resume_hash="x", search_request_limit=1)
                assert visited == keys(preview)[:3]
                assert Continuation(service.checkpoint_path()).remaining()[0] == preview[3]["queue_token"]
            else:
                result = service.run_description_enrichment(resume_hash="x", search_request_limit=1)
                assert result.jobs_processed == len(preview)
            assert len(world.network.paid()) == n + 1
            completed.append([k for k in ("job91", "job92") if pending(k) is None])
        assert completed[0] == ["job91"]
        assert completed[1] == completed[-1] == ["job91", "job92"]
        assert all(attempt(k)["official_url_status"] == "OFFICIAL_NOT_FOUND" for k in completed[-1])


def test_revision2_restart_keeps_free_turns_but_protects_oldest_request(offline, monkeypatch):
    from src.test_p16_independent_budgets import NOW as current
    with disposable_enrichment_database(), enrichment_world(monkeypatch) as world:
        seed([new_job(1, location="US Remote"), new_job(2), new_job(3)])
        seed_pending("job2", since=current - timedelta(days=20))
        monkeypatch.setattr(service, "load_jobs_to_enrich", enrich_jobs.load_jobs_to_enrich)
        monkeypatch.setattr(service, "create_http_client", lambda: httpx.Client(
            transport=httpx.MockTransport(world.network)))
        preview, _ = service.load_daily_enrichment_plan(resume_hash="x")
        cursor = Continuation(service.checkpoint_path())
        cursor.start(sorted(preview, key=lambda j: j["record_key"]))
        cursor.close()
        result = service.run_description_enrichment(resume_hash="x", search_request_limit=1)
        assert list(result.processed_record_keys) == ["job1", "job2", "job3"]
        assert len(world.network.paid()) == result.search_requests == 1
        assert len(world.source.fetched) == 1   # R-01: only after a completed search
        assert pending("job2") is None and attempt("job2")["official_url_status"] == "OFFICIAL_NOT_FOUND"
        assert all(pending(k) and attempt(k)["attempt_count"] == 0 for k in ("job1", "job3"))


def test_revision2_skipped_debt_releases_capacity_for_later_work(offline, monkeypatch):
    offline.extend([job("first"), job("due", pending_paid_search_since=NOW), job("last")])
    cursor = Continuation(service.checkpoint_path())
    preview, _ = service.load_daily_enrichment_plan(resume_hash="x")
    cursor.start(sorted(preview, key=lambda j: keys(offline).index(j["record_key"])))
    cursor.close()
    monkeypatch.setattr(enrich_jobs, "skip_automatic_enrichment_dispatch",
                        lambda job, skips: job["record_key"] == "due")
    monkeypatch.setattr(enrich_jobs, "save_enrichment_attempt", lambda **kw: None)
    charged = []

    def work(job, client, **kwargs):
        from src.enrichment.public_search import SearchBudgetExhausted
        budget = client.search_request_budget
        budget.reserve("tavily")
        charged.append(job["record_key"])
        if job["record_key"] == "first":
            with pytest.raises(SearchBudgetExhausted):
                budget.reserve("serper")
        return fake_result("blocked")
    monkeypatch.setattr(enrich_jobs, "process_enrichment_job", work)
    result = service.run_description_enrichment(resume_hash="x", search_request_limit=2)
    assert list(result.processed_record_keys) == charged == ["first", "last"]
    assert result.search_requests == 2
