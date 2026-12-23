"""Bulk Remove (P22-R): one transaction, the single Remove rules, Applied never overwritten, exact Undo."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from src import database
from src.repositories import recommendation_repository as repo
from src.test_p5b_duplicate_identity import (
    GH, NOW, RESUME, alias_pair, effective_actions, isolated_db, save_proven, seed_record, stored_actions,
)
from src.ui import bulk_remove
from src.ui.jobs_snapshot import display_snapshot, jobs_snapshot

assert alias_pair and isolated_db  # pytest fixtures


def rows():
    with database.get_connection() as connection:
        return {key: (status, at) for key, status, at in connection.execute(
            "SELECT record_key, status, updated_at FROM application_status").fetchall()}


def snapshot():
    return repo.load_all_jobs(RESUME, for_session_snapshot=True)


def seed_action(key, status, at=NOW):
    with database.get_connection() as connection:
        connection.execute("INSERT INTO application_status VALUES (?, ?, ?)", [key, status, at])


def separate_jobs(*keys):
    """Different jobs: their own posting ID and employer, so no grouping layer joins them."""
    for key in keys:
        seed_record(key, company=f"Employer {key.title()} Holdings")


# Saving


def test_marks_every_ticked_job_removed_in_one_save(isolated_db):
    separate_jobs("a", "b", "c", "untouched")
    batch = repo.remove_application_statuses(["a", "b", "c"], reviewable_jobs=snapshot())
    assert batch.removed == ("a", "b", "c")
    assert stored_actions() == dict.fromkeys(("a", "b", "c"), "removed")
    assert len({at for _, at in rows().values()}) == 1  # one batch time
    assert effective_actions()["untouched"] == "new"
    assert {overlay["record_key"]: overlay["application_status"] for overlay in batch.change.overlays} == \
        dict.fromkeys(("a", "b", "c"), "removed")


def test_same_shared_status_and_conflict_rules_as_single_remove(tmp_path, monkeypatch):
    """Bulk and a loop of single Removes give identical stored and shown statuses."""
    from src.test_p5b_duplicate_identity import registry
    from src.test_recommendation_repository import create_review_supporting_tables, seed_resume_profile

    def build(name):
        monkeypatch.setattr(database, "DATA_DIR", tmp_path / name)
        (tmp_path / name).mkdir()
        monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / name / "jobs.duckdb")
        monkeypatch.setattr(registry, "now_utc", lambda: NOW)
        database.initialize_database()
        create_review_supporting_tables()
        repo.initialize_job_eligibility_table()
        seed_resume_profile(RESUME)
        # A native group with an untouched copy, a disputed group and a separate job.
        for key in ("shared-a", "shared-b", "shared-untouched"):
            seed_record(key, source_id="same-posting")
        for key in ("disputed-new", "disputed-old", "disputed-untouched"):
            seed_record(key, source_id="disputed-posting")
        seed_action("disputed-old", "new", NOW - timedelta(days=1))
        seed_record("alone")

    def shown():
        return {job["record_key"]: (job["application_status"], job["application_status_conflict"],
                                    job["application_status_record_key"]) for job in snapshot()}

    targets = ["shared-a", "disputed-new", "alone"]
    build("single")
    for key in targets:
        repo.update_application_status(key, "removed")
    single_stored, single_shown = stored_actions(), shown()
    build("bulk")
    batch = repo.remove_application_statuses(targets, reviewable_jobs=snapshot())
    assert batch.removed == tuple(targets)
    assert stored_actions() == single_stored
    assert shown() == single_shown
    assert single_shown["shared-untouched"][0] == "removed"  # shared through the group


def test_grouping_is_read_once_and_the_single_save_is_not_looped(isolated_db):
    from src.enrichment_dispatch_membership import PostingMembership

    separate_jobs(*"abcde")
    jobs = snapshot()
    with patch.object(PostingMembership, "group_members", autospec=True,
                      side_effect=PostingMembership.group_members) as groups, \
            patch.object(repo, "_register_posting_associations", side_effect=AssertionError("full graph rebuilt")), \
            patch.object(repo, "update_application_status", side_effect=AssertionError("looped single save")), \
            patch.object(repo, "_save_application_statuses", wraps=repo._save_application_statuses) as write:
        repo.remove_application_statuses(list("abcde"), reviewable_jobs=jobs)
    assert groups.call_count == 1 and sorted(groups.call_args.args[2]) == list("abcde")
    assert write.call_count == 1 and len(write.call_args.args[1]) == 5


def test_single_and_bulk_saves_share_one_write_step(isolated_db):
    separate_jobs("a", "b")
    with patch.object(repo, "_save_application_statuses", wraps=repo._save_application_statuses) as write:
        repo.update_application_status("a", "applied")
        repo.remove_application_statuses(["b"])
    assert [[row[:2] for row in call.args[1]] for call in write.call_args_list] == \
        [[("a", "applied")], [("b", "removed")]]


@pytest.mark.parametrize("failing", ["write", "after_write"])
def test_a_failed_save_changes_nothing(isolated_db, failing):
    separate_jobs("a", "b", "c")
    seed_action("b", "new", NOW)
    before = rows()
    real = repo._save_application_statuses

    def write_then_fail(connection, batch):
        real(connection, list(batch)[:1])  # part of the batch reaches the table, then the save fails
        raise RuntimeError("disk full")

    target = ("_save_application_statuses", write_then_fail) if failing == "write" else \
        ("_status_snapshot_change", lambda *args: (_ for _ in ()).throw(RuntimeError("late failure")))
    with patch.object(repo, target[0], target[1]), pytest.raises(RuntimeError):
        repo.remove_application_statuses(["a", "b", "c"], reviewable_jobs=snapshot())
    assert rows() == before


# Applied is never overwritten


def test_applied_jobs_are_skipped_and_counted(isolated_db):
    separate_jobs("applied", "new")
    seed_action("applied", "applied")
    batch = repo.remove_application_statuses(["applied", "new"], reviewable_jobs=snapshot())
    assert batch.removed == ("new",) and batch.skipped_applied == ("applied",)
    assert rows()["applied"] == ("applied", NOW)


def test_a_job_whose_other_copy_is_applied_is_skipped(isolated_db):
    # Disputed group: one copy Applied, one Removed earlier, so the untouched copy shows New.
    for key in ("applied-copy", "removed-copy", "untouched-copy"):
        seed_record(key, source_id="same-posting")
    seed_action("applied-copy", "applied", NOW)
    seed_action("removed-copy", "removed", NOW + timedelta(minutes=1))
    assert effective_actions()["untouched-copy"] == "new"
    batch = repo.remove_application_statuses(["untouched-copy"], reviewable_jobs=snapshot())
    assert batch.skipped_applied == ("untouched-copy",) and batch.removed == ()
    assert "untouched-copy" not in rows()


def test_a_job_on_a_card_showing_applied_is_skipped(alias_pair):
    # Two proven aliases of one posting share one card and one status group.
    seed_action("first", "applied")
    batch = repo.remove_application_statuses(["alias"], reviewable_jobs=snapshot())
    assert batch.skipped_applied == ("alias",)
    assert stored_actions() == {"first": "applied"}


def test_the_card_check_covers_copies_outside_the_status_group():
    jobs = [dict(record_key="shown", application_status="new"), dict(record_key="copy", application_status="applied"),
            dict(record_key="elsewhere", application_status="new")]
    cards = {"shown": ("card", 1), "copy": ("card", 1), "elsewhere": ("card", 2)}
    with patch.object(repo, "ui_duplicate_key", lambda job: cards[job["record_key"]]):
        assert repo._applied_on_same_card(["shown", "elsewhere"], jobs) == {"shown"}


def test_already_removed_jobs_keep_their_time(isolated_db):
    separate_jobs("removed", "new")
    seed_action("removed", "removed", NOW)
    batch = repo.remove_application_statuses(["removed", "new"], reviewable_jobs=snapshot())
    assert batch.already_removed == ("removed",) and rows()["removed"] == ("removed", NOW)


# Undo


def test_undo_restores_exactly_what_was_there(isolated_db):
    separate_jobs("none", "reset", "untimed", "untouched")
    seed_action("reset", "new", NOW)
    seed_action("untimed", "new", None)
    before = rows()
    batch = repo.remove_application_statuses(["none", "reset", "untimed"], reviewable_jobs=snapshot())
    assert stored_actions() == dict.fromkeys(("none", "reset", "untimed"), "removed")
    undo = repo.undo_bulk_removal(batch, reviewable_jobs=snapshot())
    assert undo.restored == ("none", "reset", "untimed") and undo.changed_since == ()
    assert rows() == before  # no saved status again for "none"; times restored, including a missing one
    assert {overlay["record_key"]: overlay["application_status"] for overlay in undo.change.overlays} == \
        dict.fromkeys(("none", "reset", "untimed"), "new")


def test_undo_skips_jobs_changed_again_and_touches_only_its_batch(isolated_db):
    separate_jobs("reapplied", "kept", "renewed", "other-batch")
    first = repo.remove_application_statuses(["reapplied", "kept", "renewed"])
    second = repo.remove_application_statuses(["other-batch"])
    repo.update_application_status("reapplied", "applied")
    repo.update_application_status("renewed", "new")
    after_changes = rows()
    undo = repo.undo_bulk_removal(first)
    assert undo.restored == ("kept",) and undo.changed_since == ("reapplied", "renewed")
    now = rows()
    assert "kept" not in now
    assert {key: now[key] for key in ("reapplied", "renewed", "other-batch")} == \
        {key: after_changes[key] for key in ("reapplied", "renewed", "other-batch")}
    assert second.removed == ("other-batch",) and now["other-batch"][0] == "removed"


def test_undo_skips_a_job_removed_again_by_hand(isolated_db):
    separate_jobs("a")
    batch = repo.remove_application_statuses(["a"])
    repo.update_application_status("a", "removed")  # a later single Remove: a newer action
    assert repo.undo_bulk_removal(batch).changed_since == ("a",)
    assert stored_actions() == {"a": "removed"}


def test_a_failed_undo_changes_nothing(isolated_db):
    separate_jobs("a", "b")
    batch = repo.remove_application_statuses(["a", "b"])
    before = rows()
    with patch.object(repo, "_status_snapshot_change", side_effect=RuntimeError("late failure")), \
            pytest.raises(RuntimeError):
        repo.undo_bulk_removal(batch, reviewable_jobs=[])
    assert rows() == before


# Session snapshot


def test_bulk_patch_needs_no_reload(isolated_db):
    separate_jobs("a", "b", "c")
    state = {}
    loads = []

    def loader(**kwargs):
        loads.append(1)
        return snapshot()
    jobs_snapshot(state, RESUME, loader)
    batch = repo.remove_application_statuses(["a", "b"], reviewable_jobs=state["jobs_snapshot"])
    bulk_remove.apply_status_change(state, batch.change, "removed")
    jobs_snapshot(state, RESUME, loader)
    shown = {job["record_key"]: job["application_status"] for job in display_snapshot(state)}
    assert len(loads) == 1 and not state["jobs_snapshot_dirty"]
    assert shown == {"a": "removed", "b": "removed", "c": "new"}


def test_ticks_count_only_visible_jobs_and_clear_on_view_change():
    state = {bulk_remove.tick_key("a"): True, bulk_remove.tick_key("b"): False,
             bulk_remove.tick_key("off-page"): True}
    assert bulk_remove.ticked_keys(state, ["a", "b", "c"]) == ["a"]
    bulk_remove.sync_view(state, ("filters", 1))
    assert not [key for key in state if key.startswith(bulk_remove.TICK_PREFIX)]
    state[bulk_remove.tick_key("a")] = True
    bulk_remove.sync_view(state, ("filters", 1))
    assert bulk_remove.ticked_keys(state, ["a"]) == ["a"]
    bulk_remove.sync_view(state, ("filters", 2))
    assert bulk_remove.ticked_keys(state, ["a"]) == []


def test_messages():
    change = repo.ApplicationStatusChange((), None)
    batch = repo.BulkRemoval(("a", "b", "c", "d", "e"), ("x",), (), (), NOW, (), change)
    assert bulk_remove.result_message({"batch": batch, "undone": None}) == \
        ("success", "5 jobs removed. 1 skipped: marked Applied.")
    undo = repo.BulkUndo(("a", "b", "c", "d"), ("e",), change)
    assert bulk_remove.result_message({"batch": batch, "undone": undo}) == \
        ("info", "4 jobs restored. 1 job left as is: changed again after removing.")


# Jobs page (real Streamlit reruns, temporary database, no network)


@pytest.fixture
def jobs_page(isolated_db):
    from streamlit.testing.v1 import AppTest
    from src.ui.daily_workflow_service import ScoringBacklogStatus

    separate_jobs("one", "two", "three", "applied")
    seed_action("applied", "applied", NOW)
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET discovered_at = ?", [datetime.now(timezone.utc)])
        for key, title in (("one", "Data Engineer I"), ("two", "Data Engineer II"),
                           ("three", "Data Engineer III"), ("applied", "Data Engineer IV")):
            connection.execute("UPDATE raw_jobs SET title = ? WHERE record_key = ?", [title, key])
    metrics = repo.reviewable_job_metrics([])
    metrics.update(raw_jobs=4, exact_postings=4, enrichment_attempts={})
    queue = dict.fromkeys(("fresh_description", "eligible_deferred_retries", "employer_verification_pending",
                           "full_jd_employer_pending", "fit_recommended_employer_pending", "cooldown",
                           "excluded", "retry_disabled", "runnable", "selected"), 0)
    queue.update(pending_employer_by_source={}, pending_employer_all_new_by_source={})
    loads = []
    real_load = repo.load_all_jobs

    def counted_load(*args, **kwargs):
        loads.append(1)
        return real_load(*args, **kwargs)
    patches = [
        patch.object(repo, "load_all_jobs", counted_load),
        patch.object(repo, "load_pipeline_operation_metrics", return_value=metrics),
        patch("src.ui.daily_workflow_service.load_scoring_backlog_status",
              return_value=ScoringBacklogStatus(RESUME, 0, 0, ())),
        patch("src.ui.daily_workflow_service.load_daily_enrichment_plan", return_value=([], queue)),
        patch("src.actionability.refresh_daily", side_effect=AssertionError("no network")),
        patch("src.ui.candidate_identity.candidates", return_value=[]),
        patch("src.ui.candidate_identity.cache_token", return_value=None),
    ]
    for item in patches:
        item.start()
    source = Path("streamlit_app.py").read_text().replace(
        "st.set_page_config(", "st.session_state['_runs'] = st.session_state.get('_runs', 0) + 1\nst.set_page_config(", 1)
    app = AppTest.from_string(source, default_timeout=60)
    app.session_state["show_saved_jobs"] = True
    app.session_state["resume_hash"] = RESUME
    app.run()
    assert not app.exception, app.exception
    yield app, loads
    for item in patches:
        item.stop()


def bulk_button(app):
    return app.button(key="bulk-remove-button")


def tick(app, key, value=True):
    return app.checkbox(key=bulk_remove.tick_key(key)).set_value(value).run()


def shown_keys(app):
    return {box.key.removeprefix(bulk_remove.TICK_PREFIX) for box in app.checkbox
            if box.key and box.key.startswith(bulk_remove.TICK_PREFIX)}


def test_page_ticks_remove_undo_and_clear(jobs_page):
    app, loads = jobs_page
    assert shown_keys(app) == {"one", "two", "three"}  # New filter
    assert bulk_button(app).label == "Mark as Removed (0)" and bulk_button(app).disabled
    assert app.checkbox(key=bulk_remove.tick_key("one")).label == "Select"
    loaded = len(loads)
    tick(app, "one")
    tick(app, "two")
    assert not app.exception, app.exception
    assert len(loads) == loaded  # ticking never reloads the jobs
    assert bulk_button(app).label == "Mark as Removed (2)" and not bulk_button(app).disabled
    runs = app.session_state["_runs"]
    bulk_button(app).click().run()
    assert not app.exception, app.exception
    assert app.session_state["_runs"] - runs == 1  # one page refresh
    assert len(loads) == loaded  # patched, not reloaded
    assert stored_actions() == {"one": "removed", "two": "removed", "applied": "applied"}
    assert [item.value for item in app.success] == ["2 jobs removed."]
    assert shown_keys(app) == {"three"}  # same New filter and page; removed jobs leave it
    assert bulk_button(app).label == "Mark as Removed (0)"  # ticks cleared
    app.button(key="bulk-remove-undo").click().run()
    assert not app.exception, app.exception
    assert stored_actions() == {"applied": "applied"}
    assert [item.value for item in app.info if "restored" in item.value] == ["2 jobs restored."]
    assert shown_keys(app) == {"one", "two", "three"}
    assert len(loads) == loaded


def test_page_skips_applied_and_says_so(jobs_page):
    app, _ = jobs_page
    next(box for box in app.selectbox if box.label == "Status").set_value("All").run()
    tick(app, "one")
    tick(app, "applied")
    bulk_button(app).click().run()
    assert not app.exception, app.exception
    assert stored_actions() == {"one": "removed", "applied": "applied"}
    assert [item.value for item in app.success] == ["1 job removed. 1 skipped: marked Applied."]
    # Both stay on the All page; every tick is cleared, including the skipped one.
    assert {"one", "applied"} <= shown_keys(app)
    assert bulk_button(app).label == "Mark as Removed (0)"
    assert not app.checkbox(key=bulk_remove.tick_key("one")).value
    assert not app.checkbox(key=bulk_remove.tick_key("applied")).value


def test_filter_change_clears_ticks(jobs_page):
    app, _ = jobs_page
    tick(app, "one")
    assert bulk_button(app).label == "Mark as Removed (1)"
    next(box for box in app.selectbox if box.label == "Status").set_value("All").run()
    assert bulk_button(app).label == "Mark as Removed (0)"
    assert not app.checkbox(key=bulk_remove.tick_key("one")).value


def test_single_buttons_still_save_one_job(jobs_page):
    app, loads = jobs_page
    loaded, runs = len(loads), app.session_state["_runs"]
    app.button(key="remove-three").click().run()
    assert not app.exception, app.exception
    assert stored_actions() == {"applied": "applied", "three": "removed"}
    assert app.session_state["_runs"] - runs == 1 and len(loads) == loaded


def test_a_failed_bulk_save_reports_and_keeps_the_ticks(jobs_page):
    app, _ = jobs_page
    tick(app, "one")
    with patch.object(repo, "_save_application_statuses", side_effect=RuntimeError("disk full")):
        bulk_button(app).click().run()
    assert stored_actions() == {"applied": "applied"}
    assert [item.value for item in app.error] == ["Could not remove the selected jobs. Nothing was changed. Please retry."]
    assert app.checkbox(key=bulk_remove.tick_key("one")).value
