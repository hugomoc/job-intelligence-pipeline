"""Copies of one job with the same company and the same full description share one saved score."""

import pytest

from src import candidate_assessments as assessments
from src import database
from src.repositories import recommendation_repository as repo
from src.test_candidate_assessments import score
from src.test_duplicate_jobs import (  # noqa: F401 (fixtures)
    FIXED, OLD, RESUME, add, add_shared, cards, candidate, db, isolated_db, jd, jobs_app, rule_matches, save_score,
    scoring_keys, snapshot, stored_groups,
)

TITLE = "Senior Data Engineer"
COPIES = ("rx1", "rx2", "rx3", "rx4")


def text_for(company, seed="one"):
    return jd(f"{company} {seed}") + f"\n{company} is hiring."


def rxsense():
    """Four Glassdoor alerts for one job, read by the old parser, whose job ID another card also carries."""
    text = text_for("RxSense")
    for key in COPIES:
        add_shared(key, "glassdoor", "10000001", company="RxSense", title=TITLE, location="Boston, MA", text=text)
    add_shared("other card", "glassdoor", "10000001", company="Alder & Flint", title="Tableau Developer")
    rule_matches(*COPIES, "other card")
    groups = stored_groups()
    assert len({groups[key]["job"] for key in COPIES}) == 1 and all(groups[key]["unproven"] for key in COPIES)
    with database.get_connection() as connection:
        assert connection.execute("SELECT count(DISTINCT posting_group) FROM job_groups WHERE record_key LIKE 'rx%'"
                                  ).fetchone() == (4,)


def saved_scores():
    with database.get_connection() as connection:
        return [connection.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall()
                for table in ("candidate_assessments", "candidate_active_assessments")]


def claimed(key):
    details = {}
    with assessments.scoring_claim(RESUME, {"record_key": key}, details=details) as acquired:
        return acquired, details.get("reason")


def waiting():
    return repo.count_unscored_candidate_jobs(RESUME, None, 0)


def test_rxsense_is_counted_once_and_scored_once(db):
    rxsense()
    who = candidate()
    assert waiting() == 1
    (first,) = scoring_keys()
    save_score(who, first)
    before = saved_scores()
    assert scoring_keys() == set() and waiting() == 0
    assert {claimed(key) for key in COPIES} == {(False, "candidate_already_completed")}
    assert saved_scores() == before and len(before[0]) == 1


def test_one_run_scores_only_one_copy_even_from_an_old_list(db):
    """The claim before each request reads what was saved a moment ago, also earlier in the same run."""
    rxsense()
    who, scored = candidate(), []
    for key in COPIES:
        with assessments.scoring_claim(RESUME, {"record_key": key}) as acquired:
            if acquired:
                save_score(who, key)
                scored.append(key)
    assert scored == ["rx1"]


@pytest.mark.parametrize("scored", ["proven", "unproven"])
def test_a_score_serves_a_proven_and_an_unproven_copy_alike(db, scored):
    text = text_for("Juniper Vale")
    add("proven", text=text, found=OLD["glassdoor"])
    add("unproven", "Juniper Vale, Inc.", source="glassdoor", text=text, found=OLD["glassdoor"])
    rule_matches("proven", "unproven")
    groups = stored_groups()
    assert groups["proven"]["job"] == groups["unproven"]["job"] and groups["unproven"]["unproven"]
    save_score(candidate(), scored)
    assert scoring_keys() == set()
    # The card shows the score, whichever copy represents the job.
    (card,) = cards().values()
    assert card["record_key"] == "proven" and card["ai_score"] == 95
    rows = {row["record_key"]: row for row in snapshot()}
    assert {key: row["ai_score_scope"] for key, row in rows.items()} == {
        key: "exact" if key == scored else "same_job" for key in rows}


def test_another_text_keeps_the_rule_of_today(db):
    """An unproven copy's score serves no copy with another text; a proven copy's score serves them all."""
    add("scored", source="glassdoor", text=text_for("Juniper Vale"), found=OLD["glassdoor"])
    add("changed", source="glassdoor", text=text_for("Juniper Vale") + " Hybrid.", found=OLD["glassdoor"])
    add("proven", text=text_for("Juniper Vale", "two"), found=OLD["glassdoor"])
    rule_matches("scored", "changed", "proven")
    assert len({group["job"] for group in stored_groups().values()}) == 1
    who = candidate()
    save_score(who, "scored")
    assert scoring_keys() == {"proven"}
    rows = {row["record_key"]: row for row in snapshot()}
    assert rows["changed"].get("ai_score") is None and rows["proven"].get("ai_score") is None
    save_score(who, "proven")
    assert scoring_keys() == set() and claimed("changed") == (False, "candidate_already_completed")


def test_another_company_name_or_job_with_the_same_text_shares_nothing(db):
    text = text_for("Northwind Health")
    add("scored", "Northwind Health", source="glassdoor", text=text, found=OLD["glassdoor"])
    add("full name", "Northwind Health", text=text, found=OLD["glassdoor"])
    add("short name", "Northwind", text=text, found=OLD["glassdoor"])
    add("elsewhere", "Northwind Health", location="Austin, TX", source="glassdoor", text=text, found=OLD["glassdoor"])
    rule_matches("scored", "full name", "short name", "elsewhere")
    groups = stored_groups()
    assert groups["scored"]["job"] == groups["full name"]["job"] == groups["short name"]["job"]
    assert groups["elsewhere"]["job"] != groups["scored"]["job"]
    save_score(candidate(), "scored")
    assert scoring_keys() == {"short name", "elsewhere"}
    assert claimed("full name")[0] is False and claimed("short name")[0] and claimed("elsewhere")[0]


def test_copies_scored_before_keep_their_own_scores_and_the_newest_serves_the_others(db):
    rxsense()
    who = candidate()
    with database.get_connection() as connection:
        for key, value, day in (("rx1", 60, "2026-12-22"), ("rx2", 80, "2026-12-23")):
            assessments.append_assessment(
                connection, who, assessments.scoring_identity(connection, key),
                dict(score(key, RESUME, value), scored_at=f"{day}T10:00:00+00:00"), manual=True)
    before = saved_scores()
    rows = {row["record_key"]: row.get("ai_score") for row in snapshot()}
    assert {key: rows[key] for key in COPIES} == {"rx1": 60, "rx2": 80, "rx3": 80, "rx4": 80}
    assert scoring_keys() == set() and saved_scores() == before


def test_a_score_ends_its_sharing_when_the_copy_gets_another_text(db):
    rxsense()
    save_score(candidate(), "rx1")
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = 'rx3'", [text_for("RxSense", "two")])
    assert scoring_keys() == {"rx3"}


def test_the_card_says_that_the_score_came_from_another_copy(db, jobs_app):  # noqa: F811
    text = text_for("Juniper Vale")
    add("proven", text=text, found=OLD["glassdoor"])
    add("unproven", source="glassdoor", text=text, found=OLD["glassdoor"])
    rule_matches("proven", "unproven")
    save_score(candidate(), "unproven")
    app = jobs_app()
    assert any("AI score reused from another copy of this job." in item.value for item in app.caption)
