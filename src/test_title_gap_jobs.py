"""A job whose title asks for something the resume does not show is visible, with a low score.

Before December 24, 2026 such a job ("Principal", "Senior/Staff", "Databricks", "Power BI") was
hidden from the Jobs page and never scored. Since December 29, 2026 the page shows it as SKIP and the
queues do not ask the AI (test_title_gap_jobs_not_scored.py). The scratch database and the real loaders are used;
nothing contacts a live site or an AI.
"""
import pytest

from src.ai import resume_matcher as matcher
from src.job_admission import evaluate_job_admission
from src.repositories import recommendation_repository as repo
from src.score_labels import TITLE_GAP
from src.test_candidate_assessments import JD
from src.test_duplicate_jobs import (  # noqa: F401 (fixtures)
    RESUME, add, candidate, cards, db, isolated_db, jd, rule_matches, snapshot)
from src.test_resume_matcher_validation import make_profile
from src.test_streamlit_labels import compact_card_app
from src.ui import job_visibility as visibility

TITLES = {"principal": "Principal Data Engineer", "senior-staff": "Senior/Staff Analytics Engineer",
          "databricks": "Databricks Data Engineer"}


def queue(limit=20):
    return {job["record_key"] for job in repo.load_candidate_jobs(
        resume_hash=RESUME, model_name="model-1", limit=limit, minimum_rule_score=0, reuse_any_model=False)}


@pytest.fixture
def gap_jobs(db):  # noqa: F811
    candidate()
    for number, (key, title) in enumerate(TITLES.items()):
        add(key, company=f"Company{number} Works", title=title, text=jd(key), days=number + 1)
    add("no-text", company="Quiet Works", title="Principal Data Engineer", text=None, days=1)
    add("plain", company="Plain Works", title="Senior Data Engineer", text=jd("plain"), days=1)
    add("other-role", company="Other Works", title="Software Engineer", text=jd("other"), days=1)
    rule_matches(*TITLES, "no-text", "plain", "other-role")


def test_the_jobs_page_shows_them_in_low_fit_and_says_why(gap_jobs):
    rows = {row["record_key"]: row for row in snapshot()}
    for key in (*TITLES, "no-text"):
        assert rows[key]["_snapshot_new_admitted"] and rows[key]["critical_skill_gaps"], key
        assert visibility.classify_job_fit_bucket(rows[key]) == "low_fit"
        assert rows[key]["fit_priority_label"] == "Low"
    assert set(cards()) >= {*TITLES, "no-text", "plain"}
    assert not rows["plain"]["critical_skill_gaps"]
    assert not rows["other-role"]["_snapshot_new_admitted"]                 # not a data job: still hidden
    captions = [item.value for item in compact_card_app(critical_skill_gaps=["Databricks"]).caption]
    assert any(f"{TITLE_GAP}: Databricks" in text for text in captions)
    assert not any(TITLE_GAP in item.value for item in compact_card_app().caption)


def test_only_the_job_without_a_gap_is_scored(gap_jobs):
    assert queue() == {"plain"}


def test_a_target_job_with_few_matching_skills_is_scored(db, monkeypatch):  # noqa: F811
    import dataclasses
    candidate()
    add("few", company="Few Works", title="ETL Data Analyst", text=jd("few"), days=1)
    add("unclear", company="Unclear Works", title="ServiceNow Developer", text=jd("unclear"), days=1)
    rule_matches("few", "unclear")
    original = repo.evaluate_job_admission
    monkeypatch.setattr(repo, "evaluate_job_admission", lambda *args, **options: dataclasses.replace(
        original(*args, **options), admission_decision="exclude", critical_skill_gaps=[]))
    assert queue() == {"few"}


def test_the_description_queue_still_leaves_them_out(gap_jobs):
    kept = repo.apply_admission_gate(jobs=[dict(row, application_status="new", candidate_assessment_id=None)
                                           for row in snapshot()], resume_hash=RESUME)
    assert {job["record_key"] for job in kept} == {"plain"}


@pytest.mark.parametrize("title, value, expected, label", [
    ("Principal Data Engineer", 95, 74, "skip"), ("Databricks Data Engineer", 60, 60, "skip"),
    ("Senior/Staff Analytics Engineer", 88, 74, "skip"), ("Senior Data Engineer", 95, 95, "apply")])
def test_the_score_stays_low_and_names_the_reason(title, value, expected, label):
    analysis = matcher.fit_score_to_job_match_analysis(matcher.FitScore(fit_score=value))
    job = {"record_key": "job", "title": title, "description": JD}
    match = matcher.build_resume_job_match(make_profile(), job, "fixture", analysis, 200, True)
    assert (match.overall_score, match.recommendation) == (expected, label)
    gaps = evaluate_job_admission(job, make_profile()).critical_skill_gaps
    assert any(risk.startswith(TITLE_GAP) for risk in match.analysis.risk_factors) == bool(gaps) == (label == "skip")
