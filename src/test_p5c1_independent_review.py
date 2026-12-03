"""Independent P5c-1 checks: source fallback and eligibility boundaries."""
from urllib.parse import urlencode

import pytest

from src import database
from src.repositories import recommendation_repository as repo
from src.test_p5b_duplicate_identity import (
    GH, GH_ALIAS, OTHER_GH, OTHER_COMPANY, RESUME, isolated_db, seed_record,
)


@pytest.mark.parametrize("source_id,left,right", [
    pytest.param("   ", GH, OTHER_GH, id="blank-source-id"),
    pytest.param(None,
                 "https://recruiting.ultipro.com/acme/JobBoard?jobId=101",
                 "https://recruiting.ultipro.com/other/JobBoard?jobId=101",
                 id="unsupported-shared-platform"),
    pytest.param(None,
                 "https://boards.greenhouse.io.example.com/acme/jobs/101",
                 "https://boards.greenhouse.io.example.com/other/jobs/101",
                 id="lookalike-host"),
    pytest.param(None, "https://employer.example/careers",
                 "https://employer.example/careers", id="generic-careers-url"),
])
def test_source_fallback_cannot_pool_distinct_or_unproven_postings(source_id, left, right):
    first = repo.association_source_identity("linkedin", source_id, left, "first")
    second = repo.association_source_identity("linkedin", source_id, right, "second")
    assert first != second


def test_competing_embedded_destinations_cannot_donate_source_identity():
    ambiguous = "https://alerts.example/click?" + urlencode({
        "url": GH, "destination": OTHER_GH,
    })
    result = repo.association_source_identity("linkedin", None, ambiguous, "ambiguous")
    assert result not in {
        repo.association_source_identity("linkedin", None, GH, "first"),
        repo.association_source_identity("linkedin", None, OTHER_GH, "second"),
    }


def test_specific_source_fallback_preserves_same_board_url_aliases():
    assert repo.association_source_identity("linkedin", None, GH, "first") == (
        repo.association_source_identity("linkedin", None, GH_ALIAS, "second")
    )
    assert repo.association_source_identity("linkedin", None, GH, "first") != (
        repo.association_source_identity("linkedin", None, OTHER_GH, "second")
    )


def test_authoritative_native_id_still_groups_same_source():
    first = repo.association_source_identity("linkedin", "12345", GH, "first")
    same = repo.association_source_identity("linkedin", "12345", GH_ALIAS, "second")
    other = repo.association_source_identity("glassdoor", "12345", GH_ALIAS, "third")
    assert first == same and first != other


def seed_same_source_distinct_tenants(source_id=None):
    seed_record("first")
    seed_record("second", company=OTHER_COMPANY)
    with database.get_connection() as connection:
        connection.executemany(
            "UPDATE raw_jobs SET source_job_id=?, apply_url=? WHERE record_key=?",
            [(source_id, GH, "first"), (source_id, OTHER_GH, "second")],
        )


def test_blank_source_id_cannot_write_removed_to_another_tenant(isolated_db):
    seed_same_source_distinct_tenants("   ")
    repo.update_application_status("first", "removed")
    with database.get_connection() as connection:
        assert dict(connection.execute(
            "SELECT record_key,status FROM application_status"
        ).fetchall()) == {"first": "removed"}
        assert repo.automatic_statuses(connection) == {
            "first": "removed", "second": "new",
        }


def test_screening_selector_cannot_collapse_distinct_raw_ats_tenants(isolated_db):
    seed_same_source_distinct_tenants()
    # Both are otherwise eligible; the only legacy identity collision is the
    # same source and numeric Greenhouse ID on different boards.
    jobs = repo.load_unscreened_job_eligibility_candidates(RESUME, limit=10)
    assert {job["record_key"] for job in jobs} == {"first", "second"}


def test_screening_exclusion_cannot_suppress_other_tenant(isolated_db):
    seed_same_source_distinct_tenants()
    def scoring_keys():
        return {job["record_key"] for job in repo.load_candidate_jobs(
            resume_hash=RESUME, model_name="model-1", limit=10,
            minimum_rule_score=0, reuse_any_model=False,
        )}
    assert scoring_keys() == {"first", "second"}
    # Simulate a retained screening decision whose bare canonical key was
    # stored before tenant scoping. Its original record key is unambiguous.
    legacy_key = "linkedin|greenhouse:101"
    with database.get_connection() as connection:
        connection.execute("""
            INSERT INTO resume_job_eligibility
                (resume_hash, canonical_job_key, record_key, decision, confidence,
                 reason, model_name, prompt_version)
            VALUES (?, ?, 'first', 'exclude', 'high', 'Synthetic exclusion',
                    'model-1', ?)
        """, [RESUME, legacy_key, repo.ELIGIBILITY_PROMPT_VERSION])
    assert scoring_keys() == {"second"}
