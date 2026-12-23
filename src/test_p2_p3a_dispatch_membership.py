"""Offline regressions for the cached P5 posting-group membership used by automatic dispatch checks.

Membership is cached per process and revalidated at every check against the association inputs of
every record; application status is always read fresh. Each check is compared with the reference
decision from one complete P5 association snapshot (the full posting_associations view).
"""

import pytest

from src import database, drain_enrichment_backlog as backlog, enrich_jobs
from src.repositories import recommendation_repository as repo
from src.test_p2_p3a_enrichment_queue import POSTING, dispatch_spy, queue, seed_alert, seed_reuse_bridge
from src.test_p5b_duplicate_identity import (
    BOARD, COMPANY, GH, OTHER_BOARD, OTHER_COMPANY, OTHER_GH, admit_board, effective_actions, isolated_db,
    save_proven,
)

OTHER_POSTING = "https://www.linkedin.com/jobs/view/7654/"
REAL_GUARD = enrich_jobs.skip_automatic_enrichment_dispatch


@pytest.fixture(autouse=True)
def fresh_membership():
    reset = getattr(enrich_jobs, "reset_dispatch_membership_cache", lambda: None)
    reset()
    yield
    reset()


def reference_decision(job):
    """The pre-cache decision: one complete association snapshot, then the unchanged exclusion rules."""
    with database.get_connection() as connection:
        enrich_jobs._register_enrichment_posting_status(connection)
        cursor = connection.execute("SELECT * FROM enrichment_posting_status WHERE record_key = ?",
                                    [job["record_key"]])
        row = cursor.fetchone()
        if row is None:
            return False
        current = dict(zip((column[0] for column in cursor.description), row))
    if current["apply_url"] != job["apply_url"]:
        return True
    current["requires_trusted_posting_key"] = job.get("requires_trusted_posting_key")
    return enrich_jobs.automatic_enrichment_exclusion(current) is not None


def guarded(job, skips=None):
    """Cached decision, asserted equal to the full-snapshot reference decision."""
    decision = REAL_GUARD(job, {} if skips is None else skips)
    assert decision == reference_decision(job), job["record_key"]
    return decision


def plan(key, url=POSTING):
    return {"record_key": key, "apply_url": url, "application_status_group": "planned"}


def stats():
    assert hasattr(enrich_jobs, "dispatch_membership_stats"), "no cached dispatch membership"
    return dict(enrich_jobs.dispatch_membership_stats())


def count_association_views(monkeypatch):
    calls = []
    original = enrich_jobs._register_posting_associations

    def counting(connection, **kwargs):
        calls.append(1)
        return original(connection, **kwargs)
    monkeypatch.setattr(enrich_jobs, "_register_posting_associations", counting)
    return calls


@pytest.mark.grouping_off
def test_batch_checks_build_membership_once_without_full_association_views(isolated_db, monkeypatch):
    for index in range(5):
        seed_alert(f"job-{index}", native=str(4000 + index), url=f"https://www.linkedin.com/jobs/view/{4000 + index}/")
    jobs = queue()
    assert len(jobs) == 5
    views = count_association_views(monkeypatch)
    worker = dispatch_spy(monkeypatch)
    enrich_jobs.process_enrichment_batch(jobs, client=None)
    assert worker.call_count == 5
    assert views == []                        # no full posting_associations rebuild per dispatch check
    assert stats()["full_builds"] == 1 and stats()["refreshes"] == 0 and stats()["reused_checks"] == 4


@pytest.mark.grouping_off
@pytest.mark.parametrize("status", ["applied", "removed"])
def test_status_committed_during_batch_stops_later_alias_and_cross_source_members(isolated_db, monkeypatch, status):
    board = admit_board(BOARD, COMPANY)
    save_proven("li-member", GH, board)                       # LinkedIn observation of the verified posting
    save_proven("wf-member", GH, board, source="wellfound")   # another source, same scoped P5 group
    with database.get_connection() as connection:            # both sources link the same employer posting
        connection.execute("UPDATE raw_jobs SET apply_url = ? WHERE record_key IN ('li-member', 'wf-member')", [GH])
    seed_alert("first", native="7654", url=OTHER_POSTING)
    seed_alert("alias")
    seed_alert("handled")                                     # exact alias of "alias"
    li = {row["record_key"]: row for row in queue(inventory=True)}["li-member"]
    assert li["application_status_group"] == {r["record_key"]: r for r in queue(inventory=True)}[
        "wf-member"]["application_status_group"]
    jobs = [plan("first", OTHER_POSTING), plan("li-member", li["apply_url"]), plan("alias")]
    for job in jobs:
        assert guarded(job) is False                          # warm cache: all New
    builds = stats()["full_builds"]

    def commit_actions(**kwargs):
        if kwargs["job"]["record_key"] == "first":
            repo.update_application_status("wf-member", status)
            repo.update_application_status("handled", status)
        return enrich_jobs.failed_processing_result(kwargs["job"], RuntimeError("offline worker spy"))
    worker = dispatch_spy(monkeypatch)
    worker.side_effect = commit_actions
    enrich_jobs.process_enrichment_batch(jobs, client=None)   # the real guard runs before every dispatch
    assert [call.kwargs["job"]["record_key"] for call in worker.call_args_list] == ["first"]
    assert stats()["full_builds"] == builds and stats()["refreshes"] == 0    # status-only writes: no rebuild
    assert effective_actions()["li-member"] == effective_actions()["alias"] == status
    skips = {}
    assert [guarded(job, skips) for job in jobs] == [False, True, True]       # equal to the full-snapshot reference
    assert {key: value[1] for key, value in skips.items()} == {"li-member": status, "alias": status}


def test_identity_correction_during_batch_consolidates_group_for_next_check(isolated_db, monkeypatch):
    seed_alert("handled")
    seed_alert("first", native="7654", url=OTHER_POSTING)
    seed_alert("corrected", native="5678")                    # same URL, different native ID: separate group
    repo.update_application_status("handled", "applied")
    assert guarded(plan("corrected")) is False
    before = stats()
    with database.get_connection() as connection:            # identity correction committed mid-batch
        connection.execute("UPDATE raw_jobs SET source_job_id = '1234' WHERE record_key = 'corrected'")
    assert effective_actions()["corrected"] == "applied"
    assert guarded(plan("corrected")) is True
    after = stats()
    assert after["refreshes"] == before["refreshes"] + 1 and after["recomputed_records"] == before[
        "recomputed_records"] + 1


@pytest.mark.grouping_off
def test_offline_verified_reuse_during_batch_consolidates_group_for_next_check(isolated_db, monkeypatch):
    seed_reuse_bridge(status="removed")
    assert effective_actions()["unresolved"] == "new"
    assert guarded(plan("unresolved")) is False
    receiver = {row["record_key"]: row for row in queue(inventory=True)}["receiver"]
    assert enrich_jobs.prepare_verified_candidate_metadata_before_queue([receiver], 80)["offline_reused"] == 1
    assert effective_actions()["unresolved"] == "removed"
    assert guarded(plan("unresolved")) is True


@pytest.mark.grouping_off
def test_drain_rechecks_after_offline_reuse_with_rebuilt_membership(isolated_db, monkeypatch):
    seed_reuse_bridge(status="removed")
    receiver = {row["record_key"]: row for row in queue(inventory=True)}["receiver"]
    unresolved = plan("unresolved")
    assert guarded(unresolved) is False
    processed = backlog.process_one(dict(receiver), client=None)
    assert processed is not None and processed.stored_status == "enriched"   # offline reuse, no dispatch
    assert guarded(unresolved) is True


def test_new_posting_records_during_batch_separate_contested_group(isolated_db):
    seed_alert("handled")
    seed_alert("alias")
    repo.update_application_status("handled", "removed")
    assert guarded(plan("alias")) is True
    save_proven("scope-a", GH, admit_board(BOARD, COMPANY), source_id="1234")
    save_proven("scope-b", OTHER_GH, admit_board(OTHER_BOARD, OTHER_COMPANY), source_id="1234")
    assert effective_actions()["alias"] == "new"              # contested native ID: alias separated
    assert guarded(plan("alias")) is False


def test_removed_posting_record_releases_alias(isolated_db):
    seed_alert("handled")
    seed_alert("alias")
    repo.update_application_status("handled", "applied")
    assert guarded(plan("alias")) is True
    with database.get_connection() as connection:
        connection.execute("DELETE FROM application_status WHERE record_key = 'handled'")
        connection.execute("DELETE FROM raw_jobs WHERE record_key = 'handled'")
    assert guarded(plan("alias")) is False
    assert guarded(plan("handled")) is False                  # missing record keeps existing behavior


def test_conflicting_statuses_keep_existing_outcomes(isolated_db):
    for key in ("applied", "removed", "untouched"):
        seed_alert(key)
    repo.update_application_status("applied", "applied")
    repo.update_application_status("removed", "removed")
    skips = {}
    assert [guarded(plan(key), skips) for key in ("applied", "removed", "untouched")] == [True, True, False]
    assert skips == {}                                        # disputed group: no handled-skip diagnostics


def test_stale_selected_url_and_low_level_jobs_keep_existing_behavior(isolated_db):
    seed_alert("selected")
    assert guarded(plan("selected", "https://www.linkedin.com/jobs/view/9999/")) is True
    assert enrich_jobs.skip_automatic_enrichment_dispatch({"record_key": "selected", "apply_url": POSTING}, {}) \
        is False
    assert stats()["full_builds"] == 1


def test_dispatch_owns_a_fresh_snapshot_without_accepting_caller_transactions(isolated_db):
    seed_alert("selected")
    job = plan("selected")
    with database.get_connection() as caller:
        caller.execute("BEGIN TRANSACTION")
        caller.execute("INSERT INTO application_status (record_key, status) VALUES ('selected', 'removed')")

        with pytest.raises(TypeError, match="unexpected keyword argument 'connection'"):
            REAL_GUARD(job, {}, connection=caller)
        assert caller.execute(
            "SELECT status FROM application_status WHERE record_key = 'selected'"
        ).fetchone() == ("removed",)
        assert guarded(job) is False
        caller.execute("COMMIT")

    assert guarded(job) is True


def test_membership_rows_and_groups_match_full_association_view(isolated_db):
    board = admit_board(BOARD, COMPANY)
    save_proven("scope-a", GH, board, source_id="collision")
    save_proven("scope-b", OTHER_GH, admit_board(OTHER_BOARD, OTHER_COMPANY), source_id="collision")
    save_proven("cross", GH, board, source="wellfound")
    seed_alert("contested-alias", native="collision")
    seed_alert("alias-a")
    seed_alert("alias-b")
    seed_alert("lonely", native="7654", url=OTHER_POSTING)
    with database.get_connection() as connection:
        repo._register_posting_associations(connection)
        repo._register_effective_application_status(connection)
        cursor = connection.execute("SELECT * FROM posting_associations ORDER BY record_key")
        expected_rows = cursor.fetchall()
        expected_columns = tuple(column[0] for column in cursor.description)
        expected_groups = dict(connection.execute(
            "SELECT record_key, application_status_group FROM effective_application_status").fetchall())
        membership = enrich_jobs.dispatch_membership()
        for key in expected_groups:
            members = membership.members(connection, key)
            assert {row[0] for row in members} == {k for k, g in expected_groups.items()
                                                    if g == expected_groups[key]}
    assert expected_columns == enrich_jobs.DISPATCH_MEMBERSHIP_COLUMNS
    assert sorted(membership.association_rows()) == expected_rows
    assert len(set(expected_groups.values())) < len(expected_groups)          # real aliases present
