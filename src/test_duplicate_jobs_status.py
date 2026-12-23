"""My action on one copy reaches every copy, with duplicate job grouping on.

Each test here repeats a scenario of an older status test that now runs with grouping off
(marked ``grouping_off``), so the same case is checked both ways. ``covers`` names them.
"""

from datetime import datetime, timedelta, timezone

import pytest

from src import database, drain_enrichment_backlog as drain, enrich_jobs, job_groups, score_backlog as backlog, targeted_enrichment
from src.repositories import recommendation_repository as repo
from src.test_p2_p3a_enrichment_queue import (
    dispatch_spy, keys, preserve_state, queue, seed_alert, seed_reuse_bridge,
)
from src.test_p5b_duplicate_identity import (  # noqa: F401 (fixtures)
    COMPANY, GH, GH_ALIAS, NOW, OTHER_BOARD, OTHER_COMPANY, OTHER_GH, RESUME, admit_board, alias_pair, cards,
    isolated_db, physical_jobs, save_proven, seed_record, stored_actions,
)
from src.test_p6b_similar_role_history import (  # noqa: F401 (fixtures)
    ACTION, CURRENT, JD, LEGACY, OLDER, OTHER_JD, card_for, jobs_app, notes, prior, record, select,
)
from src.test_p11_deduplication_reuse import (  # noqa: F401 (fixtures)
    ONE_POSTING, anchored, groups, one_requisition, raw_and_attempt_rows, registry_rows,
)
from src.ui.jobs_snapshot import display_snapshot, jobs_snapshot, patch_status

UTC = timezone.utc
REAL_CLOCK = job_groups._now        # read before conftest.py replaces it for each test
OTHER_ROLE = "Clinical Trials Biostatistician"


def effective_actions():
    """Every record's status as the queues read it, after the grouping each load starts with."""
    job_groups.refresh()
    with database.get_connection() as connection:
        return repo.automatic_statuses(connection)


def recent_alert(key, **values):
    """An alert too recent to be archived."""
    seed_alert(key, when=NOW, **values)


def rename(key, title=OTHER_ROLE):
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET title = ? WHERE record_key = ?", [title, key])


def set_times(times):
    with database.get_connection() as connection:
        connection.executemany("UPDATE application_status SET updated_at = ? WHERE record_key = ?",
                               [(when, key) for key, when in times.items()])


def assert_one_job(status, stored):
    """Every copy shows one action on one card, and only my own actions are stored."""
    before = stored_actions()
    assert before == stored
    assert set(effective_actions().values()) == {status}
    rows = physical_jobs()
    assert {row["application_status"] for row in rows.values()} == {status}
    assert not any(row["application_status_conflict"] for row in rows.values())
    assert len(cards()) == 1
    assert stored_actions() == before
    return rows


# --- Several actions on one job --------------------------------------------------------

@pytest.fixture(params=["verified", "native", "anchored"])
def copies(request, isolated_db):  # noqa: F811
    """Three copies: one verified posting, one shared source ID, or a verified and a matched copy."""
    if request.param == "native":
        for key in ("one", "two", "untouched"):
            seed_record(key, source_id="same-posting")
        return "one", "two"
    if request.param == "anchored":
        request.getfixturevalue("anchored")
        seed_record("untouched", source="wellfound")
        return "verified", "copy"
    entry = request.getfixturevalue("alias_pair")
    save_proven("untouched", GH, entry, source="lensa")
    return "first", "alias"


@pytest.mark.parametrize("first, second, times, expected", [
    ("applied", "removed", (0, 1), "applied"),
    ("applied", "removed", (0, 0), "applied"),
    ("applied", "removed", None, "applied"),
    ("removed", "applied", (0, 1), "applied"),
    ("removed", "applied", (1, 0), "applied"),
    ("new", "applied", (0, 1), "applied"),
    ("applied", "new", (0, 1), "applied"),
    ("applied", "applied", (None, 1), "applied"),
    ("removed", "new", (0, 1), "new"),
    ("new", "removed", (0, 1), "removed"),
])
def test_two_actions_on_one_job_show_one_status(copies, first, second, times, expected):
    """covers p5b conflict_does_not_pick_a_group_status (3), conflicting_explicit_actions; p5c2 compatible_actions,
    same_source_conflict (4), own_action_keeps_null_time, conflict_preserves_missing_times; p11 conflicting_actions."""
    one, two = copies
    repo.update_application_status(one, first)
    repo.update_application_status(two, "removed" if second == "new" else second)
    if second == "new":
        repo.update_application_status(two, "new")
    when = {key: None if minutes is None else NOW + timedelta(minutes=minutes)
            for key, minutes in zip((one, two), times or (None, None))}
    set_times(when)
    rows = assert_one_job(expected, {one: first, two: second})
    if expected != "new":
        source = one if first == expected else two
        if second == expected and times and None not in times and times[1] > times[0]:
            source = two
        others = [row for key, row in rows.items() if key not in (one, two)]
        if first != second:
            assert {row["application_status_record_key"] for row in others} <= {source}
    # An application is always visible, whatever else was recorded.
    if "applied" in (first, second):
        assert all(row["job_applied_source"] for row in rows.values())


def test_only_the_applied_record_can_end_its_application(copies):
    """covers p5c2 snapshot_reveals_hidden_conflicting_actions_and_deliberate_updates;
    status_performance conflict_preserves_exact_actions, changing_action_time."""
    one, two = copies
    state = {"jobs_snapshot": repo.load_all_jobs(RESUME, for_session_snapshot=True), "jobs_snapshot_resume_hash": RESUME}

    def shown():
        jobs_snapshot(state, RESUME, lambda **_: repo.load_all_jobs(RESUME, for_session_snapshot=True))
        cached = {card["record_key"]: card["application_status"] for card in display_snapshot(state)}
        fresh = {card["record_key"]: card["application_status"] for card in repo.load_all_jobs(RESUME)}
        assert list(cached.values()) == list(fresh.values())
        return list(cached.values())
    for key, status, expected in ((one, "applied", "applied"), (two, "removed", "applied"), (one, "removed", "removed"),
                                  (two, "applied", "applied"), (two, "new", "new"), (one, "removed", "removed"),
                                  (one, "new", "new")):
        patch_status(state, key, status, repo.update_application_status)
        assert shown() == [expected], (key, status)
    assert stored_actions() == {one: "new", two: "new"}


def test_a_disputed_job_is_not_searched_scored_or_screened_again(isolated_db, monkeypatch):  # noqa: F811
    """covers p5c2 disputed_action (2); p2_p3a dispute_keeps_untouched_alias, fresh_dispute_releases_untouched_alias."""
    for key in ("a", "b", "untouched"):
        recent_alert(key)
    recent_alert("other", native="7654", url="https://www.linkedin.com/jobs/view/7654/", title=OTHER_ROLE)
    planned = [row for row in queue(inventory=True) if row["record_key"] == "untouched"]
    worker = dispatch_spy(monkeypatch)
    for key, status in (("a", "removed"), ("b", "applied")):
        repo.update_application_status(key, status)
        enrich_jobs.process_enrichment_batch(planned, client=None)
        worker.assert_not_called()
        assert keys(queue()) == ["other"]
        assert keys(backlog_queue()) == ["other"]
    rows = enrich_jobs.load_jobs_to_enrich(25, 80, None, True, False, RESUME, inventory_only=True, deduplicate=False)
    selected, _ = targeted_enrichment.plan_daily_enrichment(rows, 25)
    assert keys(selected) in ([], ["other"])
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = ?", [JD])
        connection.execute("""INSERT INTO job_matches (record_key, search_id, search_title, match_score, title_score,
                location_score, keyword_score, freshness_score, matched_keywords, excluded_keywords, reasons,
                is_recommended, needs_review)
            SELECT record_key, 'search', title, 90, 90, 100, 90, 80, '[]', '[]', '[]', true, false FROM raw_jobs""")
    assert keys(repo.load_candidate_jobs(RESUME, None, 10, 0, reuse_any_model=True)) == ["other"]
    assert keys(repo.load_unscreened_job_eligibility_candidates(RESUME, 10)) == ["other"]


def backlog_queue():
    return drain.pending_jobs(drain.load_queue())


def test_the_status_filters_show_a_disputed_job_once(isolated_db, jobs_app):  # noqa: F811
    """covers p5c2 jobs_status_filters_show_each_disputed_action_and_warning."""
    now = CURRENT
    record("applied", source_id="same", status="applied", action=now, discovered=now)
    record("removed", source_id="same", status="removed", action=now, discovered=now, title="Data Engineer II")
    record("untouched", source_id="same", discovered=now)
    app = jobs_app()
    for status, count in (("Applied", 1), ("Removed", 0), ("New", 0)):
        select(app, "Status", status)
        assert len({button.key for button in app.tabs[0].button if (button.key or "").startswith("remove-")}
                   | {header.value for header in app.tabs[0].subheader} - {"Jobs"}) >= count
        assert len({header.value for header in app.tabs[0].subheader} - {"Jobs"}) == count
        assert not any("Conflicting" in warning.value for warning in app.tabs[0].warning)


# --- Copies that the posting layer cannot connect --------------------------------------

@pytest.mark.parametrize("status", ["applied", "removed"])
@pytest.mark.parametrize("described", [True, False], ids=["description", "title"])
def test_a_copy_without_posting_proof_follows_my_action(isolated_db, status, described):  # noqa: F811
    """covers p5b native_source_id_with_missing_ats_proof; recommendation_repository fuzzy_duplicate,
    untrusted_verified_key; status_performance distinct_linkedin_ids; p5c1 unqualified_official_locs."""
    text = JD if described else ""
    seed_record("old", source_id="10001", description=text)
    seed_record("copy", source_id="10001", description=text)
    seed_record("another-source", source="wellfound", source_id="10001", description=text)
    seed_record("another-id", source_id="10002", description=text)
    seed_record("other-role", source_id="10003", description=OTHER_JD if described else "")
    rename("other-role")
    repo.update_application_status("old", status)
    assert effective_actions() == dict.fromkeys(("old", "copy", "another-source", "another-id"), status) | {
        "other-role": "new"}
    rows = physical_jobs()
    # The posting layer still keeps them apart: only the job is shared, not proof or a link.
    assert len({groups()[key] for key in ("old", "another-source", "another-id")}) == 3
    assert rows["another-source"]["application_status_scope"] == rows["another-id"]["application_status_scope"] == "same_job"
    assert rows["another-source"]["application_status_record_key"] == "old"
    assert stored_actions() == {"old": status}
    assert cards() == {next(iter(cards() - {"other-role"})), "other-role"}


@pytest.mark.parametrize("url, trusted", [("https://www.builtinsf.com/job/senior-analytics-engineer/7239437", True),
                                          ("https://job-boards.greenhouse.io/jobs/101", True)])
def test_a_misleading_official_link_shares_nothing_between_different_roles(isolated_db, url, trusted):  # noqa: F811
    """covers actionability legacy_builtin_key; p5c1 unqualified_official_locs; recommendation_repository untrusted."""
    for key in ("applied", "copy", "other-role"):
        seed_record(key, source="builtin", description="")
        with database.get_connection() as connection:
            connection.execute("""INSERT INTO job_enrichment_attempts (record_key, source, requested_url, status,
                    description_word_count, attempt_count, last_attempted_at, official_url_status, official_job_url,
                    verified_posting_key, verified_posting_key_source, verified_posting_key_trust)
                VALUES (?, 'builtin', ?, 'enriched', 0, 1, now(), 'FOUND_VERIFIED', ?, 'greenhouse:123',
                        'official_found_verified', 'trusted')""", [key, url, url])
    rename("other-role")
    repo.update_application_status("applied", "applied")
    assert effective_actions() == {"applied": "applied", "copy": "applied", "other-role": "new"}
    assert len(set(groups().values())) == 3
    assert physical_jobs()["copy"]["application_status_scope"] == "same_job"


def test_source_siblings_follow_one_action_and_another_employer_does_not(isolated_db):  # noqa: F811
    """covers p5c2 unambiguous_bridge_includes_actions_from_source_siblings_without_proof."""
    board = admit_board(GH.rsplit("/jobs/", 1)[0], COMPANY)
    save_proven("anchor", GH, board, source_id="bridge")
    seed_record("raw-sibling", source_id="bridge")
    seed_record("untouched", source_id="bridge")
    save_proven("scoped", GH_ALIAS, board, source="wellfound")
    save_proven("other-tenant", OTHER_GH, admit_board(OTHER_BOARD, OTHER_COMPANY), source="lensa")
    mine = ("anchor", "raw-sibling", "untouched", "scoped")
    repo.update_application_status("raw-sibling", "removed")
    assert effective_actions() == dict.fromkeys(mine, "removed") | {"other-tenant": "new"}
    repo.update_application_status("scoped", "applied")
    assert effective_actions() == dict.fromkeys(mine, "applied") | {"other-tenant": "new"}
    assert stored_actions() == {"raw-sibling": "removed", "scoped": "applied"}
    with database.get_connection() as connection:
        assert connection.execute(
            "SELECT 1 FROM job_enrichment_attempts WHERE record_key = 'raw-sibling'").fetchone() is None


def test_one_requisition_and_its_unresolved_alerts_are_one_job_and_stay_unverified(one_requisition):  # noqa: F811
    """covers p11 one_requisition_is_one_card_and_one_status_and_stays_unverified."""
    from src.actionability import trusted_key
    registry_before, rows_before = registry_rows(), raw_and_attempt_rows()
    assert {groups()[key] for key in ONE_POSTING} != {groups()["ziprecruiter"]}
    assert len(cards()) == 1
    repo.update_application_status("bebee-b", "removed")
    rows = assert_one_job("removed", {"bebee-b": "removed"})
    for job in rows.values():
        assert job["official_url_status"] != "FOUND_VERIFIED" and not job["official_job_url"]
        assert not job["verified_posting_key"] and not trusted_key(job)
    assert registry_rows() == registry_before and raw_and_attempt_rows() == rows_before


@pytest.mark.parametrize("third_party", [False, True])
def test_trusted_untrusted_and_other_requisitions_follow_the_rules(third_party):
    """covers status_performance applied_removed_exact_and_trusted_propagation, conflict_preserves_exact_actions,
    third_party_key_no_cross_status."""
    from src.test_recommendation_repository import with_temp_review_database
    from src.test_status_performance import RepositoryTests, initialize_session
    case = RepositoryTests()

    def scenario():
        case.seed()
        if third_party:
            with database.get_connection() as connection:
                connection.execute("UPDATE job_enrichment_attempts SET official_job_url = "
                                   "'https://www.builtinsf.com/job/role/123' WHERE record_key = 'shared'")
            rename("other")     # "shared" now states no requisition and would match "other" as well
        state = initialize_session(repo.load_all_jobs("resume-1", for_session_snapshot=True))
        for key, status, expected in (("a", "applied", "applied"), ("shared", "removed", "applied"),
                                      ("a", "removed", "removed"), ("shared", "new", "new"), ("a", "new", "new")):
            patch_status(state, key, status, repo.update_application_status)
            jobs_snapshot(state, "resume-1", lambda **kw: repo.load_all_jobs(for_session_snapshot=True, **kw))
            case.assert_fresh(state)
            shown = {job["record_key"]: job["application_status"] for job in state["jobs_snapshot"]}
            assert shown.pop("other") == "new"      # a different official requisition
            assert len(shown) >= 3 and set(shown.values()) == {expected}
            assert len(display_snapshot(state)) == 2
        assert stored_actions() == {"a": "new", "shared": "new"}
    with_temp_review_database(scenario)


def test_action_times_never_undo_an_application_across_sources():
    """covers status_performance changing_action_time_never_discards_conflicting_cards_or_rewrites_history."""
    from src.test_recommendation_repository import with_temp_review_database
    from src.test_status_performance import RepositoryTests
    case = RepositoryTests()

    def scenario():
        case.seed_cross_source_opening()
        repo.update_application_status("linkedin-opening", "applied")
        repo.update_application_status("lensa-opening", "removed")
        for applied, removed in ((2000, 2001), (2001, 2000)):
            set_times({"linkedin-opening": datetime(applied, 1, 1, tzinfo=UTC),
                       "lensa-opening": datetime(removed, 1, 1, tzinfo=UTC)})
            shown = repo.load_all_jobs("resume-1")
            assert [job["application_status"] for job in shown] == ["applied"]
            assert shown[0]["application_status_record_key"] == "linkedin-opening"
        assert stored_actions() == {"linkedin-opening": "applied", "lensa-opening": "removed"}
    with_temp_review_database(scenario)


def test_unverified_lensa_copies_are_one_unverified_card():
    """covers aggregator_visibility lensa_non_verified_statuses_are_visible_but_unverified."""
    from src import test_aggregator_visibility as old

    def scenario():
        for status in (old.OFFICIAL_BLOCKED, old.OFFICIAL_NOT_FOUND, old.OFFICIAL_ERROR, old.OFFICIAL_AMBIGUOUS):
            old.seed_lensa(record_key=f"aceable-{status.lower()}", official_status=status)
        jobs = repo.load_all_jobs(resume_hash="")
        assert len(jobs) == 1 and len(jobs[0]["job_copies"]) == 3
        assert old.job_card_state(jobs[0]).startswith("Unverified")
        target = old.select_job_open_target(jobs[0])
        assert (target.label, target.url) == ("Open original source listing — unverified", jobs[0]["apply_url"])
        repo.update_application_status(jobs[0]["record_key"], "removed")
        assert set(effective_actions().values()) == {"removed"} and len(effective_actions()) == 4
    old.with_temp_database(scenario)


@pytest.mark.parametrize("status", ["applied", "removed"])
def test_an_employer_posting_of_a_handled_job_stays_handled_and_keeps_its_own_proof(status):
    """covers employer_careers current_employer_opportunity_is_distinct_from_unproven_aggregator_history (2)."""
    from src.enrichment import official_job_resolver as resolver
    from src.test_employer_careers import POST, Tests, original
    from src.test_recommendation_repository import with_temp_review_database
    from src.verified_posting_identity import normalize_official_url, verified_posting_key_from_url

    def scenario():
        enrich_jobs.initialize_enrichment_tables()
        alert = original() | dict(source_job_id="aggregator-123",
                                  apply_url="https://glassdoor.com/job-listing/data-engineer?jobListingId=123")
        database.insert_jobs([alert], dict(email_message_id="historical-alert"))
        alert_key = database.create_record_key(alert, "historical-alert")
        repo.update_application_status(alert_key, status)
        case = Tests()
        with case.client(case.pages()) as client:
            resolved = resolver.resolve_official_job(original(), client)
        current = dict(source="employer", source_job_id=normalize_official_url(POST), title=resolved.resolved_title,
                       company_name=resolved.resolved_company, location=resolved.resolved_location, apply_url=POST,
                       description=resolved.description_result.description)
        event = "employer-discovery:" + verified_posting_key_from_url(POST)
        database.insert_jobs([current], dict(email_message_id=event, folder="employer-discovery"))
        current["record_key"] = database.create_record_key(current, event)
        enrich_jobs.save_enrichment_attempt(current, resolved.description_result,
                                            identity_validation=resolved.identity_validation,
                                            official_resolution=resolved, description_update=resolved.description_result)
        rows = {job["record_key"]: job for job in repo.load_all_jobs(for_session_snapshot=True)}
        assert {key: row["application_status"] for key, row in rows.items()} == {
            alert_key: status, current["record_key"]: status}
        assert rows[current["record_key"]]["application_status_scope"] == "same_job"
        assert rows[current["record_key"]]["description_state"] == "FULL_JD"
        assert len(repo.prepare_job_display(list(rows.values()))) == 1
        assert stored_actions() == {alert_key: status}
        with database.get_connection() as connection:       # no proof is copied to the alert
            assert connection.execute("SELECT 1 FROM job_enrichment_attempts WHERE record_key = ?",
                                      [alert_key]).fetchone() is None
    with_temp_review_database(scenario)


# --- Queues ----------------------------------------------------------------------------

@pytest.mark.parametrize("status", ["applied", "removed"])
def test_the_queue_skips_every_copy_of_a_handled_job(isolated_db, status):  # noqa: F811
    """covers p2_p3a automatic_queue_and_drain_exclude_handled_before_reuse (2)."""
    recent_alert("handled")
    recent_alert("alias")
    recent_alert("copy", native="5555", url="https://www.linkedin.com/jobs/view/5555/")
    recent_alert("available", native="7654", url="https://www.linkedin.com/jobs/view/7654/", title=OTHER_ROLE)
    repo.update_application_status("handled", status)
    set_times({"handled": None})
    assert effective_actions() == dict.fromkeys(("handled", "alias", "copy"), status) | {"available": "new"}
    before = preserve_state()
    assert keys(queue()) == keys(backlog_queue()) == ["available"]
    assert preserve_state() == before


@pytest.mark.parametrize("status", ["applied", "removed"])
def test_an_action_during_a_batch_stops_every_later_copy(isolated_db, monkeypatch, status):  # noqa: F811
    """covers p2_p3a_dispatch_membership status_committed_during_batch_stops_later_members (2)."""
    from src.test_p2_p3a_dispatch_membership import OTHER_POSTING, REAL_GUARD, plan
    recent_alert("first", native="7654", url=OTHER_POSTING, title=OTHER_ROLE)
    recent_alert("alias")
    recent_alert("handled")
    recent_alert("copy", native="5555", url="https://www.linkedin.com/jobs/view/5555/")
    jobs = [plan("first", OTHER_POSTING), plan("alias"), plan("copy", "https://www.linkedin.com/jobs/view/5555/")]
    queue(inventory=True)
    assert [REAL_GUARD(job, {}) for job in jobs] == [False] * 3

    def act(**kwargs):
        if kwargs["job"]["record_key"] == "first":
            repo.update_application_status("handled", status)
        return enrich_jobs.failed_processing_result(kwargs["job"], RuntimeError("offline worker spy"))
    worker = dispatch_spy(monkeypatch)
    worker.side_effect = act
    enrich_jobs.process_enrichment_batch(jobs, client=None)
    assert [call.kwargs["job"]["record_key"] for call in worker.call_args_list] == ["first"]
    skips = {}
    assert [REAL_GUARD(job, skips) for job in jobs] == [False, True, True]
    assert {key: value[1] for key, value in skips.items()} == {"alias": status, "copy": status}


def test_a_removed_job_is_skipped_before_and_after_offline_reuse(isolated_db):  # noqa: F811
    """covers p2_p3a offline_reuse_reapplies_handled_guard_to_newly_linked_observation."""
    seed_reuse_bridge(status="removed")
    assert effective_actions()["unresolved"] == "removed"
    skips = {}
    assert enrich_jobs.load_jobs_to_enrich(25, 80, None, False, False, handled_skips=skips) == []
    assert effective_actions() == dict.fromkeys(("donor", "receiver", "unresolved"), "removed")
    assert {value[1] for value in skips.values()} <= {"removed"}
    assert stored_actions() == {"donor": "removed"}


def test_scoring_and_screening_skip_a_handled_job_from_any_copy():
    """covers enrichment_recovery scoped_repository_queries_keep_status_graph;
    scoring_queue_guards applied_removed_inheritance_and_exact_new_precedence."""
    from src.test_recommendation_repository import with_temp_review_database
    from src.test_scoring_queue_guards import seed_linked

    def scenario():
        seed_linked("recent", "900001")
        seed_linked("older", "900002")
        seed_linked("other-role", "900003")
        rename("other-role")
        with database.get_connection() as connection:
            connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = 'other-role'", [OTHER_JD])
        seed_linked("removed-alias", "900001", state="removed")
        args = dict(resume_hash="unregistered", model_name=None, limit=10, minimum_rule_score=0, reuse_any_model=True)
        for scope in (("recent",), ("older",)):         # the action is outside the scope and still counts
            assert repo.load_candidate_jobs(**args, record_keys=scope) == []
            assert repo.load_unscreened_job_eligibility_candidates("unregistered", 10, record_keys=scope) == []
        assert keys(repo.load_candidate_jobs(**args, record_keys=("other-role",))) == ["other-role"]
        assert repo.load_candidate_jobs(**args, record_keys=()) == []
        repo.update_application_status("recent", "applied")
        repo.update_application_status("older", "new")          # another copy's New does not reopen it
        assert keys(repo.load_candidate_jobs(**args)) == ["other-role"]
        assert effective_actions()["older"] == "applied"
    with_temp_review_database(scenario)


@pytest.mark.parametrize("copy", [True, False], ids=["copy-of-a-scored-job", "new-job"])
def test_only_a_job_without_a_score_is_scored_and_old_scores_stay(copy):
    """covers candidate_assessments new_job_scores_once_with_latest_resume_and_retains_original_scores."""
    from unittest.mock import patch
    from src.test_candidate_assessments import (
        JD as SCORED_JD, NEW, OLD, FitScore, build_resume_job_match, fit_score_to_job_match_analysis, migrate,
        seed_review_job, with_temp_review_database,
    )

    def scenario():
        migrate()
        title = "Senior Data Engineer" if copy else "Business Intelligence Developer"
        seed_review_job("new-job", title, description=SCORED_JD)
        with database.get_connection() as connection:
            connection.execute("""INSERT INTO job_matches (record_key, search_id, search_title, match_score, title_score,
                    location_score, keyword_score, freshness_score, matched_keywords, excluded_keywords, reasons,
                    is_recommended, needs_review)
                VALUES ('new-job', 'search', ?, 90, 90, 90, 90, 90, '[]', '[]', '[]', true, false)""", [title])
            before = connection.execute("SELECT * FROM resume_job_scores ORDER BY ALL").fetchall()

        def provider(**kwargs):
            return build_resume_job_match(kwargs["resume_profile"], kwargs["job"], "fixture-provider",
                                          fit_score_to_job_match_analysis(FitScore(fit_score=88)), 200, True)
        with patch.object(backlog, "screen_unscreened_jobs") as screen, patch.object(backlog, "run_dbt_build"), \
                patch.object(backlog, "score_resume_against_job", side_effect=provider) as call, \
                patch.object(backlog, "score_resume_against_job_openai", side_effect=AssertionError("No fallback")):
            screen.return_value.screened = 0
            assert backlog.score_backlog(OLD, 10, 0).scores_saved == (0 if copy else 1)
            assert backlog.score_backlog(OLD, 10, 0).scores_saved == 0
            assert call.call_count == (0 if copy else 1)
        with database.get_connection() as connection:
            assert connection.execute("SELECT * FROM resume_job_scores ORDER BY ALL").fetchall() == before
            assert connection.execute("SELECT count(*) FROM candidate_assessments WHERE resume_hash = ?",
                                      [NEW]).fetchone()[0] >= (0 if copy else 1)
    with_temp_review_database(scenario)


def test_alerts_recovered_to_one_ats_posting_are_removed_and_not_recovered_again(monkeypatch):
    """covers r01 p11_alerts_recovered_to_one_ats_posting_share_a_card_status_and_queue_slot."""
    from src import test_r01_employer_first_recovery as r01
    world = r01.World({**r01.ats_pages(), r01.ALERT: r01.redirect(r01.GATE)})
    with r01.recovery(monkeypatch, r01.two_alerts()):
        r01.run(world, ("job1", "job2"), name="grouped_two_alerts_one_posting")
        shown = repo.load_all_jobs()
        assert len(shown) == 1
        assert r01.select_job_open_target(shown[0]).url == r01.ATS_POST
        repo.update_application_status("job1", "removed")
        assert effective_actions() == {"job1": "removed", "job2": "removed"}
        assert stored_actions() == {"job1": "removed"}
        assert r01.daily_selection({"job1", "job2"}, True) == []
    assert "alert" not in world.order and "search" not in world.order


# --- The Jobs tab ----------------------------------------------------------------------

def assert_shown_as(app, status, key):
    """The job is one card under its status, with no earlier-role note about itself."""
    for label in ("New", "Applied", "Removed"):
        select(app, "Status", label)
        shown = {card["record_key"] for card in app.session_state["jobs_display_snapshot"]
                 if card["application_status"] == label.lower()}
        assert (key in {copy["record_key"] for card in app.session_state["jobs_display_snapshot"]
                        if card["record_key"] in shown for copy in card.get("job_copies", ())}
                or key in shown) is (label.lower() == status), label


@pytest.mark.parametrize("action", [ACTION, None, CURRENT, CURRENT + timedelta(microseconds=1)],
                         ids=["before", "null", "equal-to-discovery", "after-discovery"])
def test_an_action_counts_whatever_its_time(isolated_db, jobs_app, action):  # noqa: F811
    """covers p6b unreliable_or_nonprior_action_withholds_history (3), earlier_reliable_alert_blocks_an_action."""
    prior(action=action)
    record("current", alert=ACTION - timedelta(hours=1))
    assert_shown_as(jobs_app(), "applied", "current")
    assert stored_actions() == {"prior": "applied"}


@pytest.mark.parametrize("tie", [False, True], ids=["latest-action", "equal-timestamp-tie"])
def test_the_latest_of_several_applications_is_shown(isolated_db, jobs_app, tie):  # noqa: F811
    """covers p6b text_and_date_come_from_selected_historical_action (2); p6c read_physical_action_from_collapsed_alias."""
    prior("a-action", source_id="older", description=None)
    prior("z-action", source_id="older", action=ACTION if tie else ACTION - timedelta(days=5))
    record("current")
    assert_shown_as(jobs_app(), "applied", "current")
    row = physical_jobs()["current"]
    assert (row["application_status_record_key"], row["job_applied_at"]) == ("a-action", ACTION)
    assert row["description_state"] == "FULL_JD"


def test_older_and_current_disputes_end_as_one_application(isolated_db, jobs_app):  # noqa: F811
    """covers p6b historical_p5_conflict_contributes_no_agreed_action, current_disputed_new_card_receives_no_history,
    handled_current_card_has_no_history."""
    prior("old-applied", source_id="old-disputed")
    prior("old-removed", source_id="old-disputed", status="removed")
    record("current", source_id="new-disputed", status="new", action=CURRENT)
    record("current-conflict", source_id="new-disputed", status="removed", action=CURRENT)
    app = jobs_app()
    assert_shown_as(app, "applied", "current")
    assert len(app.session_state["jobs_display_snapshot"]) == 1
    assert not any("Conflicting" in warning.value for warning in app.tabs[0].warning)


@pytest.mark.parametrize("mode, expected", [("same-description", "removed"), ("applied-elsewhere", "applied"),
                                            ("different-description", "new")])
def test_a_removed_job_reaches_only_its_own_copies(isolated_db, jobs_app, mode, expected):  # noqa: F811
    """covers p6b legacy_removal_hint_only_coalesces_with_qualifying_removed_history (3)."""
    different = "\n".join(f"Prepare the {word} ledger and settle vendor invoices for the {word} office every month."
                          for word in ("north", "south", "east", "west", "harbor", "valley", "river", "mountain"))
    different = "Responsibilities:\n" + different + "\nRequirements:\n" + different.replace("Prepare", "Audit")
    prior("old-removed", status="removed", fingerprint="shared", description=JD if mode == "same-description" else different)
    if mode == "applied-elsewhere":
        prior("old-applied")
    record("current", fingerprint="shared")
    app = jobs_app()
    assert_shown_as(app, expected, "current")
    assert effective_actions()["old-removed"] == "removed"
    if mode == "different-description":
        select(app, "Status", "New")
        assert LEGACY in notes(card_for(app, "current"))        # the hint stays, the action does not


def test_actions_in_the_app_reach_every_copy_and_can_be_withdrawn(isolated_db, jobs_app):  # noqa: F811
    """covers p6b session_status_update_and_explicit_refresh; p6c status_overlay_adds_and_removes_history."""
    record("current")
    record("second-current")
    app = jobs_app()
    key = next(card["record_key"] for card in app.session_state["jobs_display_snapshot"])
    app.button(key=f"apply-{key}").click().run()
    assert not app.exception and stored_actions() == {key: "applied"}
    for copy in ("current", "second-current"):
        assert_shown_as(app, "applied", copy)
    repo.update_application_status(key, "new")
    next(button for button in app.sidebar.button if button.label == "Refresh saved jobs").click().run()
    for copy in ("current", "second-current"):
        assert_shown_as(app, "new", copy)


@pytest.mark.parametrize("location, text, together", [
    ("United States (Remote)", None, True),
    ("Candidates must live in North Carolina.", None, True),
    ("Candidates must live in North Carolina.", "Candidates must live in California.", False),
])
def test_residency_keeps_jobs_apart_only_when_both_state_one(isolated_db, location, text, together):  # noqa: F811
    """covers p6c retained_verified_conflict_vetoes_matching_display_labels (2)."""
    from src.test_recommendation_repository import seed_verified_attempt
    prior()
    record("current", description=JD + ("\n" + text if text else ""))
    seed_verified_attempt("prior", "greenhouse:101", official_job_url=GH, description=JD)
    with database.get_connection() as connection:
        connection.execute("UPDATE job_enrichment_attempts SET official_resolved_company = ?, official_resolved_location = ?"
                           " WHERE record_key = 'prior'", [COMPANY, location])
    assert effective_actions() == {"prior": "applied", "current": "applied" if together else "new"}


@pytest.mark.parametrize("requisition, together", [("JD-55220", False), ("JD-55219", True)])
def test_a_requisition_stated_in_the_text_keeps_jobs_apart(isolated_db, requisition, together):  # noqa: F811
    """Grouping-on side of p6c retained_description_requisitions_guard_rendered_history."""
    prior(description="Requisition ID: JD-55219\nMaintain data pipelines.")
    record("current", description=f"Requisition ID: {requisition}\nMaintain data pipelines.")
    assert effective_actions() == {"prior": "applied", "current": "applied" if together else "new"}


def test_the_waiting_list_hides_low_fit_jobs_until_asked(isolated_db, jobs_app):  # noqa: F811
    now = CURRENT
    record("relevant", title="Analytics Engineer", description=None, discovered=now)
    record("nurse", title="Registered Nurse", description=None, discovered=now)
    app = jobs_app()

    def titles():
        return {heading.value for heading in app.tabs[1].subheader} - {"Waiting for description"}
    hidden = titles()
    assert "Analytics Engineer" in hidden and "Registered Nurse" not in hidden
    next(box for box in app.tabs[1].checkbox if box.key == "waiting-low-fit").check().run()
    assert not app.exception and titles() >= hidden


# --- The switch ------------------------------------------------------------------------

def test_grouping_cannot_be_switched_off_outside_tests():
    """The marker lives in conftest.py. No product file reads a setting that disables grouping."""
    import ast
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for name in ("job_groups", "duplicate_jobs"):
        source = (root / "src" / f"{name}.py").read_text()
        assert "environ" not in source and "getenv" not in source, name
    functions = {node.name: node for node in ast.parse((root / "src/job_groups.py").read_text()).body
                 if isinstance(node, ast.FunctionDef)}
    assert [argument.arg for argument in functions["active"].args.args] == ["connection"]
    assert {argument.arg for argument in functions["refresh"].args.kwonlyargs} == {"now", "force"}
    product = [path for folder in ("src", "scripts") for path in (root / folder).rglob("*.py")
               if not path.name.startswith("test_")] + [root / "streamlit_app.py"]
    for path in product:
        text = path.read_text()
        assert "job_groups.active =" not in text and "job_groups.refresh =" not in text and "_grouping_off" not in text, path


def test_grouping_uses_the_real_date_outside_tests():
    assert abs(REAL_CLOCK() - datetime.now(UTC)) < timedelta(seconds=5)


def test_grouping_is_on_unless_a_test_is_marked(isolated_db):  # noqa: F811
    seed_record("a")
    seed_record("b", source="wellfound")
    assert len(cards()) == 1
    with database.get_connection() as connection:
        assert job_groups.active(connection)


@pytest.mark.grouping_off
def test_a_marked_test_sees_one_card_per_posting(isolated_db):  # noqa: F811
    seed_record("a")
    seed_record("b", source="wellfound")
    assert len(cards()) == 2
