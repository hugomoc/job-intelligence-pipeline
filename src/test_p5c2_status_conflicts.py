"""Record-local actions and shared, conflict-aware reads."""

from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from src import database, enrich_jobs, targeted_enrichment
from src.repositories import recommendation_repository as repo
from src.test_p5b_duplicate_identity import (
    COMPANY, GH, GH_ALIAS, NOW, OTHER_BOARD, OTHER_COMPANY, OTHER_GH, RESUME,
    admit_board, alias_pair, effective_actions, isolated_db, save_proven, seed_record,
    stored_actions,
)
from src.ui.jobs_snapshot import display_snapshot, jobs_snapshot, patch_status


def snapshot():
    return repo.load_all_jobs(RESUME, for_session_snapshot=True)


def by_status(jobs, status):
    return {row["record_key"] for row in jobs if row["application_status"] == status}


def seed_native_group(*keys):
    for key in keys:
        seed_record(key, source_id="same-posting")


def set_action_times(first, second):
    with database.get_connection() as connection:
        connection.executemany(
            "UPDATE application_status SET updated_at = ? WHERE record_key = ?",
            [(NOW, first), (NOW + timedelta(minutes=1), second)],
        )


@pytest.mark.grouping_off
def test_compatible_actions_retain_owners_and_keep_missing_rows_missing(alias_pair):
    save_proven("untouched", GH, alias_pair, source="lensa")
    repo.update_application_status("first", "applied")
    repo.update_application_status("alias", "applied")
    assert stored_actions() == {"first": "applied", "alias": "applied"}
    assert effective_actions() == dict.fromkeys(("first", "alias", "untouched"), "applied")
    rows = {job["record_key"]: job for job in snapshot()}
    for key in ("first", "alias"):
        assert rows[key]["application_status_record_key"] == key
        assert rows[key]["application_status_conflict"] is False
    assert rows["untouched"]["application_status_scope"] == "verified_posting"
    assert len(repo.prepare_job_display(list(rows.values()))) == 1


@pytest.mark.grouping_off
@pytest.mark.parametrize(("first_status", "second_status"), [
    ("applied", "removed"),
    ("removed", "applied"),
    ("new", "applied"),
    ("removed", "new"),
])
def test_same_source_conflict_keeps_actions_in_their_status_filters(
    isolated_db, first_status, second_status,
):
    seed_native_group("a", "b", "untouched", "untouched-duplicate")
    repo.update_application_status("a", first_status)
    repo.update_application_status("b", second_status)
    set_action_times("a", "b")
    assert stored_actions() == {"a": first_status, "b": second_status}
    assert effective_actions() == {
        "a": first_status, "b": second_status, "untouched": "new",
        "untouched-duplicate": "new",
    }
    shown = repo.load_all_jobs(RESUME)
    affected = {row["record_key"]:row for row in shown}
    assert len(shown) == 3
    for key, status in (("a", first_status), ("b", second_status)):
        assert key in by_status(shown, status)
        assert affected[key]["application_status_record_key"] == key
        assert affected[key]["application_status_conflict"] is True
    untouched = next(row for row in shown if row["record_key"].startswith("untouched"))
    assert untouched["application_status_scope"] == "default"
    assert untouched["application_status_conflict"] is True


def test_missing_status_row_is_not_a_reset(isolated_db):
    seed_native_group("a", "b", "untouched")
    repo.update_application_status("a", "removed")
    assert stored_actions() == {"a": "removed"}
    assert effective_actions() == dict.fromkeys(("a", "b", "untouched"), "removed")
    repo.update_application_status("b", "new")
    assert stored_actions() == {"a": "removed", "b": "new"}
    assert effective_actions() == {"a": "removed", "b": "new", "untouched": "new"}
    repo.update_application_status("a", "new")
    assert stored_actions() == {"a": "new", "b": "new"}
    with database.get_connection() as c:
        repo._register_posting_associations(c)
        repo._register_effective_application_status(c)
        row, = repo._effective_status_rows(c, ["untouched"])
    assert row["application_status_scope"] == "default"
    assert row["application_status_record_key"] is None


@pytest.mark.grouping_off
def test_unambiguous_bridge_includes_actions_from_source_siblings_without_proof(isolated_db):
    board = admit_board(GH.rsplit("/jobs/", 1)[0], COMPANY)
    save_proven("anchor", GH, board, source_id="bridge")
    seed_record("raw-sibling", source_id="bridge")
    seed_record("untouched", source_id="bridge")
    save_proven("scoped", GH_ALIAS, board, source="wellfound")
    other = admit_board(OTHER_BOARD, OTHER_COMPANY)
    save_proven("other-tenant", OTHER_GH, other, source="lensa")
    repo.update_application_status("raw-sibling", "removed")
    assert effective_actions() == {
        "anchor": "removed", "raw-sibling": "removed", "untouched": "removed",
        "scoped": "removed", "other-tenant": "new",
    }
    repo.update_application_status("scoped", "applied")
    assert stored_actions() == {"raw-sibling": "removed", "scoped": "applied"}
    assert effective_actions() == {
        "anchor": "new", "raw-sibling": "removed", "untouched": "new",
        "scoped": "applied", "other-tenant": "new",
    }
    shown = repo.load_all_jobs(RESUME)
    assert "scoped" in by_status(shown, "applied")
    raw = next(row for row in shown if row["record_key"] == "raw-sibling")
    assert raw["application_status_conflict"] is True
    with database.get_connection() as connection:
        assert connection.execute(
            "SELECT verified_posting_key FROM job_enrichment_attempts WHERE record_key = 'raw-sibling'"
        ).fetchone() is None


@pytest.mark.grouping_off
def test_snapshot_reveals_hidden_conflicting_actions_and_deliberate_updates(isolated_db):
    seed_native_group("a", "b", "untouched")
    state = {"jobs_snapshot": snapshot(), "jobs_snapshot_resume_hash": RESUME}
    # A normal action keeps the one-card snapshot. A conflict can expose rows
    # absent from that snapshot, which are loaded on the next ordinary render.
    assert len(display_snapshot(state)) == 1
    patch_status(state, "a", "applied", repo.update_application_status)
    assert not state.get("jobs_snapshot_dirty")
    patch_status(state, "b", "removed", repo.update_application_status)
    for row in state["jobs_snapshot"]:
        assert row["application_status"] == effective_actions()[row["record_key"]]
    jobs_snapshot(state, RESUME, lambda **_: snapshot())
    assert by_status(display_snapshot(state), "applied") == {"a"}
    assert by_status(display_snapshot(state), "removed") == {"b"}
    assert by_status(display_snapshot(state), "new") == {"untouched"}
    patch_status(state, "b", "applied", repo.update_application_status)
    jobs_snapshot(state, RESUME, lambda **_: snapshot())
    assert stored_actions() == {"a": "applied", "b": "applied"}
    assert len(display_snapshot(state)) == 1
    assert display_snapshot(state)[0]["application_status_conflict"] is False


@pytest.mark.grouping_off
def test_disputed_action_does_not_suppress_untouched_scoring_or_screening(isolated_db):
    seed_native_group("a", "b", "untouched")
    with database.get_connection() as c:
        c.execute("""
            INSERT INTO job_matches (record_key,search_id,search_title,match_score,title_score,
                location_score,keyword_score,freshness_score,matched_keywords,excluded_keywords,
                reasons,is_recommended,needs_review)
            VALUES ('untouched','search','Senior Data Engineer',90,90,100,90,80,'[]','[]','[]',true,false)
        """)
    repo.update_application_status("a", "applied")
    repo.update_application_status("b", "removed")
    eligible = repo.load_candidate_jobs(RESUME, None, 10, 0, reuse_any_model=True)
    screening = repo.load_unscreened_job_eligibility_candidates(RESUME, 10)
    assert {job["record_key"] for job in eligible} == {"untouched"}
    assert {job["record_key"] for job in screening} == {"untouched"}


@pytest.mark.grouping_off
def test_disputed_action_does_not_exclude_untouched_from_daily_enrichment(isolated_db):
    for key in ("a", "b", "untouched"):
        seed_record(key, source_id="same-posting", description="")
    with database.get_connection() as c:
        c.execute("UPDATE raw_jobs SET discovered_at = ?", [NOW - timedelta(hours=1)])
    repo.update_application_status("a", "applied")
    repo.update_application_status("b", "removed")
    rows = enrich_jobs.load_jobs_to_enrich(25, 80, None, True, False, RESUME,
                                          inventory_only=True, deduplicate=False)
    selected, stats = targeted_enrichment.plan_daily_enrichment(rows, 25, now=NOW)
    assert [job["record_key"] for job in selected] == ["untouched"]
    assert stats["runnable"] == 1
    visible = [row for row in rows if row["record_key"] in {"a", "b"}]
    recovered, summary = targeted_enrichment.plan_recent_hidden_recovery(rows, visible, 25, now=NOW)
    assert [job["record_key"] for job in recovered] == ["untouched"]
    assert summary["recovery_record_keys"] == ("untouched",)


@pytest.mark.grouping_off
def test_jobs_status_filters_show_each_disputed_action_and_warning(isolated_db):
    from datetime import datetime, timezone
    from streamlit.testing.v1 import AppTest
    from src.ui.daily_workflow_service import ScoringBacklogStatus

    seed_native_group("applied", "removed", "untouched")
    with database.get_connection() as c:
        c.execute("UPDATE raw_jobs SET discovered_at = ?", [datetime.now(timezone.utc)])
        c.execute("UPDATE raw_jobs SET title = 'Data Engineer II' WHERE record_key = 'removed'")
    repo.update_application_status("applied", "applied")
    repo.update_application_status("removed", "removed")
    metrics = repo.reviewable_job_metrics([])
    metrics.update(raw_jobs=3, exact_postings=1, enrichment_attempts={})
    queue = dict.fromkeys(("fresh_description", "eligible_deferred_retries", "employer_verification_pending",
                           "full_jd_employer_pending", "fit_recommended_employer_pending", "cooldown",
                           "excluded", "retry_disabled", "runnable", "selected"), 0)
    queue.update(pending_employer_by_source={}, pending_employer_all_new_by_source={})
    with patch.object(repo, "load_pipeline_operation_metrics", return_value=metrics), \
            patch("src.ui.daily_workflow_service.load_scoring_backlog_status",
                  return_value=ScoringBacklogStatus(RESUME, 0, 0, ())), \
            patch("src.ui.daily_workflow_service.load_daily_enrichment_plan", return_value=([], queue)), \
            patch("src.actionability.refresh_daily", side_effect=AssertionError("no network")), \
            patch("src.ui.candidate_identity.candidates", return_value=[]), \
            patch("src.ui.candidate_identity.cache_token", return_value=None):
        app = AppTest.from_string(Path("streamlit_app.py").read_text(), default_timeout=60)
        app.session_state["show_saved_jobs"] = True
        app.run()
        for status, title in (("Applied", "Senior Data Engineer"), ("Removed", "Data Engineer II")):
            next(item for item in app.selectbox if item.label == "Status").set_value(status).run()
            assert not app.exception
            assert {header.value for header in app.tabs[0].subheader} - {"Jobs"} == {title}
            assert any("Conflicting application statuses" in warning.value for warning in app.tabs[0].warning)


def _seed_status_actions(*actions):
    with database.get_connection() as connection:
        connection.executemany(
            "INSERT INTO application_status (record_key, status, updated_at) VALUES (?, ?, ?)",
            actions,
        )


def _status_provenance(job):
    return tuple(job[field] for field in (
        "application_status",
        "application_status_scope",
        "application_status_source",
        "application_status_record_key",
        "application_status_updated_at",
    ))


@pytest.mark.grouping_off
def test_own_action_keeps_null_time_despite_dated_agreeing_action(alias_pair):
    _seed_status_actions(("first", "applied", None), ("alias", "applied", NOW))
    rows = {row["record_key"]: row for row in snapshot()}
    assert _status_provenance(rows["first"]) == ("applied", "exact", "linkedin", "first", None)
    assert _status_provenance(rows["alias"]) == ("applied", "exact", "wellfound", "alias", NOW)


def test_untouched_alias_inherits_selected_actions_null_time(alias_pair):
    seed_record("untouched", source_id="first")
    _seed_status_actions(("first", "removed", None), ("alias", "removed", NOW))
    with database.get_connection() as connection:
        repo._register_posting_associations(connection)
        repo._register_effective_application_status(connection)
        inherited, = repo._effective_status_rows(connection, ["untouched"])
    assert _status_provenance(inherited) == ("removed", "exact", "linkedin", "first", None)
    assert stored_actions() == {"first": "removed", "alias": "removed"}


@pytest.mark.grouping_off
def test_conflict_preserves_missing_times_and_no_untouched_provenance(alias_pair):
    save_proven("untouched", GH, alias_pair, source="lensa")
    _seed_status_actions(("first", "applied", None), ("alias", "removed", None))
    rows = {row["record_key"]: row for row in snapshot()}
    assert all(row["application_status_conflict"] for row in rows.values())
    assert {key: _status_provenance(row) for key, row in rows.items()} == {
        "first": ("applied", "exact", "linkedin", "first", None),
        "alias": ("removed", "exact", "wellfound", "alias", None),
        "untouched": ("new", "default", None, None, None),
    }


@pytest.mark.grouping_off
def test_session_overlay_and_fresh_read_keep_the_same_null_provenance(alias_pair):
    _seed_status_actions(("first", "applied", None))
    state = {"jobs_snapshot": snapshot(), "jobs_snapshot_resume_hash": RESUME}
    change = patch_status(state, "alias", "applied", repo.update_application_status)
    expected = ("applied", "exact", "linkedin", "first", None)
    overlay = {row["record_key"]: row for row in change.overlays}
    cached = {row["record_key"]: row for row in state["jobs_snapshot"]}
    fresh = {row["record_key"]: row for row in snapshot()}
    assert _status_provenance(overlay["first"]) == expected
    assert _status_provenance(cached["first"]) == expected
    assert _status_provenance(fresh["first"]) == expected
    assert _status_provenance(cached["alias"]) == _status_provenance(fresh["alias"])
    assert fresh["alias"]["application_status_updated_at"] is not None
