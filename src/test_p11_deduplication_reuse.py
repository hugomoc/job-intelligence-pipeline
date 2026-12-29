"""P11 deduplication and assessment reuse: offline regressions with synthetic fixtures.

Approved identity policy (revision 3): observations share a posting group when their own
independently identity-validated ATS postings have the same provider, tenant (including
region) and requisition ID, with no conflicting scope on their source posting. A trusted
FOUND_VERIFIED observation is one way to establish that scope; a MATCHED_UNVERIFIED one is
another. Sharing never grants verification, ownership, activity checks or an official link.
Other tenants/regions/requisitions, untrusted metadata, contested source keys and label
(employer/title/location/description) agreement never establish identity.

Revision 3.1: a matched observation whose stored employer or geography contradicts another
observation of the same scope is withheld from sharing it (posting_association.
withheld_matched_observations); agreement never creates a group.

Revision 3.2: a withheld observation, or a contradictory unresolved repeat, of a source posting
(native ID) that still shares the scope through an agreeing observation becomes record-local, so it
cannot rejoin through the shared source key (posting_association.excluded_observations).

Tests marked "fail-first" fail on the P11 baseline (abe56c5); the others are guards that
pass on both and pin behavior P11 must not change.
"""

import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import urlsplit

import pytest

from src import candidate_assessments as assessments, database, enrich_jobs
from src import employer_ownership_registry as registry
from src.ai.job_eligibility import ELIGIBILITY_PROMPT_VERSION, JobEligibilityAnalysis, JobEligibilityDecision
from src.enrichment.job_description import extract_job_description_from_html
from src.enrichment.job_identity import validate_job_identity
from src.enrichment.official_job_resolver import OfficialJobResolutionResult
from src.posting_association import scoped_posting_key
from src.repositories import recommendation_repository as repo
from src.test_p5b_duplicate_identity import (  # noqa: F401  (fixtures)
    BOARD, COMPANY, DESCRIPTION, GH, GH_ALIAS, NOW, OTHER_BOARD, OTHER_COMPANY, OTHER_GH, OTHER_REQ, RESUME, TITLE,
    admit_board, alias_pair, cards, effective_actions, isolated_db, physical_jobs, save_legacy_score, save_proven,
    seed_record, store_assessment, stored_actions,
)
from src.verified_posting_identity import verified_posting_key_from_url

EU_GH = "https://job-boards.eu.greenhouse.io/junipervale/jobs/101"


def save_matched(key, url, *, source="bebee", source_id=None, company=COMPANY, seed=True,
                 location=None, posting_company=None, posting_location="Remote"):
    """Persist a MATCHED_UNVERIFIED resolution through the production save path.

    ``location``: the alert's location (stored on the record when given; "Remote" otherwise).
    ``posting_company`` / ``posting_location``: what the fetched ATS posting reports.
    """
    if seed:
        seed_record(key, source=source, source_id=source_id, company=company)
    if location is not None:
        with database.get_connection() as connection:
            connection.execute("UPDATE raw_jobs SET location = ? WHERE record_key = ?", [location, key])
    document = {"@type": "JobPosting", "title": TITLE, "hiringOrganization": {"name": posting_company or company},
                "jobLocation": {"name": posting_location}, "description": DESCRIPTION, "url": url,
                "identifier": {"value": urlsplit(url).path.rsplit("/", 1)[1]}}
    html = '<script type="application/ld+json">' + json.dumps(document) + "</script>"
    fetched = extract_job_description_from_html(url, url, 200, html)
    identity = validate_job_identity(
        original_title=TITLE, original_company=company, original_location=location or "Remote",
        resolved_title=fetched.resolved_title, resolved_company=fetched.resolved_company,
        resolved_location=fetched.resolved_location,
    )
    resolution = OfficialJobResolutionResult(
        status="MATCHED_UNVERIFIED", official_job_url=None, official_url_source="greenhouse",
        official_url_resolved_at=NOW, official_url_confidence=identity.confidence,
        official_url_validation_reason=identity.reason, resolved_title=fetched.resolved_title,
        resolved_company=fetched.resolved_company, resolved_location=fetched.resolved_location,
        description_result=fetched, identity_validation=identity,
    )
    job = {"record_key": key, "source": source, "title": TITLE, "company_name": company,
           "location": location or "Remote", "apply_url": f"https://{source}.example/jobs/{key}"}
    enrich_jobs.save_enrichment_attempt(job, fetched, status="enriched", identity_validation=identity,
                                        official_resolution=resolution)


def groups():
    with database.get_connection() as connection:
        repo._register_posting_associations(connection)
        repo._register_effective_application_status(connection)
        return dict(connection.execute(
            "SELECT record_key, application_status_group FROM effective_application_status").fetchall())


def conflicts():
    with database.get_connection() as connection:
        repo._register_posting_associations(connection)
        repo._register_effective_application_status(connection)
        return dict(connection.execute(
            "SELECT record_key, application_status_conflict FROM effective_application_status").fetchall())


def scoring_queue():
    return [job["record_key"] for job in repo.load_candidate_jobs(
        resume_hash=RESUME, model_name="model-1", limit=10, minimum_rule_score=0, reuse_any_model=False)]


def screening_queue():
    return [job for job in repo.load_unscreened_job_eligibility_candidates(RESUME, 10)]


def save_screening(job, *, resume=RESUME, prompt=ELIGIBILITY_PROMPT_VERSION, decision="eligible"):
    repo.save_job_eligibility_decision(JobEligibilityDecision(
        canonical_job_key=job["canonical_job_key"], record_key=job["record_key"], resume_hash=resume,
        model_name="model-1", prompt_version=prompt, exact_posting_key=job["exact_posting_key"],
        analysis=JobEligibilityAnalysis(decision=decision, confidence="high", reason="synthetic"),
    ))


def registry_rows():
    with database.get_connection() as connection:
        return (connection.execute(f"SELECT * FROM {registry.TABLE} ORDER BY entry_id").fetchall(),
                connection.execute(f"SELECT * FROM {registry.ALIAS_TABLE} ORDER BY alias_id").fetchall())


@pytest.fixture
def anchored(isolated_db):
    """A trusted verified LinkedIn posting and a later BeBee matched copy of it."""
    save_proven("verified", GH, admit_board(BOARD, COMPANY))
    save_matched("copy", GH)


# ---------------------------------------------------------------- identity
def test_repeated_alerts_of_one_source_posting_share_one_group_status_and_card(isolated_db):
    for key in ("alert-1", "alert-2", "alert-3"):
        seed_record(key, source_id="4490001")
    repo.update_application_status("alert-2", "removed")
    assert len(set(groups().values())) == 1
    assert effective_actions() == dict.fromkeys(("alert-1", "alert-2", "alert-3"), "removed")
    assert stored_actions() == {"alert-2": "removed"}           # history is not rewritten
    assert len(cards()) == 1


def test_confirmed_cross_source_verified_copies_share_group_status_and_card(alias_pair):
    repo.update_application_status("alias", "applied")
    assert groups()["first"] == groups()["alias"]
    assert effective_actions() == {"first": "applied", "alias": "applied"}
    assert len(cards()) == 1


def test_different_requisitions_with_identical_titles_stay_independent(isolated_db):
    entry = admit_board(BOARD, COMPANY)
    save_proven("req-101", GH, entry)
    save_proven("req-202", OTHER_REQ, entry, source="wellfound")
    repo.update_application_status("req-101", "applied")
    assert groups()["req-101"] != groups()["req-202"]
    assert effective_actions() == {"req-101": "applied", "req-202": "new"}
    assert len(cards()) == 2


@pytest.mark.parametrize("url", [OTHER_GH, EU_GH], ids=["other-employer-tenant", "other-region"])
def test_equal_ats_posting_id_under_another_tenant_or_region_never_anchors(isolated_db, url):
    save_proven("verified", GH, admit_board(BOARD, COMPANY))
    save_matched("elsewhere", url)
    repo.update_application_status("verified", "removed")
    assert groups()["verified"] != groups()["elsewhere"]
    assert effective_actions()["elsewhere"] == "new"


def test_fail_first_matched_copy_of_trusted_verified_posting_joins_its_group(anchored):
    before = registry_rows()
    repo.update_application_status("verified", "applied")
    jobs = physical_jobs()
    assert groups()["copy"] == groups()["verified"]
    assert effective_actions() == {"verified": "applied", "copy": "applied"}
    assert jobs["copy"]["application_status_scope"] == "verified_posting"
    assert cards() == {"verified"}                               # one card, the verified observation
    # Never verification, ownership or an official link for the matched copy.
    assert (jobs["copy"]["official_url_status"], jobs["copy"]["official_job_url"],
            jobs["copy"]["verified_posting_key"]) == ("MATCHED_UNVERIFIED", None, None)
    assert registry_rows() == before and stored_actions() == {"verified": "applied"}


def test_fail_first_r3_matched_copies_of_one_requisition_share_it_without_a_verified_anchor(isolated_db):
    """Policy superseded in revision 3: matched-only copies used to stay separate."""
    save_matched("copy-a", GH)
    save_matched("copy-b", GH_ALIAS, source="remotehunter")
    repo.update_application_status("copy-a", "removed")
    assert groups()["copy-a"] == groups()["copy-b"]
    assert effective_actions()["copy-b"] == "removed"
    assert stored_actions() == {"copy-a": "removed"} and len(cards()) == 1


def test_untrusted_verified_metadata_is_not_an_anchor(isolated_db):
    save_proven("verified", GH, admit_board(BOARD, COMPANY))
    save_matched("copy", GH)
    with database.get_connection() as connection:
        connection.execute("UPDATE job_enrichment_attempts SET verified_posting_key_trust = NULL "
                           "WHERE record_key = 'verified'")
    repo.update_application_status("verified", "removed")
    assert groups()["verified"] != groups()["copy"]
    assert effective_actions()["copy"] == "new"


def test_fail_first_contested_source_posting_isolates_an_otherwise_anchored_copy(isolated_db):
    """One BeBee ID now carries two different postings' evidence: no sharing for either."""
    save_proven("verified", GH, admit_board(BOARD, COMPANY))
    save_proven("other-employer", OTHER_GH, admit_board(OTHER_BOARD, OTHER_COMPANY),
                source="bebee", source_id="777")
    save_matched("copy", GH, source_id="777")                    # same BeBee posting ID, other scope
    repo.update_application_status("verified", "applied")
    jobs = physical_jobs()
    assert jobs["copy"]["conflicting_posting_identity"] is True
    assert effective_actions()["copy"] == "new"
    assert repo.trusted_display_posting_key(jobs["copy"]) is None


def test_employer_and_title_agreement_alone_never_establish_identity(isolated_db):
    seed_record("label-a", source="lensa", source_id=None)
    seed_record("label-b", source="ziprecruiter", source_id=None)
    repo.update_application_status("label-a", "removed")
    assert groups()["label-a"] != groups()["label-b"]
    assert effective_actions()["label-b"] == "new"


def test_reposted_vacancy_with_a_new_posting_id_is_not_handled(isolated_db):
    entry = admit_board(BOARD, COMPANY)
    save_proven("original", GH, entry)
    save_matched("repost", OTHER_REQ)                            # same employer, new requisition ID
    repo.update_application_status("original", "removed")
    assert effective_actions()["repost"] == "new"


# ---------------------------------------------------------------- application status
@pytest.mark.parametrize("status", ["applied", "removed"])
def test_fail_first_handled_posting_reappearance_stays_handled(isolated_db, status):
    save_proven("verified", GH, admit_board(BOARD, COMPANY))
    repo.update_application_status("verified", status)
    save_matched("reappearance", GH, source="remotehunter")      # arrives after the decision
    assert effective_actions()["reappearance"] == status
    displayed = {job["record_key"]: job for job in repo.load_all_jobs(RESUME)}
    assert set(displayed) == {"verified"}
    assert not [job for job in displayed.values() if job["application_status"] == "new"]


@pytest.mark.grouping_off
def test_fail_first_conflicting_actions_on_an_anchored_group_stay_visible(anchored):
    repo.update_application_status("verified", "applied")
    repo.update_application_status("copy", "removed")
    assert stored_actions() == {"verified": "applied", "copy": "removed"}
    assert conflicts() == {"verified": True, "copy": True}
    assert effective_actions() == {"verified": "applied", "copy": "removed"}   # each keeps its own action
    assert cards() == {"verified", "copy"}                       # both remain accessible


def test_fail_first_withdrawn_anchor_restores_independence_without_rewriting_history(anchored):
    repo.update_application_status("verified", "removed")
    assert effective_actions()["copy"] == "removed"
    with database.get_connection() as connection:
        connection.execute("UPDATE job_enrichment_attempts SET verified_posting_key_trust = NULL "
                           "WHERE record_key = 'verified'")
    assert effective_actions() == {"verified": "removed", "copy": "new"}
    assert stored_actions() == {"verified": "removed"}


# ---------------------------------------------------------------- queues and reuse
def test_fail_first_daily_enrichment_does_not_requeue_a_handled_posting_reappearance(anchored):
    from src.ui.daily_workflow_service import load_daily_enrichment_plan
    repo.update_application_status("verified", "removed")
    selected, _ = load_daily_enrichment_plan(limit=None, resume_hash=RESUME)
    assert "copy" not in {job["record_key"] for job in selected}


def test_fail_first_scoring_selects_one_candidate_per_confirmed_group(alias_pair):
    assert len(scoring_queue()) == 1


def test_fail_first_anchored_copy_reuses_the_group_assessment_without_a_provider_claim(anchored):
    saved = store_assessment("verified")
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) == {"verified", "copy"}
        jobs = [{"record_key": "copy"}]
        assessments.overlay_saved_scores(connection, RESUME, jobs)
    assert (jobs[0]["candidate_assessment_id"], jobs[0]["ai_score_scope"]) == (saved, "verified_posting")
    assert scoring_queue() == []
    details = {}
    with assessments.scoring_claim(RESUME, {"record_key": "copy"}, details=details) as acquired:
        assert acquired is False
    assert details["reason"] == "candidate_already_completed"


def test_fail_first_completed_assessment_contract_is_unchanged_for_reused_copies(anchored):
    """Existing contract: completed candidate assessments do not expire on JD/resume edits."""
    store_assessment("verified")
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = description || ' Changed.', "
                           "description_updated_at = current_timestamp WHERE record_key = 'copy'")
        assert assessments.completed_record_keys(connection, RESUME) == {"verified", "copy"}
        rows = connection.execute("SELECT count(*) FROM candidate_assessments").fetchone()[0]
    assert rows == 1                                             # reuse appends nothing


@pytest.mark.parametrize("change", ["other-resume", "other-prompt", "other-model", "newer-description"])
def test_legacy_reassessment_rules_are_unchanged(isolated_db, change):
    """Unmigrated (legacy) scores keep their exact resume/model/prompt/description rules."""
    save_proven("solo", GH, admit_board(BOARD, COMPANY))
    assert scoring_queue() == ["solo"]
    save_legacy_score("solo", resume="another-fictional-resume" if change == "other-resume" else RESUME)
    with database.get_connection() as connection:
        if change == "other-prompt":
            connection.execute("UPDATE resume_job_scores SET prompt_version = 'v7'")
        elif change == "other-model":
            connection.execute("UPDATE resume_job_scores SET model_name = 'model-2'")
        elif change == "newer-description":
            connection.execute("UPDATE raw_jobs SET description_updated_at = current_timestamp")
    assert scoring_queue() == ["solo"]


def test_fail_first_screening_selects_one_per_group_and_shares_the_saved_decision(alias_pair):
    candidates = screening_queue()
    assert len(candidates) == 1
    save_screening(candidates[0])
    assert screening_queue() == []


def test_screening_decisions_never_cross_uncertain_identity_resume_or_prompt(isolated_db):
    save_matched("copy-a", GH, source="linkedin")
    save_matched("copy-b", OTHER_REQ, source="wellfound")        # same labels, another requisition
    first = {job["record_key"]: job for job in screening_queue()}
    assert set(first) == {"copy-a", "copy-b"}
    save_screening(first["copy-a"])
    save_screening(first["copy-b"], resume="another-fictional-resume")
    save_screening(first["copy-b"], prompt="v1-legacy")
    assert [job["record_key"] for job in screening_queue()] == ["copy-b"]


def test_fail_first_interrupted_scoring_resumes_with_one_group_candidate(alias_pair):
    with database.get_connection() as connection:
        assessments.initialize(connection)
        candidate = assessments.register_candidate(connection, "Mira", "Example")
        assessments.associate_resume(connection, candidate, RESUME, confirmed=True)
    with pytest.raises(RuntimeError):
        with assessments.scoring_claim(RESUME, {"record_key": "first"}) as acquired:
            assert acquired is True
            raise RuntimeError("interrupted before any provider call")
    with database.get_connection() as connection:
        assert connection.execute("SELECT count(*) FROM candidate_scoring_claims").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM candidate_assessments").fetchone() == (0,)
    assert len(scoring_queue()) == 1                             # resumed: still one per group


def test_fail_first_interrupted_screening_resumes_without_rescreening_the_group(alias_pair):
    representative = screening_queue()[0]
    save_screening(representative)                               # saved, then the run stops
    assert screening_queue() == []                               # resumed run: nothing to repeat


# ---------------------------------------------------------------- provider calls and budget
JD = ("Responsibilities: Build Python SQL data pipelines and Snowflake warehouses. "
      "Requirements: Data modeling, testing, documentation and collaboration. ") * 12


class ProviderReuseTests(unittest.TestCase):
    def test_fail_first_valid_reuse_makes_zero_provider_calls_and_consumes_no_budget(self):
        from src import score_backlog as backlog
        from src.test_candidate_assessments import NEW, OLD, migrate
        from src.test_recommendation_repository import seed_review_job, seed_verified_attempt, with_temp_review_database

        def run():
            migrate()                                           # 'job' carries a completed assessment
            seed_verified_attempt("job", "greenhouse:123", description=JD)
            seed_review_job("copy", "Senior Data Engineer", source="bebee", description=JD)
            url = "https://boards.greenhouse.io/example/jobs/123"
            with database.get_connection() as connection:
                connection.execute(
                    """INSERT INTO job_enrichment_attempts (record_key, source, requested_url, final_url, status,
                           description_word_count, official_url_status, last_attempted_at, attempt_count)
                       VALUES ('copy', 'bebee', ?, ?, 'enriched', 200, 'MATCHED_UNVERIFIED', ?, 1)""",
                    [url, url, datetime.now(timezone.utc) - timedelta(days=1)])
                for key in ("job", "copy"):
                    connection.execute(
                        """INSERT INTO job_matches (record_key, search_id, search_title, match_score, title_score,
                               location_score, keyword_score, freshness_score, matched_keywords, excluded_keywords,
                               reasons, is_recommended, needs_review)
                           VALUES (?, 'search-1', 'Data Engineer', 90, 90, 100, 90, 80, '[]', '[]', '[]', true, false)""",
                        [key])
            with patch.object(backlog, "screen_unscreened_jobs") as screen, \
                    patch.object(backlog, "score_resume_against_job", side_effect=AssertionError("No Gemini")), \
                    patch.object(backlog, "score_resume_against_job_openai", side_effect=AssertionError("No OpenAI")):
                screen.return_value.screened = 0
                screen.return_value.attempts = 0
                result = backlog.score_backlog(OLD, 10, 0)
            self.assertEqual(result.resume_hash, NEW)
            self.assertEqual((result.candidates_selected, result.scores_saved, result.jobs_failed,
                              result.gemini_scores_saved, result.openai_scores_saved), (0, 0, 0, 0, 0))
            with database.get_connection() as connection:
                self.assertEqual(connection.execute("SELECT count(*) FROM candidate_assessments").fetchone(), (1,))
                self.assertEqual(assessments.completed_record_keys(connection, NEW), {"job", "copy"})

        with_temp_review_database(run)


def test_fail_first_dispatch_membership_cache_matches_the_graph_with_matched_copies(isolated_db):
    """The automatic dispatch guard's cached graph equals the full posting_associations view."""
    save_proven("verified", GH, admit_board(BOARD, COMPANY))
    save_matched("anchored", GH)
    save_matched("matched-only", OTHER_REQ, source="remotehunter")
    save_proven("other-employer", OTHER_GH, admit_board(OTHER_BOARD, OTHER_COMPANY), source="lensa", source_id="777")
    save_matched("contested", GH, source="lensa", source_id="777")
    enrich_jobs.reset_dispatch_membership_cache()
    try:
        with database.get_connection() as connection:
            repo._register_posting_associations(connection)
            repo._register_effective_application_status(connection)
            expected_rows = connection.execute("SELECT * FROM posting_associations ORDER BY record_key").fetchall()
            expected_groups = dict(connection.execute(
                "SELECT record_key, application_status_group FROM effective_application_status").fetchall())
            membership = enrich_jobs.dispatch_membership()
            for key, group in expected_groups.items():
                assert {row[0] for row in membership.members(connection, key)} == {
                    other for other, other_group in expected_groups.items() if other_group == group}
        assert sorted(membership.association_rows()) == expected_rows
        assert expected_groups["anchored"] == expected_groups["verified"]
        assert len({expected_groups[k] for k in ("matched-only", "contested", "other-employer")}) == 3
    finally:
        enrich_jobs.reset_dispatch_membership_cache()


def test_fail_first_exact_siblings_stay_completed_when_the_assessed_record_joins_a_scope(isolated_db):
    """Assessed under its exact source posting, then anchored: siblings keep the completion."""
    seed_record("assessed", source_id="5001")
    seed_record("sibling", source_id="5001")                     # another alert of the same posting
    store_assessment("assessed")
    save_proven("verified", GH, admit_board(BOARD, COMPANY), source="wellfound")
    save_matched("assessed", GH, source="linkedin", source_id="5001", seed=False)
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) == {"assessed", "sibling", "verified"}
        assert assessments.scoring_identity(connection, "sibling") == assessments.scoring_identity(connection, "verified")
        assert connection.execute("SELECT count(*) FROM candidate_assessments").fetchone() == (1,)


# ================================================================== revision 2 (independent review)
import dataclasses  # noqa: E402


def test_fail_first_r2_contested_anchored_copy_never_inherits_an_assessment(isolated_db):
    """A verified 101 (assessed); B verified 202; C matched 101 with B's BeBee posting ID."""
    entry = admit_board(BOARD, COMPANY)
    save_proven("a", GH, entry)
    save_proven("b", OTHER_REQ, entry, source="bebee", source_id="777")
    save_matched("c", GH, source="bebee", source_id="777")
    saved = store_assessment("a")
    jobs = physical_jobs()
    assert jobs["b"]["conflicting_posting_identity"] and jobs["c"]["conflicting_posting_identity"]
    with database.get_connection() as connection:
        candidate = assessments.candidate_for_resume(connection, RESUME)
        exact_c = assessments.job_identities(connection, ["c"], prefer_verified=False)["c"]
        # Subset and full identity queries agree with the graph: C keeps only its exact identity.
        assert assessments.job_identities(connection, ["c"])["c"] == exact_c
        assert assessments.job_identities(connection)["c"] == exact_c
        lookup = assessments.assessment_lookup(connection, candidate)
        assert exact_c not in lookup and "record:c" not in lookup
        assert assessments.completed_record_keys(connection, RESUME) == {"a"}
        overlay = [{"record_key": "c"}, {"record_key": "a"}]
        assessments.overlay_saved_scores(connection, RESUME, overlay)
        assert overlay[0].get("candidate_assessment_id") is None and overlay[1]["candidate_assessment_id"] == saved
        # Independently verified identities are unchanged.
        assert assessments.job_identities(connection)["b"].startswith("verified:greenhouse:202")
        assert assessments.scoring_identity(connection, "a").startswith("verified:greenhouse:101")
    details = {}
    with assessments.scoring_claim(RESUME, {"record_key": "c"}, details=details) as acquired:
        assert acquired is False
    assert details["reason"] == "conflicting_verified_posting_evidence"
    assert len(assessment_rows_p11()) == 1                      # history unchanged


def assessment_rows_p11():
    with database.get_connection() as connection:
        return connection.execute("SELECT assessment_id FROM candidate_assessments").fetchall()


def _newer(key, *, description=None):
    with database.get_connection() as connection:
        if description is not None:
            connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = ?", [description, key])
        connection.execute("UPDATE raw_jobs SET description_updated_at = ? WHERE record_key = ?",
                           [NOW + timedelta(days=5), key])
        connection.execute("UPDATE raw_jobs SET description_updated_at = ? WHERE record_key <> ?",
                           [NOW - timedelta(days=5), key])


def test_fail_first_r2_screening_ineligible_newer_copy_cannot_displace_the_eligible_posting(anchored):
    _newer("copy", description="Apply on our site.")            # untrusted copy without a full JD
    assert [job["record_key"] for job in screening_queue()] == ["verified"]


def _exclude_admission(monkeypatch, key, **changes):
    original = repo.evaluate_job_admission

    def evaluate(*args, **kwargs):
        result = original(*args, **kwargs)
        job = kwargs.get("job") if "job" in kwargs else args[0]
        return dataclasses.replace(result, **changes) if job["record_key"] == key else result
    monkeypatch.setattr(repo, "evaluate_job_admission", evaluate)


def test_fail_first_r2_scoring_ineligible_newer_copy_cannot_displace_the_eligible_posting(anchored, monkeypatch):
    _newer("copy")
    _exclude_admission(monkeypatch, "copy", admission_decision="exclude", critical_skill_gaps=[])
    assert scoring_queue() == ["verified"]


def test_r2_posting_level_restriction_on_any_alias_withholds_the_group_from_screening(anchored, monkeypatch):
    _exclude_admission(monkeypatch, "copy", admission_decision="exclude", critical_skill_gaps=["Rust"])
    assert screening_queue() == []                               # the verified alias is not a bypass
    assert scoring_queue() == ["verified"]                       # scored once (user decision, December 24, 2026)


def test_r2_residency_restriction_on_an_alias_withholds_the_scoring_group(anchored):
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = description || ' Applicants must reside in Texas.' "
                           "WHERE record_key = 'copy'")
    assert scoring_queue() == []


def test_r2_restrictions_and_gates_stay_inside_their_own_group(isolated_db, monkeypatch):
    entry = admit_board(BOARD, COMPANY)
    save_proven("restricted", GH, entry)
    save_proven("independent", OTHER_REQ, entry, source="wellfound")
    _exclude_admission(monkeypatch, "restricted", admission_decision="exclude", critical_skill_gaps=["Rust"])
    assert scoring_queue() == ["independent"]                    # a title gap is not scored (user decision, December 29, 2026)
    assert [job["record_key"] for job in screening_queue()] == ["independent"]


# ================================================================== revision 3 (posting identity without a verified anchor)
ICIMS = "https://careers-junipervale.icims.com"
REQ_1990 = ICIMS + "/jobs/1990/data-%26-analytics-engineer/job?in_iframe=1"
REQ_1990_PLAIN = ICIMS + "/jobs/1990/data-and-analytics-engineer/job"
SCOPE_1990 = "icims:1990|tenant:careers-junipervale.icims.com"


def matched_scope(url):
    from src.posting_association import matched_posting_scope
    return matched_posting_scope("MATCHED_UNVERIFIED", url)


@pytest.mark.parametrize("slug", ["data-%26-analytics-engineer", "data-engineer-%28remote-us%29", "ing%C3%A9nieur",
                                  "%5bsenior%5d-engineer"])
def test_fail_first_r3_icims_percent_encoded_title_slug_keeps_the_requisition_scope(slug):
    assert matched_scope(f"{ICIMS}/jobs/1990/{slug}/job?in_iframe=1") == matched_scope(REQ_1990_PLAIN) == SCOPE_1990


@pytest.mark.parametrize("path", [
    "/jobs/1990/a%2fb/job", "/jobs/1990/a%5Cb/job", "/jobs/1990/%2e%2e/job", "/jobs/1990/../job",
    "/jobs/1990/a%252fb/job", "/jobs/1990/a%00b/job", "/jobs/1990/a%0ab/job", "/jobs/1990/a%7fb/job",
    "/jobs/1990/a%zz/job", "/jobs/1990/a%2/job", "/jobs/1990/a b/job", "/jobs/1990//job",
    "/jobs/%31990/data/job", "/jobs/1990/data-%26-engineer/job?jobId=1991", "/jobs/search?q=data-%26-engineer",
    "/jobs/intro", "/jobs"])
def test_r3_icims_malformed_traversal_generic_and_conflicting_urls_stay_unscoped(path):
    assert matched_scope(ICIMS + path) == ""


def test_r3_percent_encoded_slugs_are_accepted_for_icims_only():
    assert matched_scope("https://jobs.smartrecruiters.com/JuniperVale/744000012345-data-engineer")
    assert matched_scope("https://jobs.smartrecruiters.com/JuniperVale/744000012345-data-%26-engineer") == ""


@pytest.mark.parametrize("url", [REQ_1990.replace("1990", "1991"), REQ_1990.replace("junipervale", "copperfinch")],
                         ids=["other-requisition", "other-tenant"])
def test_fail_first_r3_icims_identity_is_tenant_and_requisition(isolated_db, url):
    """Identical employer, title, location and description never join different postings."""
    save_matched("one", REQ_1990, source="linkedin", source_id="111")
    save_matched("two", url, source="linkedin", source_id="222")
    assert {job["record_key"] for job in screening_queue()} == set(scoring_queue()) == {"one", "two"}
    repo.update_application_status("one", "removed")
    assert matched_scope(url) and groups()["one"] != groups()["two"] and len(cards()) == 2
    assert effective_actions()["two"] == "new" and [job["record_key"] for job in screening_queue()] == ["two"]


@pytest.mark.parametrize("url", [OTHER_REQ, OTHER_GH, EU_GH], ids=["reposted-requisition", "tenant", "region"])
def test_r3_matched_only_postings_with_any_different_component_stay_separate(isolated_db, url):
    save_matched("handled", GH)
    save_matched("arrival", url, source="remotehunter")
    repo.update_application_status("handled", "applied")
    assert groups()["handled"] != groups()["arrival"]
    assert effective_actions()["arrival"] == "new" and len(cards()) == 2


@pytest.mark.grouping_off
@pytest.mark.parametrize("url", ["https://careers.junipervale.example/jobs/1990",
                                 "https://careers.junipervale.example/job?gh_jid=101"], ids=["own-site", "job-parameter"])
def test_r3_a_matched_row_on_a_non_ats_url_establishes_no_shared_identity(isolated_db, url):
    """The save guard never stores one. A legacy or edited row must not gain identity at read time:
    only an ATS provider, tenant (with region) and requisition do."""
    save_matched("handled", GH, source_id="1")
    save_matched("arrival", OTHER_REQ, source_id="2")
    with database.get_connection() as connection:
        connection.execute("UPDATE job_enrichment_attempts SET final_url = ?", [url])
    repo.update_application_status("handled", "applied")
    assert scoped_posting_key(verified_posting_key_from_url(url), url).startswith("url:")   # still a specific URL
    assert matched_scope(url) == "" and groups()["handled"] != groups()["arrival"]
    assert effective_actions()["arrival"] == "new" and len(cards()) == 2


@pytest.fixture
def one_requisition(isolated_db):
    """The WD-40 shape: two BeBee IDs (one with a repeated alert) and one LinkedIn ID resolve,
    each on its own evidence, to one iCIMS requisition. Nothing is verified. Two unresolved
    alerts carry the same employer and title."""
    entry = admit_board(BOARD, COMPANY)                          # an unrelated Greenhouse scope
    save_matched("bebee-a", REQ_1990, source_id="ss-us-1")
    seed_record("bebee-a-repeat", source="bebee", source_id="ss-us-1", description=None)
    save_matched("bebee-b", REQ_1990, source_id="jblead-2")
    save_matched("linkedin", REQ_1990, source="linkedin", source_id="4501")
    seed_record("ziprecruiter", source="ziprecruiter", source_id=None)
    seed_record("other-role", source="bebee", source_id="jblead-9")
    return entry


ONE_POSTING = {"bebee-a", "bebee-a-repeat", "bebee-b", "linkedin"}


def raw_and_attempt_rows():
    with database.get_connection() as connection:
        return (connection.execute("SELECT * FROM raw_jobs ORDER BY record_key").fetchall(),
                connection.execute("SELECT * FROM job_enrichment_attempts ORDER BY record_key").fetchall())


@pytest.mark.grouping_off
def test_fail_first_r3_one_requisition_is_one_card_and_one_status_and_stays_unverified(one_requisition):
    registry_before, rows_before = registry_rows(), raw_and_attempt_rows()
    found = groups()
    assert {found[key] for key in ONE_POSTING} == {"scoped:" + SCOPE_1990}
    assert len({found["ziprecruiter"], found["other-role"], found["linkedin"]}) == 3
    shown = cards()
    assert len(shown & ONE_POSTING) == 1 and shown - ONE_POSTING == {"ziprecruiter", "other-role"}
    repo.update_application_status("bebee-b", "removed")
    assert {key for key, status in effective_actions().items() if status == "removed"} == ONE_POSTING
    # No verification, ownership, official link or activity check; every record and its history is kept.
    from src.actionability import trusted_key
    for key, job in physical_jobs().items():
        assert job["official_url_status"] != "FOUND_VERIFIED" and not job["official_job_url"]
        assert not job["verified_posting_key"] and not trusted_key(job)
    assert registry_rows() == registry_before and raw_and_attempt_rows() == rows_before
    assert stored_actions() == {"bebee-b": "removed"}


@pytest.mark.grouping_off
def test_fail_first_r3_one_requisition_uses_one_slot_in_every_queue(one_requisition):
    from src.ui.daily_workflow_service import load_daily_enrichment_plan
    selected, _ = load_daily_enrichment_plan(limit=None, resume_hash=RESUME)
    assert len([job for job in selected if job["record_key"] in ONE_POSTING]) <= 1
    screened = [job for job in screening_queue() if job["record_key"] in ONE_POSTING]
    assert len(screened) == 1
    assert len([key for key in scoring_queue() if key in ONE_POSTING]) == 1
    save_screening(screened[0])
    assert not ONE_POSTING & {job["record_key"] for job in screening_queue()}


@pytest.mark.grouping_off
def test_fail_first_r3_one_assessment_serves_the_requisition(one_requisition):
    """The two redundant assessments of the WD-40 case are refused before any provider."""
    saved = store_assessment("linkedin")
    assert not ONE_POSTING & set(scoring_queue())
    for key in ("bebee-a", "bebee-b"):
        details = {}
        with assessments.scoring_claim(RESUME, {"record_key": key}, details=details) as acquired:
            assert acquired is False
        assert details["reason"] == "candidate_already_completed"
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) == ONE_POSTING
        assert assessments.completed_record_keys(connection, "another-fictional-resume") == set()
        overlay = [{"record_key": key} for key in sorted(ONE_POSTING | {"other-role"})]
        assessments.overlay_saved_scores(connection, RESUME, overlay)
        assert {job["record_key"] for job in overlay if job.get("candidate_assessment_id") == saved} == ONE_POSTING
        assert next(j for j in overlay if j["record_key"] == "other-role").get("candidate_assessment_id") is None
    assert len(assessment_rows_p11()) == 1


@pytest.mark.parametrize("status", ["applied", "removed"])
def test_fail_first_r3_handled_matched_posting_never_returns_as_new(isolated_db, status):
    from src.ui.daily_workflow_service import load_daily_enrichment_plan
    save_matched("handled", REQ_1990, source_id="111")
    save_matched("arrival", REQ_1990, source="linkedin", source_id="222")
    assert len(scoring_queue()) == len(screening_queue()) == 1       # eligible until it is handled
    repo.update_application_status("handled", status)
    assert effective_actions()["arrival"] == status and len(cards()) == 1
    assert scoring_queue() == [] and screening_queue() == []
    selected, _ = load_daily_enrichment_plan(limit=None, resume_hash=RESUME)
    assert selected == []


def test_r3_later_verification_keeps_the_group_and_its_assessment(isolated_db):
    save_matched("matched", GH)
    saved = store_assessment("matched")
    save_proven("verified", GH, admit_board(BOARD, COMPANY))
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) == {"matched", "verified"}
        candidate = assessments.candidate_for_resume(connection, RESUME)
        assert assessments.assessment_lookup(connection, candidate)["record:matched"]["assessment_id"] == saved
    assert groups()["matched"] == groups()["verified"] and cards() == {"verified"}


@pytest.mark.parametrize("newest_score", [55, 95])
def test_fail_first_r3_existing_assessments_are_chosen_by_recency_never_by_score(isolated_db, newest_score):
    """Two copies were assessed before they were known to be one posting. Both rows stay."""
    from src.test_p5b_duplicate_identity import score
    with database.get_connection() as connection:
        assessments.initialize(connection)
        candidate = assessments.register_candidate(connection, "Mira", "Example")
        assessments.associate_resume(connection, candidate, RESUME, confirmed=True)
    for key, value, days in (("older", 150 - newest_score, 2), ("newer", newest_score, 1)):
        seed_record(key, source="bebee", source_id=key)
        with database.get_connection() as connection:
            payload = dict(score(key, h=RESUME), overall_score=value,
                           scored_at=(datetime.now(timezone.utc) - timedelta(days=days)).isoformat())
            assert assessments.append_assessment(
                connection, candidate, assessments.scoring_identity(connection, key), payload)[1]
    save_matched("older", REQ_1990, source_id="older", seed=False)
    save_matched("newer", REQ_1990, source_id="newer", seed=False)
    save_matched("third", REQ_1990, source="linkedin", source_id="4501")
    with database.get_connection() as connection:
        overlay = [{"record_key": key} for key in ("older", "newer", "third")]
        assessments.overlay_saved_scores(connection, RESUME, overlay)
    # Each record keeps its own assessment; a copy without one reuses the most recent.
    assert [job["ai_score"] for job in overlay] == [150 - newest_score, newest_score, newest_score]
    assert len(assessment_rows_p11()) == 2 and len(cards()) == 1


def test_fail_first_r3_conflicting_matched_requisitions_on_one_source_posting_isolate_it(isolated_db):
    """One BeBee ID whose alerts resolved to two requisitions identifies neither."""
    save_matched("one", REQ_1990, source_id="777")
    save_matched("two", REQ_1990.replace("1990", "1991"), source_id="777")
    save_matched("clean", REQ_1990, source="linkedin", source_id="4501")
    store_assessment("clean")
    jobs = physical_jobs()
    assert jobs["one"]["conflicting_posting_identity"] and jobs["two"]["conflicting_posting_identity"]
    assert len({groups()[key] for key in ("one", "two", "clean")}) == 3 and len(cards()) == 3
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) == {"clean"}
        for key in ("one", "two"):                               # a subset query agrees with the full graph
            assert (assessments.job_identities(connection, [key])[key]
                    == assessments.job_identities(connection)[key]
                    == assessments.job_identities(connection, [key], prefer_verified=False)[key])
    details = {}
    with assessments.scoring_claim(RESUME, {"record_key": "one"}, details=details) as acquired:
        assert acquired is False
    assert details["reason"] == "conflicting_verified_posting_evidence"


def test_fail_first_r3_every_consumer_uses_the_same_posting_identity(one_requisition):
    """SQL graph, dispatch cache, status, dashboard key and assessment identity agree."""
    save_proven("verified", GH, one_requisition, source="wellfound", source_id="900")
    save_matched("matched-to-verified", GH, source="lensa", source_id="901")
    save_matched("contested-a", GH, source="lensa", source_id="902")
    save_matched("contested-b", OTHER_REQ, source="lensa", source_id="902")
    enrich_jobs.reset_dispatch_membership_cache()
    try:
        with database.get_connection() as connection:
            repo._register_posting_associations(connection)
            repo._register_effective_application_status(connection)
            repo._register_posting_groups(connection)
            graph = connection.execute("SELECT * FROM posting_associations ORDER BY record_key").fetchall()
            scope = dict(connection.execute("SELECT record_key, sharing_scope FROM posting_associations").fetchall())
            status_group = dict(connection.execute(
                "SELECT record_key, application_status_group FROM effective_application_status").fetchall())
            queue_group = dict(connection.execute("SELECT * FROM posting_groups").fetchall())
            membership = enrich_jobs.dispatch_membership()
            for key, group in status_group.items():
                assert {row[0] for row in membership.members(connection, key)} == {
                    other for other, other_group in status_group.items() if other_group == group}
            identity = assessments.job_identities(connection)
        assert sorted(membership.association_rows()) == graph
        assert queue_group == status_group
        for key, job in physical_jobs().items():
            assert repo.trusted_display_posting_key(job) == scope[key]
            assert identity[key].startswith("verified:") == bool(scope[key])
            assert not scope[key] or identity[key] == "verified:" + scope[key]
        assert scope["contested-a"] is None and scope["contested-b"] is None
        assert scope["matched-to-verified"] == scope["verified"]
        assert {scope[key] for key in ("bebee-a", "bebee-b", "linkedin")} == {SCOPE_1990}
    finally:
        enrich_jobs.reset_dispatch_membership_cache()


# ---------------------------------------------------------------- revision 3: repeats of one source posting
@pytest.fixture
def repeated_alert(isolated_db):
    """One native source ID observed twice; the newer observation is changed by each test."""
    save_proven("older", GH, admit_board(BOARD, COMPANY), source="linkedin", source_id="4490001")
    seed_record("newer", source="linkedin", source_id="4490001")
    _newer("newer")


def test_fail_first_r3_screening_incomplete_repeat_cannot_displace_the_eligible_observation(repeated_alert):
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = 'Apply on our site.' WHERE record_key = 'newer'")
    assert [job["record_key"] for job in screening_queue()] == ["older"]


def test_fail_first_r3_scoring_ineligible_repeat_cannot_displace_the_eligible_observation(repeated_alert, monkeypatch):
    _exclude_admission(monkeypatch, "newer", admission_decision="exclude", critical_skill_gaps=[])
    assert scoring_queue() == ["older"]


def _describe(key, text):
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = ?", [text, key])


def test_fail_first_r3_restriction_in_a_short_observation_still_withholds_the_posting(repeated_alert):
    """The selector's description filter hides this row; its explicit restriction is still real."""
    _describe("newer", "Applicants must reside in Texas.")
    assert scoring_queue() == []


@pytest.mark.parametrize("text", [None, "", "Apply on our site."])
def test_r3_missing_evidence_in_a_repeat_is_not_a_restriction(repeated_alert, text):
    _describe("newer", text)
    assert scoring_queue() == ["older"]


def test_fail_first_r3_filtered_title_on_another_copy_withholds_the_posting(anchored):
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET title_classification = 'FILTERED_OUT' WHERE record_key = 'copy'")
    assert scoring_queue() == [] and screening_queue() == []


def test_fail_first_r3_restriction_applies_when_only_a_recovery_subset_is_requested(anchored):
    _describe("copy", "Applicants must reside in Texas.")
    assert repo.load_candidate_jobs(resume_hash=RESUME, model_name="model-1", limit=10, minimum_rule_score=0,
                                    reuse_any_model=False, record_keys=("verified",)) == []


def test_r3_scoring_returns_one_row_per_posting_with_several_rule_matches(repeated_alert):
    with database.get_connection() as connection:
        connection.execute("CREATE TEMP TABLE extra AS SELECT * FROM job_matches")
        connection.execute("UPDATE extra SET search_id = 'second-search', match_score = match_score - 1")
        connection.execute("INSERT INTO job_matches SELECT * FROM extra")
    assert len(scoring_queue()) == 1


# ---------------------------------------------------------------- revision 3.1: contradictory matched evidence
# Each observation below passes the save guard against its OWN fetched posting. The
# contradiction exists only between observations, so only a cross-observation check sees it.
SAN_DIEGO, BOSTON = "San Diego, CA", "Boston, MA"


def stored_evidence(key):
    with database.get_connection() as connection:
        return connection.execute(
            "SELECT official_url_status, official_resolved_company, official_resolved_location "
            "FROM job_enrichment_attempts WHERE record_key = ?", [key]).fetchone()


def dispatch_group(key):
    enrich_jobs.reset_dispatch_membership_cache()
    try:
        with database.get_connection() as connection:
            return {row[0] for row in enrich_jobs.dispatch_membership().members(connection, key)}
    finally:
        enrich_jobs.reset_dispatch_membership_cache()


def assert_shares_nothing(outsider, others, *, assessed):
    """``outsider`` shares no card, status, assessment, completion marker or queue slot with
    ``others``. ``assessed`` (one of ``others``) holds the only assessment. The outsider is a
    LinkedIn observation: screening never selects unverified aggregator rows (existing rule)."""
    found = groups()
    assert found[outsider] not in {found[key] for key in others}
    assert outsider in cards() and dispatch_group(outsider) == {outsider}
    assert outsider in scoring_queue()
    assert outsider in {job["record_key"] for job in screening_queue()}
    saved = store_assessment(assessed)
    assert assessed not in set(scoring_queue())
    with database.get_connection() as connection:
        completed = assessments.completed_record_keys(connection, RESUME)
        overlay = [{"record_key": outsider}]
        assessments.overlay_saved_scores(connection, RESUME, overlay)
        assert (assessments.job_identities(connection, [outsider])[outsider]
                == assessments.job_identities(connection)[outsider]
                == assessments.job_identities(connection, [outsider], prefer_verified=False)[outsider])
    assert assessed in completed and outsider not in completed
    assert overlay[0].get("candidate_assessment_id") is None
    assert saved and outsider in scoring_queue()
    details = {}
    with assessments.scoring_claim(RESUME, {"record_key": outsider}, details=details) as acquired:
        assert acquired is True
    repo.update_application_status(outsider, "applied")
    repo.update_application_status(assessed, "removed")
    actions = effective_actions()
    assert actions[outsider] == "applied" and actions[assessed] == "removed"
    assert stored_actions() == {outsider: "applied", assessed: "removed"}


def test_fail_first_r31_matched_copy_reporting_another_employer_shares_nothing(isolated_db):
    save_matched("posting-a", REQ_1990, source_id="ss-us-1", location=SAN_DIEGO, posting_location=SAN_DIEGO)
    save_matched("posting-b", REQ_1990, source="linkedin", source_id="4501", location=SAN_DIEGO,
                 posting_location=SAN_DIEGO)
    save_matched("other-employer", REQ_1990, source="linkedin", source_id="77", company=OTHER_COMPANY,
                 location=SAN_DIEGO, posting_location=SAN_DIEGO)
    assert stored_evidence("other-employer") == ("MATCHED_UNVERIFIED", OTHER_COMPANY, SAN_DIEGO)
    # No verified observation says which employer is right, so no matched copy shares the scope.
    assert len({groups()[key] for key in ("posting-a", "posting-b", "other-employer")}) == 3
    assert_shares_nothing("other-employer", {"posting-a", "posting-b"}, assessed="posting-a")


@pytest.mark.parametrize("posting_location", [BOSTON, "Remote"], ids=["fetched-boston", "fetched-bare-remote"])
def test_fail_first_r31_matched_copy_in_a_contradictory_location_shares_nothing(isolated_db, posting_location):
    save_matched("san-diego", REQ_1990, source_id="ss-us-1", location=SAN_DIEGO, posting_location=SAN_DIEGO)
    save_matched("boston", REQ_1990, source="linkedin", source_id="4501", location=BOSTON,
                 posting_location=posting_location)
    assert stored_evidence("boston")[0] == "MATCHED_UNVERIFIED"
    assert_shares_nothing("boston", {"san-diego"}, assessed="san-diego")


def test_fail_first_r31_verified_posting_keeps_its_agreeing_copy_and_withholds_the_contradictory_one(
        isolated_db):
    save_proven("verified", GH, admit_board(BOARD, COMPANY))
    save_matched("copy", GH)
    save_matched("other-employer", GH, source="linkedin", source_id="77", company=OTHER_COMPANY)
    found = groups()
    assert found["copy"] == found["verified"] != found["other-employer"]
    assert cards() == {"verified", "other-employer"}
    assert dispatch_group("verified") == {"verified", "copy"}
    assert_shares_nothing("other-employer", {"verified", "copy"}, assessed="verified")
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) == {"verified", "copy"}


def test_fail_first_r31_every_consumer_agrees_on_withheld_observations(isolated_db):
    """SQL graph, dispatch cache, status/queue groups, dashboard key and assessment identity."""
    save_proven("verified", GH, admit_board(BOARD, COMPANY), source="wellfound", source_id="900")
    save_matched("copy", GH, source="lensa", source_id="901")
    save_matched("other-employer", GH, source="lensa", source_id="902", company=OTHER_COMPANY)
    save_matched("san-diego", REQ_1990, source_id="ss-us-1", location=SAN_DIEGO, posting_location=SAN_DIEGO)
    seed_record("san-diego-repeat", source="bebee", source_id="ss-us-1", description=None)
    save_matched("boston", REQ_1990, source="linkedin", source_id="4501", location=BOSTON, posting_location=BOSTON)
    enrich_jobs.reset_dispatch_membership_cache()
    try:
        with database.get_connection() as connection:
            repo._register_posting_associations(connection)
            repo._register_effective_application_status(connection)
            repo._register_posting_groups(connection)
            graph = connection.execute("SELECT * FROM posting_associations ORDER BY record_key").fetchall()
            scope = dict(connection.execute("SELECT record_key, sharing_scope FROM posting_associations").fetchall())
            status_group = dict(connection.execute(
                "SELECT record_key, application_status_group FROM effective_application_status").fetchall())
            queue_group = dict(connection.execute("SELECT * FROM posting_groups").fetchall())
            membership = enrich_jobs.dispatch_membership()
            for key, group in status_group.items():
                assert {row[0] for row in membership.members(connection, key)} == {
                    other for other, other_group in status_group.items() if other_group == group}
            identity = assessments.job_identities(connection)
            gate = {key: assessments.scoring_identity(connection, key) for key in scope}
        assert sorted(membership.association_rows()) == graph
        assert queue_group == status_group
        for key, job in physical_jobs().items():
            assert repo.trusted_display_posting_key(job) == scope[key]
            assert not scope[key] or identity[key] == "verified:" + scope[key]
        assert scope["copy"] == scope["verified"] and scope["other-employer"] is None
        assert scope["san-diego"] is None and scope["boston"] is None
        assert gate["other-employer"] == identity["other-employer"] != gate["verified"]
        assert gate["san-diego-repeat"] == identity["san-diego"] != gate["boston"]   # repeat stays with its own alert
        assert len({status_group[key] for key in ("verified", "other-employer", "san-diego", "boston")}) == 4
    finally:
        enrich_jobs.reset_dispatch_membership_cache()


def test_fail_first_r31_dispatch_cache_sees_a_changed_observation_location(isolated_db):
    save_matched("san-diego", REQ_1990, source_id="ss-us-1", location=SAN_DIEGO, posting_location=SAN_DIEGO)
    save_matched("second", REQ_1990, source="linkedin", source_id="4501", location=SAN_DIEGO,
                 posting_location=SAN_DIEGO)
    enrich_jobs.reset_dispatch_membership_cache()
    try:
        with database.get_connection() as connection:
            membership = enrich_jobs.dispatch_membership()
            assert {row[0] for row in membership.members(connection, "second")} == {"san-diego", "second"}
            connection.execute("UPDATE raw_jobs SET location = ? WHERE record_key = 'second'", [BOSTON])
            assert {row[0] for row in membership.members(connection, "second")} == {"second"}
            connection.execute("UPDATE raw_jobs SET location = ? WHERE record_key = 'second'", [SAN_DIEGO])
            assert {row[0] for row in membership.members(connection, "second")} == {"san-diego", "second"}
            connection.execute("UPDATE job_enrichment_attempts SET official_resolved_company = ? "
                               "WHERE record_key = 'second'", [OTHER_COMPANY])
            assert {row[0] for row in membership.members(connection, "second")} == {"second"}
    finally:
        enrich_jobs.reset_dispatch_membership_cache()


def test_r31_score_once_reuse_covers_consolidated_copies_and_stops_when_a_contradiction_withholds_them(
        isolated_db):
    """ASSESSMENT_REUSE_CONTRACT.md, revision 3.1. Existing score-once rule (main): a completed
    candidate assessment serves every resume of the same candidate, whatever the description,
    prompt or model. P11 extends it to newly consolidated copies; it never reaches a withheld
    observation, and history is never rewritten."""
    from src.test_p5b_duplicate_identity import seed_resume_profile
    save_matched("assessed", REQ_1990, source_id="1", location=SAN_DIEGO, posting_location=SAN_DIEGO)
    save_matched("copy", REQ_1990, source="linkedin", source_id="2", location=SAN_DIEGO, posting_location=SAN_DIEGO)
    saved = store_assessment("assessed")
    seed_resume_profile("another-fictional-resume")
    with database.get_connection() as connection:
        candidate = assessments.candidate_for_resume(connection, RESUME)
        assessments.associate_resume(connection, candidate, "another-fictional-resume", confirmed=True)
        connection.execute("UPDATE raw_jobs SET description = description || ' Changed.', "
                           "description_updated_at = current_timestamp WHERE record_key = 'copy'")
        for resume in (RESUME, "another-fictional-resume"):
            assert assessments.completed_record_keys(connection, resume) == {"assessed", "copy"}
    history = assessment_rows_p11()
    # A later contradictory observation withholds every matched copy (no verified reference):
    # the assessed record keeps its own assessment; the copy becomes unassessed again.
    save_matched("other-employer", REQ_1990, source="lensa", source_id="3", company=OTHER_COMPANY,
                 location=SAN_DIEGO, posting_location=SAN_DIEGO)
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) == {"assessed"}
        overlay = [{"record_key": key} for key in ("assessed", "copy", "other-employer")]
        assessments.overlay_saved_scores(connection, RESUME, overlay)
    assert [job.get("candidate_assessment_id") for job in overlay] == [saved, None, None]
    assert assessment_rows_p11() == history


# Guards: legitimate same-requisition observations keep sharing (pass on revision 3 and 3.1).
def assert_one_posting(keys):
    keys = set(keys)
    assert len({groups()[key] for key in keys}) == 1 and len(cards() & keys) == 1
    store_assessment(sorted(keys)[0])
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) >= keys
    repo.update_application_status(sorted(keys)[-1], "removed")
    assert {key for key, status in effective_actions().items() if status == "removed"} >= keys


def test_r31_us_remote_requisition_advertised_in_several_cities_stays_one_posting(isolated_db):
    """The Robots and Pencils shape: Seattle and Albuquerque alerts of one US Remote requisition."""
    save_matched("seattle", GH, source="glassdoor", source_id="g-1", location="Seattle, WA",
                 posting_location="US Remote")
    save_matched("albuquerque", GH, source="glassdoor", source_id="g-2", location="Albuquerque, NM",
                 posting_location="US Remote")
    assert_one_posting({"seattle", "albuquerque"})


def test_r31_remote_alerts_listed_under_several_cities_stay_one_posting(isolated_db):
    """The SmithRx shape: remote alerts carry a city each; the posting says only Remote."""
    for key, location in (("miami", "Miami, FL"), ("chicago", "Chicago, IL (Remote)"),
                          ("philadelphia", "Philadelphia, PA (Remote)")):
        save_matched(key, GH, source="linkedin", source_id=key, location=location, posting_location="Remote")
    assert_one_posting({"miami", "chicago", "philadelphia"})


def test_r31_name_casing_and_location_detail_stay_one_posting(isolated_db):
    """The WD-40 shape: employer casing and location detail differ; the requisition is one."""
    upper = COMPANY.upper()
    save_matched("bebee-a", REQ_1990, source_id="ss-us-1", company=COMPANY, posting_company=upper,
                 location="San Diego", posting_location="San Diego, CA, US")
    save_matched("bebee-b", REQ_1990, source_id="jblead-2", company=upper,
                 location="San Diego", posting_location="San Diego, CA, US")
    save_matched("linkedin", REQ_1990, source="linkedin", source_id="4501", company=COMPANY,
                 posting_company=upper, location="San Diego, CA (Hybrid)", posting_location="San Diego, CA, US")
    assert all(stored_evidence(key)[0] == "MATCHED_UNVERIFIED" for key in ("bebee-a", "bebee-b", "linkedin"))
    assert_one_posting({"bebee-a", "bebee-b", "linkedin"})


def test_r31_multi_location_requisition_covers_alerts_in_each_listed_city(isolated_db):
    save_matched("san-diego", GH, source_id="b-1", location=SAN_DIEGO, posting_location="San Diego, CA; Boston, MA")
    save_matched("boston", GH, source="linkedin", source_id="l-1", location=BOSTON,
                 posting_location="San Diego, CA; Boston, MA")
    assert_one_posting({"san-diego", "boston"})


def member(key, *, matched=True, company=COMPANY, ats=COMPANY, location="Remote", posting="Remote"):
    return dict(record_key=key, matched=matched, company_name=company, official_resolved_company=ats,
                location=location, official_resolved_location=posting)


@pytest.mark.parametrize("members, withheld", [
    ([member("a"), member("b", company=OTHER_COMPANY, ats=OTHER_COMPANY)], {"a", "b"}),
    ([member("a"), member("b", ats=OTHER_COMPANY)], {"a", "b"}),                       # ATS reports differ
    ([member("v", matched=False), member("a"), member("b", company=OTHER_COMPANY, ats=OTHER_COMPANY)], {"b"}),
    ([member("v", matched=False, location=SAN_DIEGO, posting=SAN_DIEGO),
      member("a", location=BOSTON, posting=None)], {"a"}),
    ([member("a", location=SAN_DIEGO, posting=SAN_DIEGO), member("b", location=BOSTON, posting=BOSTON)],
     {"a", "b"}),
    # Alias accepted at save time: "Meta"-style alert name, same ATS-reported employer.
    ([member("a", company="Juniper Vale", ats=COMPANY), member("b")], set()),
    ([member("a", location="Remote", posting=None), member("b", location=BOSTON, posting=None)], set()),
    ([member("a", location="Seattle, WA", posting="US Remote"),
      member("b", location="Albuquerque, NM", posting="US Remote")], set()),
    # Identical evidence, even self-contradictory evidence the save guard accepted, is not a conflict.
    ([member("a", location="Washington, DC", posting="Tel Aviv"),
      member("b", location="Washington, DC", posting="Tel Aviv")], set()),
    ([member("v", matched=False, company=OTHER_COMPANY, ats=OTHER_COMPANY),
      member("w", matched=False)], set()),                                             # verified never withheld
    ([member("a")], set()),
], ids=["employer", "ats-employer", "anchored-employer", "anchored-city", "matched-cities", "alias",
        "bare-remote", "us-remote", "identical", "verified-only", "single"])
def test_r31_withheld_matched_observations_rule(members, withheld):
    from src.posting_association import withheld_matched_observations
    assert withheld_matched_observations(members) == withheld
    assert withheld_matched_observations(list(reversed(members))) == withheld          # order-independent


# ---------------------------------------------------------------- revision 3.2: the same-source bridge
# Independent review of 3.1: a verified posting, and two observations of ONE native source ID
# matched to it, one agreeing and one contradicting. 3.1 withholds the contradictory one from the
# scope, but it shared the source key with its agreeing sibling and rejoined through it.
CONTRADICTIONS = {"employer": dict(company=OTHER_COMPANY), "location": dict(location=BOSTON, posting_location=BOSTON)}


def save_verified_in(location, *, source="linkedin", source_id="1"):
    """A trusted verified posting (production save path) that states a specific location."""
    save_proven("verified", GH, admit_board(BOARD, COMPANY), source=source, source_id=source_id)
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET location = ? WHERE record_key = 'verified'", [location])
        connection.execute("UPDATE job_enrichment_attempts SET official_resolved_location = ? "
                           "WHERE record_key = 'verified'", [location])


def seed_repeat(key, *, source, source_id, company=COMPANY, location=SAN_DIEGO):
    """An unresolved repeated alert of a native source ID: alert evidence only, no fetch."""
    seed_record(key, source=source, source_id=source_id, company=company, description=None)
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET location = ? WHERE record_key = ?", [location, key])


@pytest.fixture(params=sorted(CONTRADICTIONS))
def same_source(isolated_db, request):
    """Verified posting; "copy" and "contradictory" share native ID 77 and the requisition;
    "repeat" is an unresolved repeat of 77 agreeing with the posting. LinkedIn, so screening
    can select every row (it never selects unverified aggregator rows)."""
    save_verified_in(SAN_DIEGO)
    save_matched("copy", GH, source="linkedin", source_id="77", location=SAN_DIEGO, posting_location=SAN_DIEGO)
    evidence = dict(dict(location=SAN_DIEGO, posting_location=SAN_DIEGO), **CONTRADICTIONS[request.param])
    save_matched("contradictory", GH, source="linkedin", source_id="77", **evidence)
    seed_repeat("repeat", source="linkedin", source_id="77")
    assert stored_evidence("contradictory")[0] == "MATCHED_UNVERIFIED"
    return request.param


def test_fail_first_r32_contradictory_observation_of_a_shared_source_id_shares_nothing(same_source):
    found = groups()
    assert found["verified"] == found["copy"] == found["repeat"] != found["contradictory"]
    assert cards() == {"verified", "contradictory"}
    assert dispatch_group("verified") == {"verified", "copy", "repeat"}
    assert_shares_nothing("contradictory", {"verified", "copy", "repeat"}, assessed="verified")
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) == {"verified", "copy", "repeat"}
    actions = effective_actions()
    assert actions["copy"] == actions["repeat"] == "removed" and actions["contradictory"] == "applied"


def test_fail_first_r32_contradictory_observation_does_not_take_its_source_siblings_status(same_source):
    repo.update_application_status("copy", "removed")
    actions = effective_actions()
    assert actions["verified"] == actions["copy"] == actions["repeat"] == "removed"
    assert actions["contradictory"] == "new" and stored_actions() == {"copy": "removed"}
    assert not conflicts()["contradictory"]


def test_fail_first_r32_contradictory_observation_does_not_take_its_source_siblings_assessment(same_source):
    """The assessed record is the agreeing sibling of the same native ID (score-once reuse)."""
    saved = store_assessment("copy")
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) == {"verified", "copy", "repeat"}
        overlay = [{"record_key": key} for key in ("verified", "repeat", "contradictory")]
        assessments.overlay_saved_scores(connection, RESUME, overlay)
        candidate = assessments.candidate_for_resume(connection, RESUME)
        lookup = assessments.assessment_lookup(connection, candidate)
        gate = assessments.scoring_identity(connection, "contradictory")
    assert [job.get("candidate_assessment_id") for job in overlay] == [saved, saved, None]
    assert gate not in lookup and "contradictory" in scoring_queue()
    with assessments.scoring_claim(RESUME, {"record_key": "contradictory"}, details={}) as acquired:
        assert acquired is True


def test_fail_first_r32_every_consumer_agrees_on_a_shared_source_id(same_source):
    """SQL graph, dispatch cache, status/queue groups, dashboard key and assessment identity."""
    seed_repeat("contradictory-repeat", source="linkedin", source_id="77",
                **{"employer": dict(company=OTHER_COMPANY), "location": dict(location=BOSTON)}[same_source])
    enrich_jobs.reset_dispatch_membership_cache()
    try:
        with database.get_connection() as connection:
            repo._register_posting_associations(connection)
            repo._register_effective_application_status(connection)
            repo._register_posting_groups(connection)
            graph = connection.execute("SELECT * FROM posting_associations ORDER BY record_key").fetchall()
            scope = dict(connection.execute("SELECT record_key, sharing_scope FROM posting_associations").fetchall())
            local = dict(connection.execute("SELECT record_key, local_key FROM posting_associations").fetchall())
            status_group = dict(connection.execute(
                "SELECT record_key, application_status_group FROM effective_application_status").fetchall())
            queue_group = dict(connection.execute("SELECT * FROM posting_groups").fetchall())
            membership = enrich_jobs.dispatch_membership()
            for key, group in status_group.items():
                assert {row[0] for row in membership.members(connection, key)} == {
                    other for other, other_group in status_group.items() if other_group == group}
            identity = assessments.job_identities(connection)
            subset = {key: assessments.job_identities(connection, [key])[key] for key in scope}
            gate = {key: assessments.scoring_identity(connection, key) for key in scope}
        assert sorted(membership.association_rows()) == graph
        assert queue_group == status_group and subset == identity
        for key, job in physical_jobs().items():
            assert repo.trusted_display_posting_key(job) == scope[key]
        shared = {"verified", "copy", "repeat"}
        assert {gate[key] for key in shared} == {"verified:" + scope["verified"]}
        assert len({status_group[key] for key in shared}) == 1
        for outsider in ("contradictory", "contradictory-repeat"):
            assert scope[outsider] is None and local[outsider] == "record:" + outsider
            assert status_group[outsider] == "exact:record:" + outsider
            assert gate[outsider] == identity[outsider] == "exact:record:" + outsider
    finally:
        enrich_jobs.reset_dispatch_membership_cache()


def test_fail_first_r32_unresolved_repeat_contradicting_the_posting_stays_out(same_source):
    seed_repeat("contradictory-repeat", source="linkedin", source_id="77",
                **{"employer": dict(company=OTHER_COMPANY), "location": dict(location=BOSTON)}[same_source])
    found = groups()
    assert found["verified"] == found["copy"] == found["repeat"]
    assert found["contradictory-repeat"] not in {found["verified"], found["contradictory"]}
    assert dispatch_group("verified") == {"verified", "copy", "repeat"}
    repo.update_application_status("copy", "removed")
    store_assessment("verified")
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) == {"verified", "copy", "repeat"}
    assert effective_actions()["contradictory-repeat"] == "new"


@pytest.mark.parametrize("contradiction", sorted(CONTRADICTIONS))
def test_fail_first_r32_reviewer_shape_bebee_77(isolated_db, contradiction):
    """Exactly the reviewed fixture: verified LinkedIn 1, agreeing BeBee 77, contradictory BeBee 77."""
    save_verified_in(SAN_DIEGO)
    save_matched("good", GH, source="bebee", source_id="77", location=SAN_DIEGO, posting_location=SAN_DIEGO)
    save_matched("bad", GH, source="bebee", source_id="77",
                 **dict(dict(location=SAN_DIEGO, posting_location=SAN_DIEGO), **CONTRADICTIONS[contradiction]))
    assert dispatch_group("bad") == {"bad"} and dispatch_group("good") == {"verified", "good"}
    found = groups()
    assert found["verified"] == found["good"] != found["bad"]
    store_assessment("verified")
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) == {"verified", "good"}
        gate = {key: assessments.scoring_identity(connection, key) for key in ("verified", "good", "bad")}
        overlay = [{"record_key": "bad"}]
        assessments.overlay_saved_scores(connection, RESUME, overlay)
    assert gate["verified"] == gate["good"] != gate["bad"] and overlay[0].get("candidate_assessment_id") is None


def test_r32_record_assessed_before_a_contradiction_keeps_only_its_own_assessment(isolated_db):
    """History: the assessment stays on the record that was assessed, and is never rewritten. Once
    that record contradicts the posting, it no longer serves the posting (it was made on the
    contradictory record's description); the posting can be scored once more on its own."""
    save_verified_in(SAN_DIEGO)
    save_matched("good", GH, source="linkedin", source_id="77", location=SAN_DIEGO, posting_location=SAN_DIEGO)
    save_matched("later-bad", GH, source="linkedin", source_id="77", location=SAN_DIEGO,
                 posting_location=SAN_DIEGO)
    saved = store_assessment("later-bad")
    with database.get_connection() as connection:
        assert assessments.completed_record_keys(connection, RESUME) == {"verified", "good", "later-bad"}
    history = assessment_rows_p11()
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET company_name = ? WHERE record_key = 'later-bad'", [OTHER_COMPANY])
        connection.execute("UPDATE job_enrichment_attempts SET official_resolved_company = ? "
                           "WHERE record_key = 'later-bad'", [OTHER_COMPANY])
        assert assessments.completed_record_keys(connection, RESUME) == {"later-bad"}
        overlay = [{"record_key": key} for key in ("verified", "good", "later-bad")]
        assessments.overlay_saved_scores(connection, RESUME, overlay)
    assert [job.get("candidate_assessment_id") for job in overlay] == [None, None, saved]
    assert assessment_rows_p11() == history


# Guards (pass on revisions 3.1 and 3.2).
def test_r32_agreeing_observations_and_repeats_of_one_source_id_stay_one_posting(isolated_db):
    save_verified_in(SAN_DIEGO)
    save_matched("copy", GH, source="linkedin", source_id="77", location=SAN_DIEGO, posting_location=SAN_DIEGO)
    save_matched("copy-2", GH, source="linkedin", source_id="77", location="San Diego",
                 posting_location="San Diego, CA, US")
    seed_repeat("repeat", source="linkedin", source_id="77", location="San Diego, CA (Hybrid)")
    seed_repeat("repeat-without-evidence", source="linkedin", source_id="77", company="", location=None)
    assert_one_posting({"verified", "copy", "copy-2", "repeat", "repeat-without-evidence"})


def test_r32_without_a_shared_observation_repeats_of_one_native_id_keep_sharing(isolated_db):
    """No verified reference: the contradiction withholds every matched copy (revision 3.1). No
    observation of native ID 77 shares the scope, so its observations and repeat keep their
    exact source posting, as on main; nothing reaches the other source's copy."""
    save_matched("sd-77", REQ_1990, source="linkedin", source_id="77", location=SAN_DIEGO, posting_location=SAN_DIEGO)
    save_matched("boston-77", REQ_1990, source="linkedin", source_id="77", location=BOSTON, posting_location=BOSTON)
    seed_repeat("repeat-77", source="linkedin", source_id="77")
    save_matched("sd-other", REQ_1990, source="bebee", source_id="ss-us-1", location=SAN_DIEGO,
                 posting_location=SAN_DIEGO)
    found = groups()
    assert found["sd-77"] == found["boston-77"] == found["repeat-77"] == "exact:linkedin|77"
    assert found["sd-other"] != found["sd-77"]
    assert dispatch_group("sd-77") == {"sd-77", "boston-77", "repeat-77"}


def test_r32_contradiction_on_another_source_leaves_the_shared_source_id_intact(isolated_db):
    """The contradictory observation has its own native ID: 3.1 withholds it; nothing is split."""
    save_verified_in(SAN_DIEGO)
    save_matched("copy", GH, source="linkedin", source_id="77", location=SAN_DIEGO, posting_location=SAN_DIEGO)
    seed_repeat("repeat", source="linkedin", source_id="77")
    save_matched("boston", GH, source="linkedin", source_id="78", location=BOSTON, posting_location=BOSTON)
    seed_repeat("boston-repeat", source="linkedin", source_id="78", location=BOSTON)
    found = groups()
    assert found["verified"] == found["copy"] == found["repeat"]
    assert found["boston"] == found["boston-repeat"] == "exact:linkedin|78"


def observation(key, source_key, **evidence):
    return dict(member(key, **evidence), source_key=source_key)


def repeat(key, source_key, *, company=COMPANY, location="Remote"):
    return dict(record_key=key, source_key=source_key, matched=False, repeat=True, company_name=company,
                official_resolved_company=None, location=location, official_resolved_location=None)


@pytest.mark.parametrize("members, withheld, isolated", [
    # The reviewed shape: the contradictory observation of a shared source ID is isolated.
    ([observation("v", "li|1", matched=False), observation("good", "bb|77"),
      observation("bad", "bb|77", company=OTHER_COMPANY, ats=OTHER_COMPANY)], {"bad"}, {"bad"}),
    ([observation("v", "li|1", matched=False, location=SAN_DIEGO, posting=SAN_DIEGO),
      observation("good", "bb|77", location=SAN_DIEGO, posting=SAN_DIEGO),
      observation("bad", "bb|77", location=BOSTON, posting=BOSTON)], {"bad"}, {"bad"}),
    # Repeats join the side they agree with; missing evidence is not a contradiction.
    ([observation("v", "li|1", matched=False), observation("good", "bb|77"),
      observation("bad", "bb|77", company=OTHER_COMPANY, ats=OTHER_COMPANY),
      repeat("r-good", "bb|77"), repeat("r-bad", "bb|77", company=OTHER_COMPANY),
      repeat("r-empty", "bb|77", company=None, location=None)], {"bad"}, {"bad", "r-bad"}),
    # A withheld observation with its own source posting keeps it (nothing to bridge through).
    ([observation("v", "li|1", matched=False), observation("good", "bb|77"),
      observation("bad", "bb|78", company=OTHER_COMPANY, ats=OTHER_COMPANY),
      repeat("r-78", "bb|78", company=OTHER_COMPANY)], {"bad"}, set()),
    # No verified reference: every matched copy is withheld, none shares, nothing is isolated.
    ([observation("a", "bb|77"), observation("b", "bb|77", company=OTHER_COMPANY, ats=OTHER_COMPANY),
      observation("c", "li|5"), repeat("r", "bb|77", company=OTHER_COMPANY)], {"a", "b", "c"}, set()),
    # No contradiction: repeats are never examined.
    ([observation("v", "li|1", matched=False), observation("good", "bb|77"),
      repeat("r", "bb|77", company=OTHER_COMPANY)], set(), set()),
    ([observation("a", "bb|77"), repeat("r", "bb|77", company=OTHER_COMPANY)], set(), set()),
], ids=["employer", "location", "repeats", "own-source", "no-anchor", "no-conflict", "single"])
def test_r32_excluded_observations_rule(members, withheld, isolated):
    from src.posting_association import excluded_observations, withheld_matched_observations
    assert excluded_observations(members) == (withheld, isolated)
    assert excluded_observations(list(reversed(members))) == (withheld, isolated)
    assert withheld_matched_observations([m for m in members if not m.get("repeat")]) == withheld
