"""A score made from another job's description is history once that description is emptied."""

from datetime import datetime, timedelta, timezone

import pytest

from src import candidate_assessments as assessments
from src import database, job_groups
from src.repositories import recommendation_repository as repo
from src.test_candidate_assessments import score
from src.test_duplicate_jobs import (  # noqa: F401 (fixtures)
    RESUME, add, candidate, cards, db, isolated_db, jd, jobs_app, rule_matches, save_score, scoring_keys, snapshot,
)

WRONG = "https://job-boards.greenhouse.io/juniper/jobs/1000001"
OLD_SCORE = 88                 # no other number on the card is 88
RIGHT = "https://job-boards.greenhouse.io/junipervale/jobs/2000002"


def execute(sql, *values):
    with database.get_connection() as connection:
        return connection.execute(sql, list(values)).fetchall()


def searched(key, link, status="enriched", when=None):
    """What a search saves: it replaces everything the record's earlier attempt said."""
    from src.enrich_jobs import initialize_enrichment_tables
    initialize_enrichment_tables()
    execute("""INSERT OR REPLACE INTO job_enrichment_attempts (record_key, source, requested_url, final_url, status,
                   description_word_count, attempt_count, last_attempted_at, official_url_status)
               VALUES (?, 'linkedin', ?, ?, ?, 260, 1, ?, ?)""",
            key, link or "https://linkedin.example/jobs", link, status, when or datetime.now(timezone.utc),
            "MATCHED_UNVERIFIED" if link else "NOT_FOUND")


def emptied(key):
    """The clean-up: the wrong link and the description it brought are gone, as if never searched."""
    execute("""UPDATE job_enrichment_attempts SET status = '', requested_url = '', final_url = NULL, attempt_count = 0,
                   description_word_count = 0, official_url_status = NULL, last_attempted_at = NULL
               WHERE record_key = ?""", key)
    execute("UPDATE raw_jobs SET description = NULL, description_updated_at = now() WHERE record_key = ?", key)


def described(key, text):
    execute("UPDATE raw_jobs SET description = ?, description_updated_at = now() WHERE record_key = ?", text, key)


def stored():
    return execute("SELECT * FROM candidate_assessments ORDER BY ALL")


def wrongly_scored(key="job", **fields):
    add(key, text=jd("another job"), **fields)
    rule_matches(key)
    who = candidate()
    with database.get_connection() as connection:       # under the alert's own identity, as the real ones were
        assessments.append_assessment(connection, who, assessments.scoring_identity(connection, key),
                                      score(key, RESUME, OLD_SCORE))
    searched(key, WRONG)
    assert snapshot()[0]["ai_score"] == OLD_SCORE and scoring_keys() == set()
    return who


def test_no_score_until_the_right_description_then_scored_once(db):
    who = wrongly_scored()
    history = stored()
    emptied("job")
    (card,) = cards().values()
    assert card.get("ai_score") is None and card.get("recommendation") is None
    assert not card["has_current_complete_ai_assessment"] and scoring_keys() == set()
    # The next search replaces the emptied attempt, first without and then with a description.
    searched("job", None, "no_description")
    assert snapshot()[0].get("ai_score") is None and scoring_keys() == set()
    searched("job", RIGHT)
    described("job", jd("the right job"))
    assert scoring_keys() == {"job"} and snapshot()[0].get("ai_score") is None
    with assessments.scoring_claim(RESUME, {"record_key": "job"}) as acquired:
        assert acquired
        with database.get_connection() as connection:
            assert assessments.persist_score(connection, RESUME, dict(
                score("job", RESUME, 61), scored_at=datetime.now(timezone.utc).isoformat()))[1]
    assert scoring_keys() == set() and snapshot()[0]["ai_score"] == 61
    with assessments.scoring_claim(RESUME, {"record_key": "job"}) as acquired:
        assert not acquired
    assert len(stored()) == 2 and set(history) < set(stored())
    assert who


def test_the_enrichment_run_also_keeps_it_before_it_replaces_the_attempt(db):
    """A run started from the command line never loads the Jobs page first."""
    from src.enrich_jobs import load_jobs_to_enrich
    wrongly_scored()
    emptied("job")
    load_jobs_to_enrich(5, 80, None, True, False, resume_hash=RESUME)
    searched("job", RIGHT)
    described("job", jd("the right job"))
    assert scoring_keys() == {"job"}


def test_the_old_score_does_not_order_the_job(db):
    from src.enrich_jobs import load_jobs_to_enrich
    wrongly_scored(days=0)
    add("plain", "Alder & Flint", days=0)       # listed first when neither has a score
    execute("UPDATE raw_jobs SET discovered_at = discovered_at + INTERVAL 1 HOUR WHERE record_key = 'plain'")
    assert list(cards()) == ["job", "plain"]
    emptied("job")
    assert list(cards()) == ["plain", "job"]
    waiting = {job["record_key"]: job for job in load_jobs_to_enrich(5, 80, None, True, False, resume_hash=RESUME)}
    assert set(waiting) == {"job", "plain"} and {job.get("ai_score") for job in waiting.values()} == {None}


def test_repeats_of_the_same_source_posting_do_not_keep_showing_it(db):
    who = wrongly_scored()
    add("repeat", days=2)
    execute("UPDATE raw_jobs SET source_job_id = 'job', apply_url = 'https://linkedin.example/jobs/job' WHERE record_key = 'repeat'")
    assert {row.get("ai_score") for row in snapshot()} == {OLD_SCORE}
    emptied("job")
    assert {row.get("ai_score") for row in snapshot()} == {None}
    assert who and len(stored()) == 1


def changed_text():
    described("job", jd("another job") + " Hybrid.")


def replaced_text():
    described("job", jd("a longer official text"))


def new_alert_and_copy():
    add("copy", text=jd("another job"), days=0)
    rule_matches("job", "copy")


def undone_paste():
    """My own text was removed again: nothing says that it was another job's."""
    described("job", None)


def failed_search():
    searched("job", None, "no_description")


def emptied_before_the_score():
    emptied("job")
    execute("UPDATE raw_jobs SET description_updated_at = TIMESTAMPTZ '2020-01-01' WHERE record_key = 'job'")


def text_still_there():
    emptied("job")
    described("job", jd("another job"))


@pytest.mark.parametrize("change", [changed_text, replaced_text, new_alert_and_copy, undone_paste, failed_search,
                                    emptied_before_the_score, text_still_there])
def test_anything_else_keeps_the_score(db, change):
    wrongly_scored()
    pointers = execute("SELECT * FROM candidate_active_assessments")
    change()
    assert scoring_keys() == set()
    assert {row["record_key"]: row.get("ai_score") for row in snapshot()}["job"] == OLD_SCORE
    assert execute("SELECT * FROM candidate_active_assessments") == pointers and len(stored()) == 1


def test_only_the_emptied_job_loses_its_score_and_a_second_look_changes_nothing(db):
    wrongly_scored()
    add("other", "Alder & Flint", text=jd("third"))
    with database.get_connection() as connection:
        (who,), = connection.execute("SELECT candidate_id FROM candidates").fetchall()
    save_score(who, "other")
    emptied("job")
    history = stored()
    assert {row["record_key"]: row.get("ai_score") for row in snapshot()} == {"job": None, "other": 95}
    pointers = execute("SELECT * FROM candidate_active_assessments")
    revision = execute("SELECT revision FROM candidates")
    job_groups.refresh(now=datetime.now(timezone.utc) + timedelta(seconds=1))
    assert execute("SELECT * FROM candidate_active_assessments") == pointers
    assert execute("SELECT revision FROM candidates") == revision and stored() == history


def test_the_card_shows_no_score(db, jobs_app):  # noqa: F811
    def shown():
        app = jobs_app()
        assert not app.exception
        badges = [text for item in app.get("html") if "<span" in (text := str(item.proto.body))]
        return (any(str(OLD_SCORE) in text for text in badges), any("Unscored" in text for text in badges),
                any(button.key == "rescore-job" for button in app.button))
    wrongly_scored()
    assert shown() == (True, False, True)
    emptied("job")
    assert shown() == (False, True, False)
