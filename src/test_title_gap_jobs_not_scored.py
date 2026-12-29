"""J-12: no AI call for a New job whose title asks for something that is not on the resume (user
decision, December 29, 2026).

Its score was always lowered to SKIP, so the answer was known before asking. The Jobs page shows SKIP
with the reason and no number. ``evaluate_job_admission`` is the only place that decides the gaps, with
the exception for AI work in production. Offline: scratch databases, made-up answers, and no AI.
"""
import json
from types import SimpleNamespace

import pytest

from src import daily_run, database, missing_requirements, run_summary, score_backlog
from src.ai import resume_matcher as matcher
from src.drain_scoring_backlog import drain_scores
from src.job_admission import evaluate_job_admission
from src.repositories import recommendation_repository as repo
from src.residency_eligibility import effective_recommendation
from src.score_jobs_ai import load_candidate_jobs as command_line_jobs
from src.score_labels import TITLE_GAP
from src.test_candidate_assessments import JD
from src.test_duplicate_jobs import (  # noqa: F401 (fixtures)
    RESUME, act, add, candidate, cards, db, isolated_db, jd, rule_matches, save_score, snapshot)
from src.test_far_jobs_not_searched import score_everything
from src.test_p6b_similar_role_history import card_for, cards as page_cards, jobs_app  # noqa: F401 (fixture)
from src.test_resume_matcher_validation import make_profile
from src.test_streamlit_labels import compact_card_app
from src.ui import daily_workflow_service as service, job_recommendation_service, job_visibility

STATUS = service.load_scoring_backlog_status        # the page fixture replaces it
GAPS = {"principal": "Principal Data Engineer", "senior-staff": "Senior/Staff Analytics Engineer",
        "databricks": "Databricks Data Engineer"}
AI_TITLE = "Machine Learning Data Engineer"
IN_PRODUCTION = ["Deployed forecasting models that run every day."]


def queue():
    return {job["record_key"] for job in repo.load_candidate_jobs(RESUME, None, 100, 0, reuse_any_model=True)}


def choose(app, label, value):
    next(box for box in app.selectbox if box.label == label).set_value(value).run()
    assert not app.exception
    return app


def titles(app):
    return {card.subheader[0].value for card in page_cards(app)}


def badge(app, key):
    return card_for(app, key).get("html")[0].proto.body


@pytest.fixture
def jobs(db):  # noqa: F811
    who = candidate()
    for key, title in GAPS.items():
        add(key, company=f"{key} Works", title=title, text=jd(key), days=2)
    add("no-text", company="Quiet Works", title="Principal Data Engineer", text=None, days=1)
    add("plain", company="Plain Works", title="Senior Data Engineer", text=jd("plain"), days=1)
    rule_matches(*GAPS, "no-text", "plain")
    return who


def resume_ai_work(entries):
    with database.get_connection() as connection:
        saved, = connection.execute("SELECT profile_json FROM resume_profiles WHERE resume_hash = ?", [RESUME]).fetchone()
        connection.execute("UPDATE resume_profiles SET profile_json = ? WHERE resume_hash = ?",
                           [json.dumps(dict(json.loads(saved), ai_ml_experience=entries)), RESUME])


# ---------------------------------------------------------------- the queues
def test_no_scoring_queue_has_them_and_they_do_not_wait(jobs):
    assert queue() == {"plain"}
    assert {job["record_key"] for job in command_line_jobs(100, 0, RESUME)} == {"plain"}
    status = service.load_scoring_backlog_status(RESUME, 0)
    assert status.unscored_candidates == 1 and len(status.candidate_posting_keys) == 1


def test_a_job_typed_in_the_board_search_follows_the_same_rule(jobs, monkeypatch):
    from src.ats_search import store
    monkeypatch.setattr(store, "own_records", lambda connection: {*GAPS, "plain"})
    assert queue() == {"plain"}


def test_a_low_fit_job_without_a_gap_is_scored_as_before(jobs, monkeypatch):
    import dataclasses
    original = repo.evaluate_job_admission
    monkeypatch.setattr(repo, "evaluate_job_admission", lambda *args, **options: dataclasses.replace(
        original(*args, **options), admission_decision="exclude"))
    assert queue() == {"plain"}


def test_the_scoring_drain_never_asks_about_them(jobs):
    asked = []
    report = drain_scores(RESUME, profile=object(), delay=0, emit=lambda line: None, max_attempts=5,
                          score=lambda **call: asked.append(call["job"]["record_key"]), save=lambda **call: None)
    assert set(asked) == {"plain"} and report["starting_eligible_unscored"] == 1


def test_the_daily_run_never_asks_about_them(jobs, monkeypatch):
    no_plan = ([], service.load_daily_enrichment_plan(resume_hash=RESUME, include_fresh_cohort=True)[1])
    monkeypatch.setattr(service, "run_email_ingestion", lambda: SimpleNamespace(inserted_jobs=5))
    monkeypatch.setattr(service, "load_daily_enrichment_plan", lambda **options: no_plan)      # no web requests here
    monkeypatch.setattr(score_backlog, "load_cached_profile", lambda **kwargs: object())
    monkeypatch.setattr(score_backlog, "load_cached_resume_text", lambda *args: "resume")
    monkeypatch.setattr(score_backlog, "run_dbt_build", lambda: None)
    asked = score_everything(monkeypatch, score_backlog)
    daily_run._steps(SimpleNamespace(search_limit=100, skip_ats_search=True, score_limit=20))
    assert asked == ["plain"]


def test_missing_requirements_are_not_asked_either(jobs):
    """A score that was saved before the limit of December 24 can still be 75 or more."""
    save_score(jobs, "databricks")
    save_score(jobs, "plain")
    shown = cards()
    assert shown["databricks"]["ai_score"] >= 75 and shown["databricks"]["critical_skill_gaps"]
    assert [job["record_key"] for job in missing_requirements.unchecked(list(shown.values()))] == ["plain"]


def test_one_job_can_still_be_scored_by_hand(jobs, monkeypatch):
    monkeypatch.setattr(job_recommendation_service, "load_cached_profile", lambda *args: object())
    monkeypatch.setattr("src.score_jobs_ai.load_cached_resume_text", lambda *args: "resume")
    asked = score_everything(monkeypatch, job_recommendation_service)
    job_recommendation_service.rescore_saved_job("databricks", RESUME)
    assert asked == ["databricks"]


# ---------------------------------------------------------------- one rule, with its exception
@pytest.mark.parametrize("entries, is_gap", [
    ([], True), (["Built a forecasting model in a course."], True), (IN_PRODUCTION, False)])
def test_ai_work_in_production_counts_for_the_gate_the_queue_the_page_and_the_score(db, entries, is_gap):  # noqa: F811
    candidate()
    add("ai", company="Model Works", title=AI_TITLE, text=jd("ai"), days=1)
    add("ai-databricks", company="Brick Works", title="Databricks Machine Learning Engineer", text=jd("both"), days=1)
    rule_matches("ai", "ai-databricks")
    resume_ai_work(entries)
    gaps = ["Machine Learning"] if is_gap else []
    job = {"record_key": "ai", "title": AI_TITLE, "description": JD}
    person = make_profile(ai_ml_experience=entries)
    assert evaluate_job_admission(job, person).critical_skill_gaps == gaps
    assert evaluate_job_admission(job, person.model_dump()).critical_skill_gaps == gaps
    rows = {row["record_key"]: row for row in snapshot()}
    assert rows["ai"]["critical_skill_gaps"] == gaps
    assert "Databricks" in rows["ai-databricks"]["critical_skill_gaps"]
    assert queue() == (set() if is_gap else {"ai"})
    match = matcher.build_resume_job_match(person, job, "fixture", matcher.fit_score_to_job_match_analysis(
        matcher.FitScore(fit_score=95)), 200, True)
    assert match.overall_score == (74 if is_gap else 95)


def test_a_title_that_the_exception_clears_is_never_left_out():
    """It was scored before, whatever the rest of the posting says."""
    person = make_profile(ai_ml_experience=IN_PRODUCTION)
    found = evaluate_job_admission({"title": "Machine Learning Scientist", "description": "We value curiosity."}, person)
    assert found.critical_skill_gaps == [] and (
        found.admission_decision == "include" or found.role_family_match == "none")


# ---------------------------------------------------------------- the Jobs page
def test_the_page_shows_skip_the_reason_and_no_number(jobs, jobs_app):  # noqa: F811
    app = choose(jobs_app(), "Review view", "Low fit")
    assert titles(app) == set(GAPS.values())
    for key in GAPS:
        shown = card_for(app, key)
        body = shown.get("html")[0].proto.body
        assert ">SKIP</span>" in body and "%" not in body and "Unscored" not in body and "waiting" not in body.casefold()
        assert any(f"{TITLE_GAP}: " in item.value for item in shown.caption)
    choose(app, "Review view", "All relevant")
    assert titles(app) == {"Senior Data Engineer"}
    assert ">Unscored</span>" in badge(app, "plain") and ">SKIP</span>" not in badge(app, "plain")
    for row in snapshot():
        gap = bool(row["critical_skill_gaps"])
        assert (job_visibility.classify_job_fit_bucket(row) == "low_fit") is gap
        assert effective_recommendation(row) == ("skip" if gap else "")
    assert STATUS(RESUME, 0).unscored_candidates == 1


def test_the_recommendation_filter_finds_them_under_skip(jobs, jobs_app):  # noqa: F811
    app = choose(jobs_app(), "Review view", "All")
    assert titles(choose(app, "Recommendation", "SKIP")) == set(GAPS.values())
    assert titles(choose(app, "Recommendation", "Not scored")) == {"Senior Data Engineer"}


def test_a_saved_score_stays_as_it_is(jobs, jobs_app):  # noqa: F811
    save_score(jobs, "databricks")
    before = {row["record_key"]: (row["ai_score"], row["recommendation"]) for row in snapshot()}["databricks"]
    assert before[0] is not None and f">{before[0]}%</span>" in badge(choose(jobs_app(), "Review view", "All"), "databricks")
    assert queue() == {"plain"}
    assert {row["record_key"]: (row["ai_score"], row["recommendation"]) for row in snapshot()}["databricks"] == before


def test_applied_and_removed_jobs_and_a_residency_restriction_keep_their_label():
    unscored = dict(ai_score=None, candidate_assessment_id=None, has_current_complete_ai_assessment=False,
                    recommendation=None, critical_skill_gaps=["Databricks"])
    for status, label in (("new", "SKIP"), ("applied", "Unscored"), ("removed", "Unscored")):
        app = compact_card_app(**unscored, application_status=status)
        assert not app.exception
        assert f">{label}</span>" in app.get("html")[0].proto.body
    restricted = compact_card_app(**unscored, residency_status="INELIGIBLE", residency_evidence="Texas residents only")
    assert ">Residency ineligible</span>" in restricted.get("html")[0].proto.body
