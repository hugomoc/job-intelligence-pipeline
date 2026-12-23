"""Offline regression coverage for P5 queue identity and automatic dispatch."""

from datetime import timedelta
from unittest.mock import Mock

import pytest

from src import database, drain_enrichment_backlog as backlog, enrich_jobs, targeted_enrichment
from src.repositories import recommendation_repository as repo
from src.test_p5b_duplicate_identity import (
    BOARD, COMPANY, DESCRIPTION, GH, NOW, OTHER_BOARD, OTHER_COMPANY, OTHER_GH, OTHER_REQ, RESUME,
    admit_board, effective_actions, isolated_db, save_proven, seed_record,
)

OLD = NOW - timedelta(days=14)
RECENT = NOW - timedelta(hours=1)
POSTING = "https://www.linkedin.com/jobs/view/1234/"


def seed_alert(key, *, native="1234", url=POSTING, when=RECENT, title=None):
    seed_record(key, source_id=native, description="")
    with database.get_connection() as connection:
        connection.execute(
            "UPDATE raw_jobs SET apply_url = ?, discovered_at = ?, title = coalesce(?, title) "
            "WHERE record_key = ?", [url, when, title, key],
        )


def queue(*, limit=25, force=False, retry=False, inventory=False):
    return enrich_jobs.load_jobs_to_enrich(
        limit, 80, None, retry, force, inventory_only=inventory, deduplicate=not inventory,
    )


def keys(rows):
    return [row["record_key"] for row in rows]


def set_retry(*records):
    with database.get_connection() as connection:
        connection.executemany(
            """INSERT INTO job_enrichment_attempts
               (record_key, source, requested_url, status, description_word_count,
                official_url_status, official_url_source, last_attempted_at)
               VALUES (?, 'linkedin', ?, 'fetch_error', 0, 'SEARCH_DEFERRED', 'search', ?)""",
            [(record, POSTING, OLD) for record in records],
        )


def preserve_state():
    with database.get_connection() as connection:
        return [
            connection.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall()
            for table in ("raw_jobs", "application_status", "job_enrichment_attempts")
        ]


@pytest.mark.parametrize("status, expected", [
    ("new", {"juniper", "copper"}),
    ("applied", {"copper"}),
    ("removed", {"copper"}),
])
def test_daily_and_recent_hidden_keep_independent_verified_tenants(isolated_db, status, expected):
    for key, board, company, url in (
        ("juniper", BOARD, COMPANY, GH), ("copper", OTHER_BOARD, OTHER_COMPANY, OTHER_GH),
    ):
        save_proven(key, url, admit_board(board, company), source_id="collision")
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description='', discovered_at=?", [RECENT])
        connection.execute("UPDATE job_enrichment_attempts SET status='fetch_error', last_attempted_at=?", [OLD])
    if status != "new":
        repo.update_application_status("juniper", status)
    rows = queue(inventory=True)
    assert effective_actions() == {"juniper": status, "copper": "new"}
    daily, _ = targeted_enrichment.plan_daily_enrichment(rows, 25, now=NOW)
    hidden, _ = targeted_enrichment.plan_recent_hidden_recovery(rows, [], 25, now=NOW)
    assert set(keys(daily)) == set(keys(hidden)) == expected


def test_targeted_retry_keeps_independent_rows_in_contested_native_group(isolated_db):
    save_proven("reference-a", GH, admit_board(BOARD, COMPANY), source_id="collision")
    save_proven("reference-b", OTHER_GH, admit_board(OTHER_BOARD, OTHER_COMPANY), source_id="collision")
    for key in ("pending-a", "pending-b"):
        seed_alert(key, native="collision")
    set_retry("pending-a", "pending-b")
    rows = queue(inventory=True)
    assert set(keys(targeted_enrichment.select_targeted_retries(rows))) == {"pending-a", "pending-b"}


def test_exact_aliases_still_deduplicate(isolated_db):
    seed_alert("first")
    seed_alert("second")
    assert len(queue()) == 1
    planned, _ = targeted_enrichment.plan_daily_enrichment(queue(inventory=True), 25, now=NOW)
    assert len(planned) == 1


def test_fingerprint_cannot_suppress_different_requisitions(isolated_db):
    board = admit_board(BOARD, COMPANY)
    for key, url in (("req-a", GH), ("req-b", OTHER_REQ)):
        save_proven(key, url, board)
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET job_fingerprint='same', description=''")
    assert set(keys(queue())) == {"req-a", "req-b"}


@pytest.mark.grouping_off
@pytest.mark.parametrize("status", ["applied", "removed"])
def test_automatic_queue_and_drain_exclude_handled_before_reuse(isolated_db, monkeypatch, status):
    seed_alert("handled")
    seed_alert("alias")
    seed_alert("available", native="7654", url="https://www.linkedin.com/jobs/view/7654/")
    repo.update_application_status("handled", status)
    with database.get_connection() as connection:
        connection.execute("UPDATE application_status SET updated_at=NULL")
    assert effective_actions() == {"handled": status, "alias": status, "available": "new"}
    warmup = Mock(return_value={})
    monkeypatch.setattr(enrich_jobs, "prepare_verified_candidate_metadata_before_queue", warmup)
    before = preserve_state()
    assert keys(queue(limit=1)) == ["available"]
    assert keys(backlog.pending_jobs(backlog.load_queue())) == ["available"]
    assert all(keys(call.kwargs["jobs"]) == ["available"] for call in warmup.call_args_list)
    assert preserve_state() == before


def test_automatic_official_retry_guard_and_existing_force(isolated_db):
    seed_alert("handled")
    set_retry("handled")
    repo.update_application_status("handled", "applied")
    enrich_jobs.initialize_enrichment_tables()
    before = preserve_state()
    assert queue(retry=True) == []
    assert backlog.load_queue(retry_official_search=True) == []
    assert keys(queue(force=True)) == ["handled"]
    assert preserve_state() == before


@pytest.mark.grouping_off
@pytest.mark.parametrize("url,title", [
    ("https://job-boards.greenhouse.io/different/jobs/1234", None),
    ("https://sg3email.lensa.com/ls/click", None),
    (POSTING, "Data Engineer (Requisition ID: AV-90210)"),
])
def test_unresolved_locator_or_requisition_allows_normal_validation(isolated_db, url, title):
    seed_alert("prior")
    seed_alert("changed", url=url, title=title)
    repo.update_application_status("prior", "removed")
    assert effective_actions()["changed"] == "removed"
    assert keys(queue()) == ["changed"]


@pytest.mark.grouping_off
def test_dispute_keeps_untouched_alias_runnable(isolated_db):
    for key in ("applied", "removed", "untouched"):
        seed_alert(key)
    repo.update_application_status("applied", "applied")
    repo.update_application_status("removed", "removed")
    assert keys(queue()) == ["untouched"]
    assert keys(backlog.pending_jobs(backlog.load_queue())) == ["untouched"]
    assert set(effective_actions().values()) == {"new", "applied", "removed"}


def dispatch_spy(monkeypatch):
    worker = Mock(side_effect=lambda **kwargs: enrich_jobs.failed_processing_result(
        kwargs["job"], RuntimeError("offline worker spy"),
    ))
    monkeypatch.setattr(enrich_jobs, "process_enrichment_job", worker)
    monkeypatch.setattr(enrich_jobs, "save_enrichment_attempt", Mock(return_value=None))
    return worker


def test_fresh_applied_action_stops_selected_worker(isolated_db, monkeypatch):
    seed_alert("selected")
    jobs = queue()
    repo.update_application_status("selected", "applied")
    before = preserve_state()
    worker = dispatch_spy(monkeypatch)
    result = enrich_jobs.process_enrichment_batch(jobs, client=None)
    worker.assert_not_called()
    assert result.jobs_processed == 0
    assert preserve_state() == before


def test_explicit_new_after_handled_status_allows_selected_worker(isolated_db, monkeypatch):
    seed_alert("selected")
    jobs = queue()
    repo.update_application_status("selected", "removed")
    worker = dispatch_spy(monkeypatch)
    enrich_jobs.process_enrichment_batch(jobs, client=None)
    worker.assert_not_called()
    repo.update_application_status("selected", "new")
    assert keys(queue()) == ["selected"]
    result = enrich_jobs.process_enrichment_batch(jobs, client=None)
    worker.assert_called_once()
    assert result.jobs_processed == 1


def test_drain_rechecks_current_status_before_processing(isolated_db):
    seed_alert("selected")
    planned = backlog.load_queue()
    repo.update_application_status("selected", "removed")
    processor = Mock(side_effect=lambda job, client: enrich_jobs.failed_processing_result(
        job, RuntimeError("offline worker spy"),
    ))
    loads = iter((planned, []))
    before = preserve_state()
    report = backlog.drain(None, loader=lambda: next(loads), processor=processor,
                           delay=0, emit=lambda _: None)
    processor.assert_not_called()
    assert report["processed"] == 0
    assert preserve_state() == before


@pytest.mark.grouping_off
def test_scoring_and_screening_still_have_independent_new_candidate(isolated_db):
    for key in ("handled", "eligible"):
        seed_record(key)
        with database.get_connection() as connection:
            connection.execute("""
                INSERT INTO job_matches (record_key,search_id,search_title,match_score,title_score,
                    location_score,keyword_score,freshness_score,matched_keywords,excluded_keywords,
                    reasons,is_recommended,needs_review)
                VALUES (?, 'search', 'Senior Data Engineer',90,90,100,90,80,'[]','[]','[]',true,false)
            """, [key])
    repo.update_application_status("handled", "applied")
    assert keys(repo.load_candidate_jobs(RESUME, None, 10, 0, reuse_any_model=True)) == ["eligible"]
    assert keys(repo.load_unscreened_job_eligibility_candidates(RESUME, 10)) == ["eligible"]


def test_fresh_handled_posting_skips_actual_source_dispatch_and_logs_decision(isolated_db, monkeypatch):
    seed_alert("selected")
    selected = queue()
    repo.update_application_status("selected", "removed")
    before = preserve_state()
    fetch = Mock(side_effect=AssertionError("source fetch should not start"))
    search = Mock(side_effect=AssertionError("official resolver should not start"))
    monkeypatch.setattr(enrich_jobs, "fetch_job_description", fetch)
    monkeypatch.setattr(enrich_jobs, "resolve_official_job", search)
    result = enrich_jobs.process_enrichment_batch(selected, client=None, route="standalone enrichment")
    fetch.assert_not_called()
    search.assert_not_called()
    assert result.jobs_processed == 0
    assert any(
        "'route': 'standalone enrichment'" in line
        and "'linkedin': {'removed': {'observations': 1, 'distinct_postings': 1}}" in line
        for line in result.log_lines
    )
    assert preserve_state() == before


def test_ingestion_keeps_repeated_handled_observation_and_original_action(isolated_db):
    seed_alert("prior")
    repo.update_application_status("prior", "applied")
    enrich_jobs.initialize_enrichment_tables()
    original_action = preserve_state()[1]
    alert = dict(source="linkedin", source_job_id="1234", title="Senior Data Engineer",
                 company_name=COMPANY, apply_url=POSTING, description="")
    inserted, repeated = database.insert_jobs([alert], {"email_message_id": "new-alert"})
    assert (inserted, repeated) == (1, 0)
    before = preserve_state()
    assert len(before[0]) == 2
    assert before[1] == original_action
    assert queue() == []
    assert preserve_state() == before


def test_cli_force_preserves_explicit_dispatch(isolated_db, monkeypatch):
    from contextlib import nullcontext
    import sys

    seed_alert("selected")
    repo.update_application_status("selected", "applied")
    worker = dispatch_spy(monkeypatch)
    monkeypatch.setattr(enrich_jobs, "create_http_client", lambda: nullcontext(object()))
    monkeypatch.setattr(sys, "argv", ["enrich_jobs", "--force", "--limit", "1", "--delay", "0"])
    enrich_jobs.main()
    worker.assert_called_once()
    assert worker.call_args.kwargs["job"]["record_key"] == "selected"


@pytest.mark.grouping_off
def test_identity_validation_remains_eligible_on_official_retry(isolated_db):
    seed_alert("selected")
    set_retry("selected")
    repo.update_application_status("selected", "removed")
    with database.get_connection() as connection:
        connection.execute("UPDATE job_enrichment_attempts SET official_url_status='INSUFFICIENT_IDENTITY'")
    assert keys(backlog.load_queue(retry_official_search=True)) == ["selected"]


@pytest.mark.grouping_off
def test_fresh_dispute_releases_untouched_alias_for_normal_dispatch(isolated_db, monkeypatch):
    for key in ("a", "b", "untouched"):
        seed_alert(key)
    planned = [row for row in queue(inventory=True) if row["record_key"] == "untouched"]
    worker = dispatch_spy(monkeypatch)
    repo.update_application_status("a", "removed")
    enrich_jobs.process_enrichment_batch(planned, client=None)
    worker.assert_not_called()
    repo.update_application_status("b", "applied")
    enrich_jobs.process_enrichment_batch(planned, client=None)
    worker.assert_called_once()
    assert worker.call_args.kwargs["job"]["record_key"] == "untouched"


@pytest.mark.grouping_off
def test_official_retry_drain_counts_observations_and_exact_groups_separately(isolated_db):
    seed_alert("first")
    seed_alert("alias")
    set_retry("first", "alias")
    repo.update_application_status("first", "applied")
    report = backlog.drain(None, retry_official_search=True, delay=0, emit=lambda _: None)
    assert report["processed"] == 0
    assert report["automatic_handled_skips"] == {
        "route": "drain official retry", "observations": 2, "distinct_postings": 1,
        "by_source": {"linkedin": {"applied": {"observations": 2, "distinct_postings": 1}}},
    }



def test_first_attempt_drain_does_not_count_a_complete_description(isolated_db):
    seed_alert("complete", url="https://www.glassdoor.com/partner/jobListing.htm?jobListingId=1234")
    with database.get_connection() as connection:
        connection.execute(
            "UPDATE raw_jobs SET source='glassdoor', description=? WHERE record_key='complete'",
            [DESCRIPTION],
        )
    repo.update_application_status("complete", "removed")
    report = backlog.drain(None, delay=0, emit=lambda _: None)
    assert report["processed"] == 0
    assert report["automatic_handled_skips"]["observations"] == 0


def seed_reuse_recipient(key, *, native, url, company=COMPANY):
    seed_record(key, source_id=native, company=company, description="")
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET apply_url=? WHERE record_key=?", [url, key])


def assert_reused_from(key, donor):
    with database.get_connection() as connection:
        assert connection.execute("""
            SELECT matched_prior_record_key, official_url_status, verified_posting_key_source
            FROM job_enrichment_attempts WHERE record_key=?
        """, [key]).fetchone() == (donor, "FOUND_VERIFIED", "employer_ownership_verified")


@pytest.mark.grouping_off
def test_offline_reuse_splits_newly_contested_queue_and_clears_borrowed_score(isolated_db):
    from src.test_p5b_duplicate_identity import (
        assessment_rows, physical_jobs, save_legacy_score, store_assessment,
    )

    save_proven("anchor-a", GH, admit_board(BOARD, COMPANY), source_id="collision")
    save_proven("donor-b", OTHER_GH, admit_board(OTHER_BOARD, OTHER_COMPANY), source="wellfound")
    seed_reuse_recipient("receiver", native="collision", url=OTHER_GH, company=OTHER_COMPANY)
    seed_alert("unresolved-a", native="collision", when=RECENT)
    seed_alert("unresolved-b", native="collision", when=RECENT + timedelta(minutes=1))
    saved = store_assessment("anchor-a")
    save_legacy_score("anchor-a")
    with database.get_connection() as connection:
        connection.execute("UPDATE resume_job_scores SET scored_at=current_timestamp")
    history = assessment_rows()
    initial = {row["record_key"]: row for row in queue(inventory=True)}
    assert initial["unresolved-a"]["application_status_group"] == initial["unresolved-b"]["application_status_group"]
    assert initial["unresolved-a"]["ai_score"] == initial["unresolved-b"]["ai_score"] == 95

    rows = {row["record_key"]: row for row in queue()}
    assert_reused_from("receiver", "donor-b")
    assert list(rows) == ["unresolved-b", "unresolved-a"]
    assert rows["unresolved-a"]["application_status_group"] != rows["unresolved-b"]["application_status_group"]
    assert all(row["ai_score"] is None for row in rows.values())
    assert all(row["conflicting_posting_identity"] for row in rows.values())
    persisted = physical_jobs()
    assert persisted["anchor-a"]["candidate_assessment_id"] == saved
    assert all(persisted[key].get("candidate_assessment_id") is None for key in rows)
    assert assessment_rows() == history


def seed_reuse_bridge(*, status="new"):
    save_proven("donor", GH, admit_board(BOARD, COMPANY), source="wellfound")
    seed_reuse_recipient("receiver", native="bridge", url=GH)
    seed_alert("unresolved", native="bridge")
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET apply_url=? WHERE record_key='donor'", [POSTING])
    if status != "new":
        repo.update_application_status("donor", status)


@pytest.mark.grouping_off
def test_offline_reuse_reapplies_handled_guard_to_newly_linked_observation(isolated_db):
    seed_reuse_bridge(status="removed")
    assert effective_actions()["unresolved"] == "new"
    skips = {}
    selected = enrich_jobs.load_jobs_to_enrich(25, 80, None, False, False, handled_skips=skips)
    assert_reused_from("receiver", "donor")
    assert effective_actions()["unresolved"] == "removed"
    assert selected == []
    assert skips["unresolved"][:2] == ("linkedin", "removed")
    with database.get_connection() as connection:
        assert connection.execute("SELECT record_key, status FROM application_status").fetchall() == [
            ("donor", "removed"),
        ]
        assert connection.execute("SELECT count(*) FROM raw_jobs").fetchone() == (3,)


@pytest.mark.grouping_off
def test_offline_reuse_preserves_representative_for_unchanged_exact_group(isolated_db):
    seed_reuse_bridge()
    seed_alert("same-group-alias", native="bridge")
    selected = queue()
    assert_reused_from("receiver", "donor")
    assert len(selected) == 1
    assert selected[0]["record_key"] in {"unresolved", "same-group-alias"}


@pytest.mark.grouping_off
@pytest.mark.parametrize("split", [False, True])
def test_drain_reconciles_processed_posting_with_current_p5_group(isolated_db, split):
    if split:
        board = admit_board(BOARD, COMPANY)
        save_proven("initial-scope", GH, board, source_id="collision")
        save_proven("separate-scope-a", GH, board, source="wellfound", source_id="outside")
        save_proven("donor-b", OTHER_GH, admit_board(OTHER_BOARD, OTHER_COMPANY), source="wellfound")
        seed_reuse_recipient("receiver", native="collision", url=OTHER_GH, company=OTHER_COMPANY)
        seed_record("later", source="wellfound", source_id="outside", description="")
    else:
        seed_reuse_bridge()
        seed_alert("later", native="bridge")

    def inventory():
        rows = {job["record_key"]: job for job in queue(inventory=True)}
        return [dict(rows[key], needs_description_enrichment=True) for key in ("receiver", "later")]

    calls = []
    start = inventory()
    assert start[0]["application_status_group"] == start[1]["application_status_group"]

    def process(job, client):
        calls.append(job["record_key"])
        if job["record_key"] == "receiver":
            assert enrich_jobs.prepare_verified_candidate_metadata_before_queue([job], 80)["offline_reused"] == 1
            return enrich_jobs.EnrichmentProcessingResult(
                result=enrich_jobs.existing_description_result(job), stored_status="enriched",
                stored_error=None, identity_validation=None, official_resolution=None, updated=True,
            )
        return enrich_jobs.failed_processing_result(job, RuntimeError("offline processor"))

    report = backlog.drain(None, batch_size=1, delay=0, loader=inventory, processor=process, emit=lambda _: None)
    assert_reused_from("receiver", "donor-b" if split else "donor")
    assert calls == (["receiver", "later"] if split else ["receiver"])
    assert report["processed"] == len(calls)


@pytest.mark.grouping_off
def test_targeted_cli_guards_each_probe_once_and_each_worker_twice(isolated_db, tmp_path, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    import sys

    from src import retry_targeted_enrichment as targeted

    seed_alert("a")
    seed_alert("b", native="5678", url="https://www.linkedin.com/jobs/view/5678/")
    set_retry("a", "b")
    probe = targeted.probe_search
    probe_guard = Mock(wraps=targeted.skip_automatic_enrichment_dispatch)
    worker_guard = Mock(wraps=backlog.skip_automatic_enrichment_dispatch)
    search = Mock(return_value=[object()])
    monkeypatch.setattr(targeted, "skip_automatic_enrichment_dispatch", probe_guard)
    monkeypatch.setattr(backlog, "skip_automatic_enrichment_dispatch", worker_guard)
    monkeypatch.setattr(targeted, "probe_search",
                        lambda jobs, client, **kw: probe(jobs, client, search=search, **kw))
    monkeypatch.setattr(targeted, "create_http_client",
                        lambda: nullcontext(SimpleNamespace(event_hooks={})))
    worker = Mock(side_effect=lambda **kw: enrich_jobs.failed_processing_result(
        kw["job"], RuntimeError("offline targeted worker"),
    ))
    monkeypatch.setattr(backlog, "process_enrichment_job", worker)
    monkeypatch.setattr(sys, "argv", [
        "retry_targeted_enrichment", "--resume-hash", RESUME, "--max-jobs", "2", "--delay", "0",
        "--report", str(tmp_path / "targeted.json"),
    ])
    targeted.main()

    assert search.call_count == probe_guard.call_count == 2
    assert worker.call_count == 2
    assert worker_guard.call_count == 4
