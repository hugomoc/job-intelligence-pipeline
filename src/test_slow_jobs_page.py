"""The Jobs page reads each thing once, and everything it keeps is read again after a change."""

import subprocess
import sys

import pytest

from src import closed_jobs, database, description_attachment, enrich_jobs, job_groups
from src.repositories import recommendation_repository as repo
from src.test_duplicate_jobs import (  # noqa: F401 (fixtures)
    RESUME, act, add, candidate, db, isolated_db, jd, jobs_app, rule_matches, save_score, scoring_keys, snapshot)
from src.test_p5b_duplicate_identity import seed_resume_profile


@pytest.fixture
def jobs(db):  # noqa: F811
    add("described", text=jd("described"), days=3)
    add("copy", text=jd("described"), source="builtin", days=2)
    add("waiting", title="Analytics Engineer", company="Alder & Flint", days=4)
    add("other", title="Data Analyst", company="Northwind", text=jd("other"), days=5)
    rule_matches("described", "copy", "waiting", "other")
    return candidate()


def everything():
    """What the page's tabs read: rows with their labels and order, counts, queue, repeats, closed."""
    rows = snapshot()
    with database.get_connection() as connection:
        shared = dict(sorted(repo.automatic_statuses(connection).items())), closed_jobs.states(connection), job_groups.repeats(connection)
    queue = [job["record_key"] for job in enrich_jobs.load_jobs_to_enrich(
        minimum_words=80, limit=50, source=None, retry_failed=True, force=False, resume_hash=RESUME)]
    return rows, [card["record_key"] for card in repo.prepare_job_display(rows)], sorted(scoring_keys()), queue, shared


def kept_page():
    with database.database_kept_open():
        return everything()


# --- The same answer --------------------------------------------------------------------

def test_shared_results_give_the_same_jobs_order_counts_and_labels(jobs):
    act("other", "applied")
    save_score(jobs, "described")
    plain = everything()
    assert len(plain[0]) == 4
    for _ in range(2):
        assert repr(kept_page()) == repr(plain)


def test_dates_read_in_bulk_are_the_same_dates(isolated_db):  # noqa: F811
    query = """
        SELECT number, TIMESTAMPTZ '2026-10-31 12:34:56.789012+00' + number * INTERVAL 37 MINUTE AS autumn,
               TIMESTAMPTZ '2026-03-07 23:59:59.000001+00' + number * INTERVAL 37 MINUTE AS spring,
               CASE WHEN number % 3 = 0 THEN TIMESTAMPTZ '1969-07-20 20:17:40+00' END AS "an ""old"" date", 'x' AS text
        FROM range(?) numbers(number) ORDER BY number % 7, number DESC"""
    for zone in ("America/Los_Angeles", "UTC", "Asia/Kathmandu"):
        with database.get_connection() as connection:
            connection.execute(f"SET TimeZone = '{zone}'")
            cursor = connection.execute(query, [200])
            expected = [column[0] for column in cursor.description], cursor.fetchall()
            for dates in (None, ("autumn", "spring", 'an "old" date')):
                assert repr(database.fetch_rows(connection, query, [200], dates=dates)) == repr(expected)


# --- Each thing once --------------------------------------------------------------------

@pytest.fixture
def opened(monkeypatch):
    times, connect = [], database._connect
    monkeypatch.setattr(database, "_connect", lambda path: times.append(1) or connect(path))
    return times


def test_a_filter_search_or_page_click_does_not_open_the_database(jobs, jobs_app, opened):  # noqa: F811
    app = jobs_app().run()          # the first run may still create an empty table
    opened.clear()
    app.text_input(key="jobs-search").set_value("data engineer").run()
    assert not app.exception
    assert len(opened) == 0


def test_settings_are_parsed_once(monkeypatch):
    import yaml
    from src import config_loader
    parsed, load = [], yaml.safe_load
    monkeypatch.setattr(yaml, "safe_load", lambda text: parsed.append(1) or load(text))
    getattr(config_loader, "_parsed", None) and config_loader._parsed.cache_clear()
    first = config_loader.load_searches()
    first[0].clear()                                    # a caller's own copy
    assert config_loader.load_searches()[0]
    assert len(parsed) == 1


def test_a_job_is_checked_against_the_resume_once(jobs, monkeypatch):
    from src import job_admission
    snapshot()
    checked, check = [], job_admission.signal_present_in_job
    monkeypatch.setattr(job_admission, "signal_present_in_job", lambda *a, **k: checked.append(1) or check(*a, **k))
    snapshot()
    assert not checked


# --- Read again after every change --------------------------------------------------------

def a_run():
    add("new", title="Staff Data Engineer", company="Cedar Labs", text=jd("new"))
    rule_matches("described", "copy", "waiting", "other", "new")


def a_paste():
    text = jd("pasted")
    assert description_attachment.save_attached_description("waiting", text, resume_hash=RESUME)


def a_new_resume():
    from src import candidate_assessments as assessments
    seed_resume_profile("resume-two")
    with database.get_connection() as connection:
        who = connection.execute("SELECT candidate_id FROM candidates").fetchone()[0]
        assessments.associate_resume(connection, who, "resume-two", confirmed=True)


def a_score():
    with database.get_connection() as connection:
        who = connection.execute("SELECT candidate_id FROM candidates").fetchone()[0]
    save_score(who, "other")


@pytest.mark.parametrize("change, seen", [
    (a_run, lambda page: "new" in {row["record_key"] for row in page[0]} and "new" in page[2]),
    (lambda: act("other", "applied"), lambda page: page[4][0]["other"] == "applied" and "other" not in page[2]),
    (lambda: act("other", "removed"), lambda page: page[4][0]["other"] == "removed" and "other" not in page[2]),
    (a_paste, lambda page: "waiting" in page[2]),
    (a_score, lambda page: "other" not in page[2]
        and any(row["record_key"] == "other" and row["ai_score"] is not None for row in page[0])),
], ids=["run", "applied", "removed", "paste", "score"])
def test_kept_results_are_read_again_after(change, seen, jobs):
    before = kept_page()
    assert not seen(before)
    change()
    after = kept_page()
    assert seen(after)
    assert repr(after) == repr(everything())


def test_the_new_resume_is_used_at_once(jobs):
    from src.ui import candidate_identity
    assert candidate_identity.candidates()[0][3] == RESUME
    token = candidate_identity.cache_token(RESUME)
    a_new_resume()
    assert candidate_identity.candidates()[0][3] == "resume-two"
    assert candidate_identity.cache_token(RESUME) != token


def test_another_resume_never_gets_the_saved_check(jobs):
    from src.job_admission import evaluate_job_admission, prepare_resume_admission_signals
    job = {"title": "Senior Data Engineer", "company_name": "Vale", "location": "Remote",
           "description": "Requirements: Snowflake and Python.\n" + jd("resume check")}
    for skills in (["Snowflake", "Python"], ["Excel"], ["Snowflake", "Python"]):
        profile = {"skills": skills, "professional_summary": "Data engineer"}
        prepared = prepare_resume_admission_signals(profile)
        assert evaluate_job_admission(job, profile, prepared_resume=prepared) == evaluate_job_admission(job, profile)


def test_a_write_by_another_program_is_seen(jobs):
    from src.ui import candidate_identity
    assert candidate_identity.candidates()[0][1] == "mira"
    subprocess.run([sys.executable, "-c", "import duckdb, sys; c = duckdb.connect(sys.argv[1]); "
                    "c.execute(\"UPDATE candidates SET first_name = 'vera'\"); c.close()",
                    str(database.DATABASE_PATH)], check=True)
    assert candidate_identity.candidates()[0][1] == "vera"


def test_the_last_run_is_read_again_after_a_run(jobs):
    from src import scoring_run_repository as runs
    assert runs.load_latest_scoring_run(RESUME) is None
    assert runs.load_latest_scoring_run(RESUME) is None
    with database.get_connection() as connection:
        connection.execute("INSERT INTO scoring_runs (run_id, resume_hash, workflow, status, started_at, prompt_version, "
                           "log_json) VALUES ('r', ?, 'backlog', 'completed', now(), 'v', '[\"done\"]')", [RESUME])
    assert runs.load_latest_scoring_run(RESUME).log_lines == ("done",)


@pytest.mark.parametrize("counted_for, reused", [(RESUME, True), ("resume-two", False)])
def test_the_first_count_serves_only_its_own_resume(counted_for, reused):
    from src.ui.daily_workflow_service import ScoringBacklogStatus
    from src.ui.jobs_snapshot import invalidate_data, scoring_snapshot
    state, asked = {}, []

    def count(resume_hash, minimum_rule_score):
        asked.append(resume_hash)
        return ScoringBacklogStatus(resume_hash or counted_for, 0, 0, ())
    scoring_snapshot(state, None, 0, count)
    assert scoring_snapshot(state, RESUME, 0, count).resume_hash == RESUME
    assert asked == ([None] if reused else [None, RESUME])
    invalidate_data(state, "a run")
    asked.clear()
    scoring_snapshot(state, RESUME, 0, count)
    assert asked == [RESUME]


# --- Descriptions already read, kept between starts -----------------------------------------

@pytest.fixture
def readings(isolated_db):  # noqa: F811
    from src import text_results
    kept = {name: (reader.answers, reader.changed) for name, reader in text_results._readers.items()}

    def restart():
        text_results._restored.clear()
        for reader in text_results._readers.values():
            reader.answers, reader.changed = {}, False
    restart()
    yield restart
    for name, reader in text_results._readers.items():
        reader.answers, reader.changed = kept.get(name, ({}, False))


def read_all(text, location="San Diego, CA"):
    from src.description_quality import assess_description_quality
    from src.job_admission import evaluate_job_admission, prepare_resume_admission_signals
    from src.residency_eligibility import Residency, job_residency
    from src.similar_role_history import _described_requisitions
    from src.work_location import read_description
    profile = {"skills": ["Python"], "professional_summary": "Data engineer"}
    job = {"title": "Data Engineer", "company_name": "Vale", "location": location, "description": text}
    return (assess_description_quality(text), read_description(text), job_residency(job, Residency("US", "CA")),
            _described_requisitions(text),
            evaluate_job_admission(job, profile, prepared_resume=prepare_resume_admission_signals(profile)))


TEXT = jd("kept") + "\nJob ID: 48213. Remote within the United States. Snowflake is required. Hybrid work in Austin, TX."


def test_saved_readings_equal_fresh_ones_and_hold_no_description(readings):
    from src import text_results
    fresh = read_all(TEXT)
    text_results.save()
    assert TEXT[:60] not in text_results.results_path().read_text()
    assert text_results.results_path().parent == database.DATABASE_PATH.parent
    readings()
    text_results.restore()
    assert all(reader.answers for reader in text_results._readers.values())
    restored = read_all(TEXT)
    assert restored == fresh and [type(item) for item in restored] == [type(item) for item in fresh]
    assert not any(reader.changed for reader in text_results._readers.values())
    assert read_all(jd("another text")) != fresh


@pytest.mark.parametrize("damage", ["changed rules", "broken file", "missing part"])
def test_readings_of_other_rules_or_a_damaged_file_are_ignored(readings, damage, monkeypatch):
    from src import text_results
    fresh = read_all(TEXT)
    text_results.save()
    path = text_results.results_path()
    if damage == "changed rules":
        monkeypatch.setattr(text_results, "rules_digest", lambda: "other")
    else:
        path.write_text(path.read_text()[:-9] if damage == "broken file" else "{}")
    readings()
    text_results.restore()
    assert not any(reader.answers for reader in text_results._readers.values())
    assert read_all(TEXT) == fresh
