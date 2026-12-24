"""One pair of cut-offs gives every label: APPLY from 85, REVIEW from 75, SKIP below (P18, first step).

Saved assessments keep the label they were saved with. Every reader calculates today's label from the
saved score, and it can only be lower than the saved one.
"""
import json
from pathlib import Path
import re

import duckdb
import pytest

from src import actionability, candidate_assessments, database, score_jobs_ai
from src.ai import resume_matcher as matcher
from src.repositories import recommendation_repository as repo
from src.residency_eligibility import effective_recommendation
from src.test_candidate_assessments import JD, score
from src.test_duplicate_jobs import (  # noqa: F401 (fixtures)
    RESUME, act, add, candidate, cards, db, isolated_db, jd, rule_matches, snapshot)
from src.test_resume_matcher_validation import make_profile
from src.ui import job_search, jobs_snapshot
from src.ui import job_visibility as visibility

ROOT = Path(__file__).resolve().parents[1]
UNKNOWN_FACT = "Needs confirmation (UNKNOWN personal eligibility): citizenship; no explicit candidate fact supplied."
LIMITS = ((0, "skip"), (49, "skip"), (50, "skip"), (74, "skip"), (75, "review"), (84, "review"), (85, "apply"), (100, "apply"))
# saved label, score, label shown now
SAVED = (("apply", 78, "review"), ("review", 68, "skip"), ("review", 90, "review"), ("skip", 90, "skip"),
         ("apply", 92, "apply"), ("skip", 40, "skip"), ("apply", 84, "review"), ("apply", 85, "apply"),
         ("review", 75, "review"), ("review", 74, "skip"))


def saved_score(key, label, value, **changes):
    return dict(score(key, RESUME, value), recommendation=label, **changes)


def save(who, key, label, value, **changes):
    with database.get_connection() as connection:
        candidate_assessments.append_assessment(
            connection, who, candidate_assessments.scoring_identity(connection, key), saved_score(key, label, value, **changes))


@pytest.fixture
def saved_jobs(db):  # noqa: F811
    """One job per row of SAVED, scored under the old cut-offs. Returns {record key: label now}."""
    who = candidate()
    expected = {}
    for number, (label, value, now) in enumerate(SAVED):
        key = f"{label}-{value}"
        add(key, company=f"Company{number} Works", title="Senior Data Engineer", text=jd(key), days=number + 1)
        expected[key] = now
    rule_matches(*expected)
    for label, value, _ in SAVED:
        save(who, f"{label}-{value}", label, value)
    return expected


# --- The cut-offs ---------------------------------------------------------------------------

@pytest.mark.parametrize("value, label", LIMITS)
def test_a_new_score_gets_its_label_from_the_cut_offs(value, label):
    analysis = matcher.fit_score_to_job_match_analysis(matcher.FitScore(fit_score=value))
    assert analysis.recommendation == label
    match = matcher.build_resume_job_match(make_profile(), {"record_key": "job", "description": JD}, "fixture", analysis, 200, True)
    assert (match.overall_score, match.recommendation) == (value, label)
    plain = analysis.model_copy(update={"overall_score": None, "recommendation": None})
    assert matcher.determine_recommendation(value, plain, True) == label


@pytest.mark.parametrize("value, label", LIMITS)
def test_the_one_function(value, label):
    from src.score_labels import current_label, label_for_score
    assert label_for_score(value) == label
    assert current_label(value, "apply") == label       # lowered to the cut-offs
    assert current_label(value, "skip") == "skip"       # never raised
    assert current_label(value, "review") == ("skip" if value < 75 else "review")
    assert current_label(value, None) is None


def test_the_checks_accept_a_skip_at_60_and_refuse_an_apply_at_78():
    def build(value, label):
        analysis = matcher.fit_score_to_job_match_analysis(matcher.FitScore(fit_score=value)).model_copy(
            update={"recommendation": label})
        return matcher.build_resume_job_match(make_profile(), {"record_key": "job", "description": JD}, "fixture", analysis, 200, True)
    assert build(60, "skip").recommendation == "skip"
    for value, label in ((78, "apply"), (60, "review")):
        with pytest.raises(matcher.ResumeMatcherError, match="internally inconsistent"):
            build(value, label)


@pytest.mark.parametrize("sponsorship, label", ((None, "review"), (True, "skip")))
def test_unknown_eligibility_stays_review_and_a_confirmed_mismatch_is_skip(sponsorship, label):
    clause = "Candidates must be authorized to work in the United States without visa sponsorship"
    profile = make_profile()
    profile = profile.model_copy(update={"personal_eligibility": profile.personal_eligibility.model_copy(
        update={"requires_sponsorship": sponsorship})})
    analysis = matcher.fit_score_to_job_match_analysis(matcher.FitScore(fit_score=40)).model_copy(
        update={"hard_requirements_missing": [clause]})
    match = matcher.build_resume_job_match(
        profile, {"record_key": "job", "description": f"{JD} {clause}."}, "fixture", analysis, 200, True)
    assert match.recommendation == label
    from src.score_labels import current_label
    assert current_label(match.overall_score, match.recommendation, match.analysis.risk_factors) == label


def test_a_saved_unknown_eligibility_at_the_old_floor_stays_review(db):  # noqa: F811
    who = candidate()
    for key, risks in (("unknown", [UNKNOWN_FACT]), ("weak", [])):
        add(key, company=f"{key} Works", text=jd(key))
        save(who, key, "review", 50, risk_factors=json.dumps(risks))
    assert {row["record_key"]: row["recommendation"] for row in snapshot()} == {"unknown": "review", "weak": "skip"}


# --- Saved scores ---------------------------------------------------------------------------

def test_every_reader_shows_the_same_label_and_saves_nothing(saved_jobs):
    def stored():
        with database.get_connection() as connection:
            return connection.execute("SELECT * FROM candidate_assessments ORDER BY assessment_id").fetchall()
    before = stored()
    rows = {row["record_key"]: row for row in snapshot()}
    assert {key: row["recommendation"] for key, row in rows.items()} == saved_jobs
    assert {key: effective_recommendation(card) for key, card in cards().items()} == saved_jobs          # list, filter
    found = {job["record_key"]: job["recommendation"]
             for job in job_search.search_jobs(list(cards().values()), "senior data engineer")}
    assert found == saved_jobs
    assert {row["record_key"]: row["recommendation"] for row in repo.load_recommendations(RESUME)} == saved_jobs
    priority = {"apply": "High", "review": "Medium", "skip": "Low"}
    assert {key: row["fit_priority_label"] for key, row in rows.items()} == {
        key: priority[label] for key, label in saved_jobs.items()}
    queued = [dict(record_key=key) for key in saved_jobs]
    with database.get_connection() as connection:
        candidate_assessments.overlay_saved_scores(connection, RESUME, queued)                             # search queue
    assert {job["record_key"]: job["recommendation"] for job in queued} == saved_jobs
    assert {key for key, row in rows.items() if actionability.is_fit_recommended(row)} == {               # activity checks
        key for key, label in saved_jobs.items() if label != "skip"}
    assert stored() == before


def test_a_skip_is_in_low_fit_and_nowhere_recommended(saved_jobs):
    shown = list(cards().values())
    low = {job["record_key"] for job in visibility.filter_jobs_by_review_filter(shown, visibility.REVIEW_FILTER_LOW_FIT)}
    skips = {key for key, label in saved_jobs.items() if label == "skip"}
    assert low == skips and {job["record_key"] for job in shown if job["job_review_bucket"] == "low_fit"} == skips
    assert visibility.count_job_review_buckets(shown)["low_fit"] == len(skips)
    everything = visibility.filter_jobs_by_review_filter(shown, visibility.REVIEW_FILTER_ALL)
    assert skips <= {job["record_key"] for job in job_search.search_jobs(everything, "senior data engineer")}
    assert {job.get("application_status") for job in shown} == {"new"}


@pytest.mark.parametrize("confidence", ("high", "medium", "low"))
@pytest.mark.parametrize("value", (0, 49, 50, 60, 74, 90))
def test_a_skip_at_any_score_and_confidence_is_low_fit(value, confidence):
    job = dict(title="Senior Data Engineer", application_status="new", ai_score=value, recommendation="skip",
               confidence=confidence, has_current_complete_ai_assessment=True)
    assert visibility.classify_job_fit_bucket(job) == visibility.REVIEW_BUCKET_LOW_FIT


def test_applied_and_removed_jobs_keep_their_status_and_list(db):  # noqa: F811
    who = candidate()
    for status in ("applied", "removed"):
        add(status, company=f"{status} Works", text=jd(status))
        save(who, status, "review", 60)
        act(status, status)
    shown = cards()
    assert {key: (card["application_status"], card["job_review_bucket"]) for key, card in shown.items()} == {
        "applied": ("applied", "recommended"), "removed": ("removed", "recommended")}
    assert {card["recommendation"] for card in shown.values()} == {"skip"}


def test_a_cached_legacy_score_shows_the_new_label(db):  # noqa: F811
    score_jobs_ai.initialize_ai_tables()
    add("job", text=JD, days=400)
    row = saved_score("job", "apply", 78)
    with database.get_connection() as connection:
        connection.execute(f"INSERT INTO resume_job_scores ({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))
    assert score_jobs_ai.load_cached_job_score(RESUME, "job", row["model_name"])["recommendation"] == "review"


# --- Saved page results -----------------------------------------------------------------------

def test_kept_page_results_never_hold_a_label_of_other_cut_offs(saved_jobs, monkeypatch):
    from src import score_labels
    state, loads = {}, []

    def load(**options):
        loads.append(1)
        return repo.load_all_jobs(**options, for_session_snapshot=True)

    def labels():
        with database.database_kept_open():
            return {job["record_key"]: job["recommendation"] for job in jobs_snapshot.jobs_snapshot(state, RESUME, load)}
    with monkeypatch.context() as before:                           # the application before the update
        before.setattr(score_labels, "APPLY_MIN_SCORE", 75)
        before.setattr(score_labels, "REVIEW_MIN_SCORE", 50)
        assert labels()["apply-78"] == "apply" and labels()["review-68"] == "review" and len(loads) == 1
    # Updated while the page is open.
    assert labels() == saved_jobs and labels() == saved_jobs and len(loads) == 2
    # A page opened by the application as it was before this change recorded no cut-offs.
    del state["jobs_label_cutoffs"]
    state["jobs_snapshot"] = [dict(job, recommendation="apply") for job in state["jobs_snapshot"]]
    assert labels() == saved_jobs and len(loads) == 3


# --- Run report and dbt -------------------------------------------------------------------------

def test_the_run_report_counts_the_lists_with_the_new_labels(saved_jobs):
    from types import SimpleNamespace
    from src.workflow_diagnostics import observe_cohort
    events = []
    run = SimpleNamespace(scored_keys=set(saved_jobs), event=lambda name, **detail: events.append(detail["metrics"]))
    observe_cohort(run, snapshot(), None)
    assert events[0]["cohort_low_fit"] == sum(label == "skip" for label in saved_jobs.values())
    assert events[0]["cohort_recommended"] == sum(label == "apply" for label in saved_jobs.values())


def test_dbt_uses_the_same_cut_offs():
    import yaml
    from src import score_labels
    settings = yaml.safe_load((ROOT / "job_intelligence_dbt/dbt_project.yml").read_text())["vars"]
    assert (settings["apply_min_score"], settings["review_min_score"]) == (score_labels.APPLY_MIN_SCORE, score_labels.REVIEW_MIN_SCORE)
    assert settings["old_review_floor"] == score_labels.OLD_REVIEW_FLOOR
    assert settings["unknown_eligibility"] == score_labels.UNKNOWN_ELIGIBILITY


def test_dbt_gives_the_same_label_as_python():
    """The macro itself, rendered with the project's own variables and run in DuckDB."""
    import jinja2
    import yaml
    from src.score_labels import current_label
    settings = yaml.safe_load((ROOT / "job_intelligence_dbt/dbt_project.yml").read_text())["vars"]
    template = jinja2.Environment().from_string(
        (ROOT / "job_intelligence_dbt/macros/current_recommendation.sql").read_text()
        + "{{ current_recommendation('score', 'saved', 'risks') }}", globals={"var": settings.__getitem__})
    connection = duckdb.connect()
    for value in range(101):
        for label in ("apply", "review", "skip", None):
            for risks in ("[]", None, json.dumps([UNKNOWN_FACT])):
                found = connection.execute(f"SELECT {template.render()} FROM (SELECT ?::INTEGER AS score, "
                                           "?::VARCHAR AS saved, ?::VARCHAR AS risks)", [value, label, risks]).fetchone()[0]
                assert found == current_label(value, label, risks), (value, label, risks)


def test_no_other_place_repeats_a_cut_off():
    """The label's numbers live in src/score_labels.py only."""
    number = re.compile(r"(?:score|fit)\w*\s*(?:<|>|<=|>=)\s*(?:50|60|75|85)\b")
    found = [f"{path.relative_to(ROOT)}: {line.strip()}"
             for path in (ROOT / "src/ai/resume_matcher.py", ROOT / "src/ui/job_visibility.py", ROOT / "streamlit_app.py",
                          ROOT / "src/actionability.py", ROOT / "scripts/audit_false_language_caps.py")
             for line in path.read_text().splitlines() if number.search(line)]
    assert found == []
