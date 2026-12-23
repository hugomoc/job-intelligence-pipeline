"""P6 reads physical evidence and stays inside the existing Jobs snapshot boundaries."""

from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import duckdb
import pytest

from src import database
from src.repositories import recommendation_repository as repo
from src.similar_role_history import HistoryIndex, LookupStats, read_history_records
from src.test_p5b_duplicate_identity import isolated_db
from src.test_p6b_similar_role_history import (
    COMPANY, GH, JD, LOCATION, OLDER, OTHER_JD, RESUME,
    assert_history, assert_no_history, card_for, jobs_app, prior, record, select,
)
from src.test_recommendation_repository import seed_verified_attempt
from src.ui import jobs_snapshot as session
from src.ui.pagination import PAGE_SIZE_OPTIONS


@pytest.mark.grouping_off
def test_read_physical_action_and_immutable_evidence_from_collapsed_alias(isolated_db, jobs_app):
    prior("action-row", source_id="same", description=None)
    prior("best-card", source_id="same", status=None, discovered=OLDER + timedelta(days=1))
    record("current")
    snapshot = repo.load_all_jobs(RESUME, for_session_snapshot=True)
    assert "best-card" in {row["record_key"] for row in snapshot}
    assert "action-row" not in {row["record_key"] for row in snapshot}
    assert_history(card_for(jobs_app(), "current"), 1, applied=1, unavailable=1)


@pytest.mark.grouping_off
def test_same_native_id_string_across_actual_source_namespaces(isolated_db, jobs_app):
    prior(source="lensa", source_id="123")
    record("current", source="linkedin", source_id="123")
    rows = {row["record_key"]: row for row in repo.load_all_jobs(RESUME, for_session_snapshot=True)}
    assert rows["prior"]["application_status_group"] != rows["current"]["application_status_group"]
    assert_history(card_for(jobs_app(), "current"), 1, applied=1, matching=1)


@pytest.mark.grouping_off
@pytest.mark.parametrize(("official_company", "official_location", "reason"), [
    ("Fictional Rival Analytics", LOCATION, "contradictory authoritative employer"),
    (COMPANY, "Candidates must live in North Carolina.", "residency"),
])
def test_retained_verified_conflict_vetoes_matching_display_labels(
    isolated_db, jobs_app, official_company, official_location, reason,
):
    prior()
    record("current")
    seed_verified_attempt("prior", "greenhouse:101", official_job_url=GH, description=JD)
    with database.get_connection() as connection:
        connection.execute(
            "UPDATE job_enrichment_attempts SET official_resolved_company = ?, "
            "official_resolved_location = ? WHERE record_key = 'prior'",
            [official_company, official_location],
        )
        index = HistoryIndex(read_history_records(connection))
    stats = LookupStats()
    assert not index.find("current", stats)
    assert stats.rejections == {reason: 1}
    assert_no_history(card_for(jobs_app(), "current"))


@pytest.mark.grouping_off
def test_actual_read_and_index_construction_allow_read_only_connection(isolated_db, monkeypatch):
    prior()
    record("current")
    current, = [row for row in repo.load_all_jobs(RESUME) if row["record_key"] == "current"]
    db_file = Path(database.DATABASE_PATH)
    original = db_file.read_bytes()
    statements = []

    class TraceReadOnly:
        def __enter__(self):
            self.connection = duckdb.connect(str(db_file), read_only=True)
            return self

        def __exit__(self, *exception):
            self.connection.close()

        def execute(self, sql, *args):
            statements.append(" ".join(sql.upper().split()))
            return self.connection.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.connection, name)

    monkeypatch.setattr(database, "get_connection", TraceReadOnly)
    state = {}
    assert session.similar_role_summaries(state, [current])["current"].matching == 1
    assert session.similar_role_summaries(state, [current])["current"].applied == 1
    assert sum("FROM RAW_JOBS R JOIN POSTING_ASSOCIATIONS P" in statement
               for statement in statements) == 1
    assert all(statement.startswith(("SELECT ", "CREATE OR REPLACE TEMP VIEW ")) for statement in statements)
    assert db_file.read_bytes() == original
    assert not db_file.with_suffix(".duckdb.wal").exists()


@pytest.mark.grouping_off
def test_status_overlay_adds_and_removes_history_without_reloading(isolated_db, monkeypatch):
    now = datetime.now(timezone.utc)
    prior("older", status=None, discovered=now - timedelta(days=2))
    record("current", discovered=now + timedelta(days=2))
    loader = Mock(side_effect=lambda **kwargs: repo.load_all_jobs(**kwargs, for_session_snapshot=True))
    read_index = Mock(wraps=session._load_history_index)
    writer = Mock(wraps=repo.update_application_status)
    monkeypatch.setattr(session, "_load_history_index", read_index)
    state = {}

    def result():
        session.jobs_snapshot(state, RESUME, loader)
        return session.similar_role_summaries(state, session.display_snapshot(state))

    assert not result()
    session.patch_status(state, "older", "removed", writer)
    assert result()["current"].removed == 1
    session.patch_status(state, "older", "new", writer)
    assert not result()
    session.patch_status(state, "older", "applied", writer)
    assert result()["current"].applied == 1
    assert (loader.call_count, read_index.call_count, writer.call_count) == (1, 1, 3)


@pytest.mark.grouping_off
def test_pagination_and_refresh_bound_index_reads_and_description_comparisons(
    isolated_db, jobs_app, monkeypatch,
):
    prior()
    total = PAGE_SIZE_OPTIONS[0] + 3
    for i in range(total):
        record(f"current-{i:02}")
    read_index = Mock(wraps=session._load_history_index)
    monkeypatch.setattr(session, "_load_history_index", read_index)
    stats = LookupStats()
    original_find = HistoryIndex.find

    def recorded_find(self, key):
        return original_find(self, key, stats)

    monkeypatch.setattr(HistoryIndex, "find", recorded_find)
    app = jobs_app()
    numbered = next(widget for widget in app.tabs[0].selectbox if widget.label == "Jobs per page")
    size = int(numbered.value)
    assert size < total
    visible = next(button.key.removeprefix("apply-") for button in app.tabs[0].button
                   if button.key and button.key.startswith("apply-"))
    assert (read_index.call_count, stats.lookups, stats.description_comparisons) == (1, size, size)

    select(app, "AI score", "Not scored")
    assert (read_index.call_count, stats.lookups) == (1, size)
    app.button(key="jobs-page-next").click().run()
    assert not app.exception
    assert (read_index.call_count, stats.lookups, stats.description_comparisons) == (1, total, total)
    app.button(key="jobs-page-previous").click().run()
    assert not app.exception
    assert (read_index.call_count, stats.lookups) == (1, total)

    def refresh():
        next(button for button in app.sidebar.button if button.label == "Refresh saved jobs").click().run()

    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = 'prior'", [OTHER_JD])
    refresh()
    assert not app.exception
    assert read_index.call_count == 2
    assert_no_history(card_for(app, visible))
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = NULL WHERE record_key = 'prior'")
    refresh()
    assert not app.exception
    assert read_index.call_count == 3
    assert_history(card_for(app, visible), 1, applied=1, unavailable=1)


def independent_new_card(app):
    """Ensure a withheld annotation leaves the current card actionable."""
    card = card_for(app, "current")
    assert {button.key for button in card.button} >= {"apply-current", "remove-current"}
    snapshot = app.session_state["jobs_display_snapshot"]
    job = next(job for job in snapshot if job["record_key"] == "current")
    assert job["application_status"] == "new"
    return card


@pytest.mark.grouping_off
@pytest.mark.parametrize("evidence", ["different-requisition", "conflicting-alias", "different-numeric-requirements"])
def test_retained_description_requisitions_guard_rendered_history(isolated_db, jobs_app, evidence):
    earlier = "Requisition ID: JD-55219\nMaintain data pipelines."
    later = "Requisition ID: JD-55220\nMaintain data pipelines."
    if evidence == "conflicting-alias":
        # Both the chosen action row and the other group agree. An untouched
        # physical alias retains the contrary clue and must still veto.
        prior("alias", source_id="earlier", status=None, description=later)
        later = earlier
    elif evidence == "different-numeric-requirements":
        earlier = "Requirements: 5 years of SQL experience. Pay: $120000. Process purchase requisition ID: 8812."
        later = "Requirements: 7 years of SQL experience. Pay: $140000. Process purchase requisition ID: 8813."
    prior(source_id="earlier", description=earlier)
    record("current", description=later)
    card = independent_new_card(jobs_app())
    if evidence == "different-numeric-requirements":
        assert_history(card, 1, applied=1, unavailable=1)
    else:
        assert_no_history(card)


@pytest.mark.grouping_off
@pytest.mark.parametrize(("prior_location", "qualifies"), [
    ("Denver, Colorado (Hybrid)", False),
    ("San Diego, CA (Hybrid)", True),
], ids=["different-full-state", "full-name-and-abbreviation-agree"])
def test_authoritative_state_names_guard_rendered_history(isolated_db, jobs_app, prior_location, qualifies):
    from src.verified_posting_identity import verified_posting_key_from_url

    displayed_location = "United States (Hybrid)"
    prior(location=displayed_location)
    record("current", location=displayed_location)
    for key, url, official_location in (
        ("current", GH, "San Diego, California (Hybrid)"),
        ("prior", "https://jobs.lever.co/junipervale/123e4567-e89b-12d3-a456-426614174000", prior_location),
    ):
        seed_verified_attempt(key, verified_posting_key_from_url(url), official_job_url=url, description=JD)
        with database.get_connection() as connection:
            connection.execute(
                "UPDATE job_enrichment_attempts SET official_resolved_company = ?, "
                "official_resolved_location = ? WHERE record_key = ?",
                [COMPANY, official_location, key],
            )
    with database.get_connection() as connection:
        scopes = {row.scope.split(":", 1)[0] for row in read_history_records(connection) if row.scope}
        assert scopes == {"greenhouse", "lever"}
    card = independent_new_card(jobs_app())
    if qualifies:
        assert_history(card, 1, applied=1, matching=1)
    else:
        assert_no_history(card)


@pytest.mark.grouping_off
@pytest.mark.parametrize(("earlier", "qualifies"), [
    ("Work arrangement: Fully on-site\r\nMaintain production systems.", False),
    ("This is a fully remote role.", True),
    ("Work arrangement: 100% remote", True),
    ("This is a remote sensing role.", True),
    ("This position is hybrid infrastructure engineering.", True),
    ("Requirements: Experience collaborating with remote teams.", True),
], ids=["fully-onsite", "fully-remote", "100-percent-remote", "remote-sensing", "hybrid-infrastructure", "remote-teams"])
def test_only_explicit_arrangement_changes_rendered_history(isolated_db, jobs_app, earlier, qualifies):
    # No explicit mode in the alert. The evidence must come from the descriptions.
    prior(description=earlier, location="San Diego, CA")
    record("current", description="Work arrangement: 100% remote", location="San Diego, CA")
    card = independent_new_card(jobs_app())
    if qualifies:
        assert_history(card, 1, applied=1, unavailable=1)
    else:
        assert_no_history(card)
