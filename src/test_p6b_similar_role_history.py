"""Fail-first card regressions for the approved P6 version 1 history contract."""

import re
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from src import database
from src.description_quality import assess_description_quality
from src.repositories import recommendation_repository as repo
from src.test_p5b_duplicate_identity import (
    BOARD, COMPANY, GH, GH_ALIAS, OTHER_BOARD, OTHER_COMPANY, OTHER_GH, OTHER_REQ,
    RESUME, TITLE, admit_board, isolated_db, save_proven, stored_actions,
)
from src.test_recommendation_repository import (
    create_review_supporting_tables, seed_job, seed_resume_profile, seed_verified_attempt,
)
from src.ui.daily_workflow_service import ScoringBacklogStatus

UTC = timezone.utc
CURRENT = datetime(2026, 12, 2, 12, tzinfo=UTC)
OLDER = CURRENT - timedelta(days=26)
ACTION = datetime(2026, 12, 1, 4, 5, tzinfo=UTC)  # November 30 on the Pacific calendar.
LOCATION = "United States (Remote)"
JD = """Responsibilities:
Design and maintain data pipelines used by our operations and reporting teams.
Build validation tools that detect schema changes and explain data quality failures.
Keep warehouse models documented and monitor service availability across refreshes.
Review pull requests and lead incident follow-ups with partner engineering teams.
Maintain alerting and write practical runbooks for shifts in load and upstream data.

Requirements:
Candidates must have 5 years of experience maintaining production data systems.
Experience with C++ and SQL is required for the ingestion and warehouse tools.
Experience supporting delivery updates is required; travel is not required.
Explain schema and reliability trade-offs to teams that publish operational reports.
Demonstrate experience writing integration tests for dependency and data type changes.
"""
OTHER_JD = JD.replace(
    "Design and maintain data pipelines used by our operations and reporting teams.",
    "Design and administer pharmacy inventory workflows and dispense prescriptions across regional facilities.",
).replace(
    "Experience with C++ and SQL is required for the ingestion and warehouse tools.",
    "An active state pharmacist license and clinical inventory credentials are required for all facilities.",
)
PARTIAL = "Responsibilities: Maintain our batch processing infrastructure."
# Passes the application's quality test, but is deliberately below P6's 100-word floor.
SHORT_JD = "\n".join(JD.splitlines()[:10])
HISTORY = "Previously seen similar role"
LEGACY = "Similar job previously removed"


def record(
    key, *, discovered=CURRENT, status=None, action=ACTION, source="linkedin",
    source_id=None, company=COMPANY, title=TITLE, location=LOCATION, description=JD,
    alert=None, fingerprint=None, already_seeded=False,
):
    if not already_seeded:
        seed_job(key, description, title=title, source=source)
    url = f"https://{source}.example/jobs/{key}"
    with database.get_connection() as conn:
        conn.execute(
            """
            UPDATE raw_jobs SET title = ?, company_name = ?, location = ?,
                   description = ?, source_job_id = ?, job_fingerprint = ?,
                   discovered_at = ?, email_date = ?, apply_url = ?
            WHERE record_key = ?
            """,
            [title, company, location, description, source_id or key, fingerprint or key,
             discovered, format_datetime(alert) if alert else None, url, key],
        )
        if status is not None:
            conn.execute("INSERT INTO application_status (record_key, status, updated_at) VALUES (?, ?, ?)",
                         [key, status, action])


def prior(key="prior", **values):
    record(key, **(dict(discovered=OLDER, status="applied") | values))


def posting_evidence():
    """Check fixture facts using the P5 projections, before card representatives are selected."""
    with database.get_connection() as conn:
        repo._register_posting_associations(conn)
        repo._register_effective_application_status(conn)
        cursor = conn.execute("""
            SELECT e.*, p.sharing_scope, p.conflicting_posting_identity
            FROM effective_application_status e JOIN posting_associations p USING (record_key)
        """)
        fields = [column[0] for column in cursor.description]
        return {row[0]: dict(zip(fields, row)) for row in cursor.fetchall()}


def select(app, label, value):
    next(widget for widget in app.tabs[0].selectbox if widget.label == label).set_value(value).run()
    assert not app.exception


@pytest.fixture
def jobs_app(monkeypatch):
    metrics = repo.reviewable_job_metrics([])
    metrics.update(raw_jobs=0, exact_postings=0, enrichment_attempts={})
    queue = dict.fromkeys((
        "fresh_description", "eligible_deferred_retries", "employer_verification_pending",
        "full_jd_employer_pending", "fit_recommended_employer_pending", "cooldown",
        "excluded", "retry_disabled", "runnable", "selected",
    ), 0)
    queue.update(pending_employer_by_source={}, pending_employer_all_new_by_source={})

    def no_external_effects(*args, **kwargs):
        pytest.fail("Rendering saved jobs must not launch live or background workflows")

    monkeypatch.setattr(repo, "load_pipeline_operation_metrics", lambda **kwargs: metrics.copy())
    monkeypatch.setattr("src.ui.daily_workflow_service.load_scoring_backlog_status",
                        lambda **kwargs: ScoringBacklogStatus(RESUME, 0, 0, ()))
    monkeypatch.setattr("src.ui.daily_workflow_service.load_daily_enrichment_plan",
                        lambda **kwargs: ([], queue))
    monkeypatch.setattr("src.actionability.refresh_daily", no_external_effects)
    monkeypatch.setattr("src.ui.candidate_identity.candidates", lambda: [])
    monkeypatch.setattr("src.ui.candidate_identity.cache_token", lambda *args: None)

    def run_app():
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "streamlit_app.py"),
                                default_timeout=60)
        app.session_state["show_saved_jobs"] = True
        app.session_state["resume_hash"] = RESUME
        app.run()
        assert not app.exception
        return app

    return run_app


def cards(app, tab=0):
    nodes = list(app.tabs[tab].children.values())
    # The Jobs tab's cards are drawn inside the bulk Remove list (one fragment container).
    job_list = [node for node in nodes if any(button.key == "bulk-remove-button" for button in getattr(node, "button", ()))]
    if job_list:
        nodes = list(job_list[0].children.values())
    return [node for node in nodes
            if hasattr(node, "subheader") and node.subheader and node.get("html")]


def card_for(app, key=None):
    def matching(shown):
        return [
            card for card in shown if any(button.key == f"apply-{key}" for button in card.button)
            or any(link.proto.url.endswith(f"/jobs/{key}") for link in card.get("link_button"))
        ]
    shown = cards(app)
    if key is not None:
        shown = matching(shown)
        # A job without a full description is listed under "Waiting for description".
        for view in () if shown else ("Waiting", "Archived"):
            next(box for box in app.tabs[1].selectbox if box.key == "waiting-view").set_value(view).run()
            shown = matching(cards(app, 1))
            if shown:
                break
    assert len(shown) == 1, "The intended card must be rendered before checking its notes"
    return shown[0]


def notes(card):
    return "\n".join([caption.value for caption in card.caption] + [item.value for item in card.markdown])


def assert_history(card, count, *, applied=0, removed=0, matching=0, unavailable=0, recent=None):
    text = notes(card)
    assert HISTORY in text, "The rendered qualifying New card lacks the approved role history annotation"
    assert f"{count} earlier {'posting' if count == 1 else 'postings'}" in text
    if count == 1:
        assert "1 earlier postings" not in text
    for number, label in ((applied, "Applied"), (removed, "Removed")):
        counts = re.findall(rf"\b(\d+) {label}\b", text)
        assert counts == [str(number)] if number else counts in ([], ["0"])
    for number, label in ((matching, "Matching stored descriptions"),
                          (unavailable, "Description comparison unavailable")):
        counts = re.findall(rf"{label}: (\d+)\b", text)
        assert counts == [str(number)] if number else counts in ([], ["0"])
    if recent:
        assert "Most recent recorded prior action" in text
        assert recent in text
    assert_no_repost_claim(card)


def assert_no_repost_claim(card):
    text = notes(card).casefold()
    assert "likely repost" not in text and "confirmed repost" not in text


def assert_no_history(card):
    assert HISTORY not in notes(card)
    assert_no_repost_claim(card)


@pytest.mark.grouping_off
@pytest.mark.parametrize("explicit_new", [False, True], ids=["missing-current-row", "explicit-current-reset"])
def test_same_role_with_byte_identical_complete_text_is_context_only(isolated_db, jobs_app, explicit_new):
    prior()
    record("current", status="new" if explicit_new else None, action=CURRENT)
    app = jobs_app()
    card = card_for(app, "current")
    assert set(b.key for b in card.button) >= {"apply-current", "remove-current"}
    assert [link.proto.url for link in card.get("link_button")] == ["https://linkedin.example/jobs/current"]
    assert set(stored_actions().items()) == ({("prior", "applied"), ("current", "new")}
                                             if explicit_new else {("prior", "applied")})
    jobs = posting_evidence()
    assert jobs["prior"]["application_status_group"] != jobs["current"]["application_status_group"]
    assert jobs["current"]["application_status"] == "new"
    assert_history(card, 1, applied=1, matching=1, recent="2026-11-30")


@pytest.mark.grouping_off
def test_only_harmless_description_and_display_formatting_may_match(isolated_db, jobs_app):
    prior(description=JD.replace("\n", "\r\n\r\n").replace("C++ and SQL", "C++  and SQL"),
          title="  senior  DATA engineer ", company=f"  {COMPANY.upper()}  ",
          location="united states  (REMOTE)")
    record("current")
    assert_history(card_for(jobs_app(), "current"), 1, applied=1, matching=1)


@pytest.mark.grouping_off
@pytest.mark.parametrize("missing,available", [(None, JD), (PARTIAL, PARTIAL), (SHORT_JD, SHORT_JD)],
                         ids=["missing-text", "identical-partial", "identical-below-100-words"])
def test_incomplete_evidence_can_only_support_weaker_history(isolated_db, jobs_app, missing, available):
    if missing == SHORT_JD:
        assert assess_description_quality(missing).full_jd and len(missing.split()) < 100
    prior(description=missing)
    record("current", description=available)
    card = card_for(jobs_app(), "current")
    assert_history(card, 1, applied=1, unavailable=1)
    assert "Matching stored descriptions: 1" not in notes(card)


@pytest.mark.grouping_off
def test_full_jd_at_the_100_word_floor_can_match(isolated_db, jobs_app):
    full_at_floor = " ".join(JD.split()[:100])
    assert len(full_at_floor.split()) == 100
    assert assess_description_quality(full_at_floor).full_jd
    prior(description=full_at_floor)
    record("current", description=full_at_floor)
    assert_history(card_for(jobs_app(), "current"), 1, applied=1, matching=1)


@pytest.mark.grouping_off
@pytest.mark.parametrize("earlier_text", [
    OTHER_JD,
    JD.replace("upstream data.", "upstream customer data."),
    JD.replace("schema changes", "inventory levels") + "\nEqual opportunity employer. " * 20,
    JD.replace("C++", "C#"),
    JD.replace("C++", "C"),
    JD.replace("5 years", "8 years"),
    JD.replace("travel is not required", "travel is required"),
], ids=["different-duties", "high-similarity", "repeated-boilerplate", "cpp-versus-csharp",
        "cpp-versus-c", "experience-numeral", "negated-restriction"])
def test_complete_nonidentical_text_does_not_qualify(isolated_db, jobs_app, earlier_text):
    current_text = JD
    if "Equal opportunity employer." in earlier_text:
        current_text += "\nEqual opportunity employer. " * 20
    assert all(assess_description_quality(text).full_jd and len(text.split()) >= 100
               for text in (earlier_text, current_text))
    prior(description=earlier_text)
    record("current", description=current_text)
    assert_no_history(card_for(jobs_app(), "current"))


@pytest.mark.grouping_off
def test_count_distinct_native_and_cross_source_p5_groups_and_their_own_evidence(isolated_db, jobs_app):
    prior("applied", source_id="older-native", action=ACTION - timedelta(days=4))
    prior("repeat", source_id="older-native", action=ACTION - timedelta(days=3))
    board = admit_board(BOARD, COMPANY)
    for key, url, source in (("removed", GH, "linkedin"), ("alias", GH_ALIAS, "wellfound")):
        save_proven(key, url, board, source=source)
        prior(key, already_seeded=True, source=source, status="removed", description=None)
    prior("unresolved", action=ACTION + timedelta(hours=3), description=OTHER_JD)
    record("current")
    rows = posting_evidence()
    assert rows["removed"]["application_status_group"] == rows["alias"]["application_status_group"]
    assert rows["applied"]["application_status_group"] == rows["repeat"]["application_status_group"]
    assert rows["applied"]["application_status_group"] != rows["removed"]["application_status_group"]
    assert_history(card_for(jobs_app(), "current"), 2, applied=1, removed=1,
                   matching=1, unavailable=1, recent="2026-11-30")


@pytest.mark.grouping_off
@pytest.mark.parametrize("tie", [False, True], ids=["latest-action", "equal-timestamp-tie"])
def test_text_and_date_come_from_selected_historical_action(isolated_db, jobs_app, tie):
    prior("a-action", source_id="older", description=None)
    prior("z-action", source_id="older", action=ACTION if tie else ACTION - timedelta(days=5))
    prior("after-current", source_id="older", action=CURRENT + timedelta(hours=1))
    record("current")
    card = card_for(jobs_app(), "current")
    assert_history(card, 1, applied=1, unavailable=1, recent="2026-11-30")
    assert "Matching stored descriptions: 1" not in notes(card)


@pytest.mark.grouping_off
@pytest.mark.parametrize(("historical", "current"), [
    ({"company": "Alder Ridge Data"}, {}),
    ({"company": "Juniper Vale Analytics, LLC"}, {}),
    ({"title": "Staff Data Engineer"}, {}),
    ({"title": "Senior Data Engineer III"}, {"title": "Senior Data Engineer II"}),
    ({"title": "Senior Data Engineer, Security"}, {"title": "Senior Data Engineer, Analytics"}),
    ({"location": "Denver, CO (Remote)"}, {"location": "San Diego, CA (Remote)"}),
    ({"location": "San Diego, CA (Hybrid)"}, {"location": "San Diego, CA (Remote)"}),
    ({"location": "Remote"}, {"location": "Remote"}),
    ({"location": "Remote (United States)"}, {}),
    ({"company": "Undisclosed"}, {"company": "Undisclosed"}),
    ({"title": ""}, {}),
    ({"location": None}, {"location": None}),
    ({"description": "Candidates must live in North Carolina."},
     {"description": "Candidates must live in California."}),
    ({"title": f"{TITLE} — Requisition: FICT-441"},
     {"title": f"{TITLE} — Requisition: FICT-442"}),
], ids=["other-employer", "no-inferred-employer-alias", "seniority", "level", "specialty",
        "geography", "work-mode", "bare-remote", "no-remote-rewording", "employer-unknown",
        "historical-title-missing", "location-unknown", "residency", "explicit-requisitions"])
def test_independent_labels_and_retained_contradictions_gate_history(
    isolated_db, jobs_app, historical, current,
):
    prior(**historical)
    record("current", **current)
    assert_no_history(card_for(jobs_app(), "current"))


@pytest.mark.parametrize("other_url", [OTHER_GH, OTHER_REQ], ids=["other-tenant", "other-authoritative-id"])
def test_distinct_scope_with_identical_display_labels_is_a_contradiction(isolated_db, jobs_app, other_url):
    prior()
    record("current")
    for key, url in (("prior", other_url), ("current", GH)):
        seed_verified_attempt(key, f"greenhouse:{url.rsplit('/', 1)[-1]}", official_job_url=url,
                              description=JD)
        with database.get_connection() as conn:
            conn.execute(
                "UPDATE job_enrichment_attempts SET official_resolved_company = ?, "
                "official_resolved_location = ? WHERE record_key = ?", [COMPANY, LOCATION, key],
            )
    rows = posting_evidence()
    assert rows["prior"]["sharing_scope"] and rows["current"]["sharing_scope"]
    assert rows["prior"]["sharing_scope"] != rows["current"]["sharing_scope"]
    assert_no_history(card_for(jobs_app(), "current"))


def test_contested_native_identity_withholds_history_without_collapsing_groups(isolated_db, jobs_app):
    prior()
    for key, url, entry, company in (
        ("current", GH, admit_board(BOARD, COMPANY), COMPANY),
        ("contested", OTHER_GH, admit_board(OTHER_BOARD, OTHER_COMPANY), OTHER_COMPANY),
    ):
        save_proven(key, url, entry, source_id="contested-id")
        record(key, already_seeded=True, source_id="contested-id", company=company)
    rows = posting_evidence()
    assert rows["current"]["conflicting_posting_identity"] and rows["contested"]["conflicting_posting_identity"]
    assert rows["current"]["application_status_group"] != rows["contested"]["application_status_group"]
    assert_no_history(card_for(jobs_app(), "current"))


@pytest.mark.grouping_off
@pytest.mark.parametrize("action", [None, CURRENT, CURRENT + timedelta(microseconds=1)],
                         ids=["null", "equal-to-discovery", "after-discovery"])
def test_unreliable_or_nonprior_action_withholds_history(isolated_db, jobs_app, action):
    prior(action=action)
    record("current")
    assert_no_history(card_for(jobs_app(), "current"))


@pytest.mark.grouping_off
def test_earlier_reliable_alert_blocks_an_action_between_alert_and_discovery(isolated_db, jobs_app):
    prior()
    record("current", alert=ACTION - timedelta(hours=1))
    assert_no_history(card_for(jobs_app(), "current"))


@pytest.mark.grouping_off
def test_later_alias_cannot_restart_current_discovery_clock(isolated_db, jobs_app):
    prior()
    record("first-alert", source_id="current-group", discovered=ACTION - timedelta(hours=1))
    record("later-alert", source_id="current-group")
    rows = posting_evidence()
    assert rows["first-alert"]["application_status_group"] == rows["later-alert"]["application_status_group"]
    assert_no_history(card_for(jobs_app()))


@pytest.mark.grouping_off
def test_later_historical_alias_cannot_bring_an_old_posting_inside_window(isolated_db, jobs_app):
    prior("first-history", source_id="older", discovered=CURRENT - timedelta(days=181))
    prior("recent-history-alert", source_id="older", action=ACTION - timedelta(days=1))
    record("current")
    rows = posting_evidence()
    assert rows["first-history"]["application_status_group"] == rows["recent-history-alert"]["application_status_group"]
    assert_no_history(card_for(jobs_app(), "current"))


@pytest.mark.grouping_off
@pytest.mark.parametrize("overage", [timedelta(0), timedelta(microseconds=1)],
                         ids=["inclusive-180-days", "one-microsecond-outside"])
def test_history_window_uses_elapsed_utc_even_with_different_offsets(isolated_db, jobs_app, overage):
    same_instant = CURRENT.astimezone(timezone(timedelta(hours=5, minutes=30)))
    older = (CURRENT - timedelta(days=180) - overage).astimezone(timezone(timedelta(hours=-7)))
    prior(discovered=older)
    record("current", discovered=same_instant)
    card = card_for(jobs_app(), "current")
    if overage:
        assert_no_history(card)
    else:
        assert_history(card, 1, applied=1, matching=1, recent="2026-11-30")


@pytest.mark.parametrize("previous_status", [None, "new"], ids=["no-status-row", "explicit-new-reset"])
def test_no_historical_action_to_count(isolated_db, jobs_app, previous_status):
    prior(status=previous_status)
    record("current")
    assert_no_history(card_for(jobs_app(), "current"))


@pytest.mark.grouping_off
def test_historical_p5_conflict_contributes_no_agreed_action(isolated_db, jobs_app):
    prior("old-applied", source_id="old-disputed")
    prior("old-removed", source_id="old-disputed", status="removed")
    record("current")
    rows = posting_evidence()
    assert rows["old-applied"]["application_status_conflict"]
    app = jobs_app()
    assert_no_history(card_for(app, "current"))
    select(app, "Status", "Removed")
    card = card_for(app, "old-removed")
    assert [warning.value for warning in card.warning] == ["Conflicting application statuses for this posting."]
    assert_no_history(card)


@pytest.mark.grouping_off
def test_current_disputed_new_card_receives_no_history(isolated_db, jobs_app):
    prior()
    record("current", source_id="new-disputed", status="new", action=CURRENT)
    record("current-conflict", source_id="new-disputed", status="removed", action=CURRENT)
    rows = posting_evidence()
    assert rows["current"]["application_status"] == "new" and rows["current"]["application_status_conflict"]
    card = card_for(jobs_app(), "current")
    assert any("Conflicting application statuses" in warning.value for warning in card.warning)
    assert_no_history(card)


@pytest.mark.grouping_off
@pytest.mark.parametrize("status", ["applied", "removed"])
def test_handled_current_card_has_no_history(isolated_db, jobs_app, status):
    prior()
    record("current", status=status, action=CURRENT)
    app = jobs_app()
    select(app, "Status", status.title())
    card = card_for(app, "current")
    assert status.title() in [caption.value for caption in card.caption]
    assert not card.button
    assert_no_history(card)


def test_existing_exact_association_does_not_create_a_history_match(isolated_db, jobs_app):
    prior("old-alias", source_id="exact-same")
    record("current", source_id="exact-same")
    rows = posting_evidence()
    assert rows["old-alias"]["application_status_group"] == rows["current"]["application_status_group"]
    assert rows["current"]["application_status"] == "applied"
    app = jobs_app()
    assert not cards(app)
    select(app, "Status", "Applied")
    assert_no_history(card_for(app))
    assert stored_actions() == {"old-alias": "applied"}


@pytest.mark.grouping_off
@pytest.mark.parametrize("mode", ["qualifying-removed", "applied-with-unrelated-removal", "legacy-only"])
def test_legacy_removal_hint_only_coalesces_with_qualifying_removed_history(isolated_db, jobs_app, mode):
    prior("old-removed", status="removed", fingerprint="shared",
          description=JD if mode == "qualifying-removed" else OTHER_JD)
    if mode == "applied-with-unrelated-removal":
        prior("old-applied")
    record("current", fingerprint="shared")
    app = jobs_app()
    card = card_for(app, "current")
    display = next(job for job in app.session_state["jobs_display_snapshot"] if job["record_key"] == "current")
    assert display["similar_job_previously_removed"] is True
    if mode == "qualifying-removed":
        assert_history(card, 1, removed=1, matching=1)
        assert LEGACY not in notes(card)
    else:
        assert LEGACY in notes(card)
        if mode == "legacy-only":
            assert_no_history(card)
        else:
            assert_history(card, 1, applied=1, matching=1)


@pytest.mark.grouping_off
def test_session_status_update_and_explicit_refresh_clear_stale_history(isolated_db, jobs_app):
    prior(status="removed")
    record("current")
    record("second-current")
    app = jobs_app()
    before = [notes(card_for(app, key)) for key in ("current", "second-current")]

    app.button(key="apply-current").click().run()
    assert not app.exception
    assert stored_actions() == {"prior": "removed", "current": "applied"}
    select(app, "Status", "Applied")
    assert_no_history(card_for(app, "current"))

    repo.update_application_status("prior", "new")
    select(app, "Status", "New")
    next(button for button in app.sidebar.button if button.label == "Refresh saved jobs").click().run()
    assert not app.exception
    assert_no_history(card_for(app, "second-current"))
    assert all(HISTORY in text for text in before), "Initial saved-jobs session did not render qualifying history"


@pytest.mark.grouping_off
def test_session_and_dataset_changes_cannot_leak_role_history(isolated_db, jobs_app, tmp_path, monkeypatch):
    token = ["first-dataset"]
    monkeypatch.setattr("src.ui.candidate_identity.cache_token", lambda *args: token[0])
    prior()
    record("current")
    first = jobs_app()
    first_notes = notes(card_for(first, "current"))
    second_session_notes = notes(card_for(jobs_app(), "current"))

    token[0] = "second-dataset"
    new_dataset = tmp_path / "another-dataset"
    new_dataset.mkdir()
    monkeypatch.setattr(database, "DATA_DIR", new_dataset)
    monkeypatch.setattr(database, "DATABASE_PATH", new_dataset / "jobs.duckdb")
    database.initialize_database()
    create_review_supporting_tables()
    repo.initialize_job_eligibility_table()
    seed_resume_profile(RESUME)
    record("current")  # Intentionally reuse the same resume, record key, source ID and role.
    assert_no_history(card_for(jobs_app(), "current"))
    first.run()
    assert not first.exception
    assert_no_history(card_for(first, "current"))
    assert all(HISTORY in text for text in (first_notes, second_session_notes)), (
        "Fresh and existing sessions did not render qualifying history in the original dataset"
    )


@pytest.mark.grouping_off
def test_counts_include_all_qualifying_groups_within_the_window(isolated_db, jobs_app):
    for index in range(27):
        prior(f"handled-{index:02}", status="applied" if index % 2 == 0 else "removed")
    prior("expired", discovered=CURRENT - timedelta(days=181))
    prior("nonmatching", description=OTHER_JD)
    record("current")
    assert_history(card_for(jobs_app(), "current"), 27, applied=14, removed=13, matching=27)


@pytest.mark.grouping_off
def test_view_preserves_p5_and_pipeline_data_on_a_qualifying_card(isolated_db, jobs_app):
    from src import candidate_assessments, employer_ownership_registry, enrich_jobs, targeted_enrichment
    from src.ai.scoring_input_fingerprint import RECEIPT_KEY, build_receipt
    from src.test_candidate_assessments import score

    prior()
    record("current")
    record("score-eligible", title="Data Engineer II")
    record("older-pending", title="Data Engineer III", description=None,
           discovered=CURRENT - timedelta(hours=1))
    record("newer-pending", title="Data Engineer IV", description=None)
    # Nonempty native application, immutable assessments, active pointers and ownership evidence.
    admit_board(BOARD, COMPANY)
    with database.get_connection() as conn:
        candidate_assessments.initialize(conn)
        candidate = candidate_assessments.register_candidate(conn, "Fictional", "Candidate")
        candidate_assessments.associate_resume(conn, candidate, RESUME, confirmed=True)
        for key, value in (("prior", 78), ("current", 91)):
            assessment = score(key, RESUME, value)
            assessment[RECEIPT_KEY] = build_receipt(
                provider="gemini", model="fixture", effective_sha256="a" * 64,
                description=JD, template="Synthetic prompt template", prompt_version=assessment["prompt_version"],
            )
            identity = candidate_assessments.scoring_identity(conn, key)
            candidate_assessments.append_assessment(conn, candidate, identity, assessment)

    def persisted():
        tables = ("application_status", "candidate_assessments", "candidate_active_assessments",
                  employer_ownership_registry.TABLE)
        with database.get_connection() as conn:
            return [conn.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall() for table in tables]

    def projections():
        # Run the existing consumers. No UI mocks are used for their actual selections.
        fields = ("record_key", "application_status_group", "application_status",
                  "application_status_conflict", "ai_score", "candidate_assessment_id")
        display = [tuple(job.get(field) for field in fields) for job in repo.load_all_jobs(RESUME)]
        screening = repo.load_unscreened_job_eligibility_candidates(RESUME, 25)
        scoring = repo.load_candidate_jobs(RESUME, None, 25, 0, reuse_any_model=True)
        inventory = enrich_jobs.load_jobs_to_enrich(25, 80, None, True, False, RESUME,
                                                   inventory_only=True, deduplicate=False)
        enrich, _ = targeted_enrichment.plan_daily_enrichment(inventory, 25, now=CURRENT)
        return display, *([job["record_key"] for job in rows] for rows in (screening, scoring, enrich))

    before, saved = projections(), persisted()
    assert all(saved)
    assert "score-eligible" in before[1] and "score-eligible" in before[2]
    assert {"older-pending", "newer-pending"} <= set(before[3])
    app = jobs_app()
    expected_keys = [row[0] for row in before[0] if row[2] == "new"]
    def shown_keys(tab):
        return [next(button.key.removeprefix("apply-") for button in card.button
                     if button.key and button.key.startswith("apply-")) for card in cards(app, tab)]
    pending = ["newer-pending", "older-pending"]        # without a description: their own list, newest first
    assert shown_keys(0) == [key for key in expected_keys if key not in pending]
    if not shown_keys(1):
        next(box for box in app.tabs[1].selectbox if box.key == "waiting-view").set_value("Archived").run()
    assert shown_keys(1) == pending and set(pending) <= set(expected_keys)
    card = card_for(app, "current")
    assert 'aria-label="AI fit 91%"' in next(iter(card.get("html"))).proto.body
    assert [tab.label for tab in app.tabs] == ["Jobs", "Waiting for description", "Repeats", "Pending Verification",
                                               "Job board search", "Filtered out", "Operations"]
    assert [expander.label for expander in card.expander] == [
        "Scoring details", "Enrichment details", "Advanced actions",
    ]
    assert projections() == before
    assert persisted() == saved
    assert_history(card, 1, applied=1, matching=1)
