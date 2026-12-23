"""Offline controls for tenant association and historical assessment access."""

from datetime import timedelta
import json

import httpx
import pytest

from src import actionability, candidate_assessments as assessments, database
from src.repositories import recommendation_repository as repo
from src.targeted_enrichment import plan_daily_enrichment, processing_groups
from src.test_actionability import page
from src.test_p5b_duplicate_identity import (
    BOARD, COMPANY, GH, GH_ALIAS, NOW, OTHER_COMPANY, OTHER_GH, OTHER_REQ,
    RESUME, TITLE, UUID, WORKDAY, admit_board, alias_pair, different_tenants,
    isolated_db, physical_jobs, save_proven, seed_record,
)
from src.test_candidate_assessments import score
from src.test_recommendation_repository import seed_resume_profile


@pytest.mark.parametrize(("board", "first", "alias"), [
    pytest.param(BOARD, GH, GH_ALIAS, id="greenhouse"),
    pytest.param("https://jobs.lever.co/junipervale",
                 f"https://jobs.lever.co/junipervale/{UUID}",
                 f"https://jobs.lever.co/junipervale/{UUID}/?utm_source=alert", id="lever"),
    pytest.param("https://jobs.ashbyhq.com/junipervale",
                 f"https://jobs.ashbyhq.com/junipervale/{UUID}",
                 f"https://jobs.ashbyhq.com/junipervale/{UUID}/?utm_source=alert", id="ashby"),
    pytest.param("https://jobs.smartrecruiters.com/JuniperVale",
                 "https://jobs.smartrecruiters.com/JuniperVale/101-data-engineer",
                 "https://jobs.smartrecruiters.com/JuniperVale/101-data-engineer/?utm_source=alert",
                 id="smartrecruiters"),
    pytest.param("https://careers-junipervale.icims.com/jobs",
                 "https://careers-junipervale.icims.com/jobs/101/data-engineer/job",
                 "https://careers-junipervale.icims.com/jobs/101/data-engineer/job?in_iframe=1",
                 id="icims"),
    pytest.param("https://junipervale.wd1.myworkdayjobs.com/External",
                 WORKDAY.format(site="External"),
                 WORKDAY.format(site="External").replace("/en-US", "/en-GB"), id="workday"),
])
def test_independently_admitted_provider_aliases_keep_one_card_and_status(isolated_db, board, first, alias):
    entry = admit_board(board, COMPANY)
    save_proven("first", first, entry)
    save_proven("alias", alias, entry, source="wellfound")
    repo.update_application_status("first", "applied")
    jobs = physical_jobs()
    assert jobs["alias"]["application_status"] == "applied"
    assert len(repo.prepare_job_display(list(jobs.values()))) == 1


def add_historical_pointer(connection, *, key="first", exact="exact:linkedin|first",
                           completed=NOW + timedelta(days=1), resume=RESUME):
    """Seed a bare identity and raw active pointer without current identity code."""
    assessments.initialize(connection)
    candidate = assessments.register_candidate(connection, "Iris", "Fiction")
    assessments.associate_resume(connection, candidate, resume, confirmed=True)
    historical = "verified:greenhouse:101"
    saved = dict(score(key, h=resume), scored_at=completed.isoformat(),
                 _exact_posting_identity=exact, scoring_input_receipt={"synthetic": "original"})
    assessment_id = "original-" + resume
    connection.execute("INSERT INTO candidate_assessments VALUES (?, ?, ?, ?, ?, ?, ?, 'migration', NULL)",
                       [assessment_id, candidate, historical, key, resume, json.dumps(saved), completed])
    connection.execute("INSERT INTO candidate_active_assessments VALUES (?, ?, ?)",
                       [candidate, historical, assessment_id])
    return candidate, assessment_id


def history(connection):
    return (connection.execute("SELECT * FROM candidate_assessments ORDER BY assessment_id").fetchall(),
            connection.execute("SELECT * FROM candidate_active_assessments ORDER BY assessment_id").fetchall())


def test_bare_historical_pointer_stays_with_original_and_supported_same_posting_alias(alias_pair):
    entry = admit_board("https://job-boards.greenhouse.io/copperfinch", OTHER_COMPANY)
    save_proven("other", OTHER_GH, entry, source="builtin")
    other_resume = "another-fictional-resume"
    seed_resume_profile(other_resume)
    with database.get_connection() as connection:
        own, own_id = add_historical_pointer(connection)
        other, other_id = add_historical_pointer(connection, key="other", exact="exact:builtin|other",
                                                 resume=other_resume)
        before = history(connection)
        for resume, expected in ((RESUME, {"first": own_id, "alias": own_id}),
                                 (other_resume, {"other": other_id})):
            jobs = [{"record_key":k} for k in ("first", "alias", "other")]
            assessments.overlay_saved_scores(connection, resume, jobs)
            found = {j["record_key"]:j["candidate_assessment_id"] for j in jobs if j.get("ai_score") is not None}
            assert found == expected
            assert assessments.completed_record_keys(connection, resume) == set(expected)
        assert own != other
        assert history(connection) == before


@pytest.mark.parametrize("evidence", ["missing", "later", "conflicting"])
def test_bare_historical_pointer_without_matching_evidence_is_record_local(alias_pair, evidence):
    with database.get_connection() as connection:
        _, aid = add_historical_pointer(connection)
        if evidence == "missing":
            connection.execute("DELETE FROM job_enrichment_attempts WHERE record_key='first'")
        elif evidence == "later":
            connection.execute(
                "UPDATE job_enrichment_attempts SET verified_posting_key_verified_at=? WHERE record_key='first'",
                [NOW + timedelta(days=2)],
            )
        else:
            connection.execute(
                "UPDATE job_enrichment_attempts SET verified_posting_key='greenhouse:202',official_job_url=? WHERE record_key='first'",
                [OTHER_REQ],
            )
        before = history(connection)
        jobs = [{"record_key":"first"}, {"record_key":"alias"}]
        assessments.overlay_saved_scores(connection, RESUME, jobs)
        assert {j["record_key"]:j.get("candidate_assessment_id") for j in jobs} == {"first":aid, "alias":None}
        assert assessments.completed_record_keys(connection, RESUME) == {"first"}
        assert history(connection) == before


def group_members(jobs):
    return {frozenset(row["record_key"] for row in members) for members in processing_groups(jobs).values()}


def test_enrichment_separates_independently_verified_tenants(different_tenants):
    assert group_members(physical_jobs().values()) == {frozenset({"juniper"}), frozenset({"copper"})}


def test_enrichment_groups_independently_verified_same_posting_aliases(alias_pair):
    assert group_members(physical_jobs().values()) == {frozenset({"first","alias"})}


@pytest.mark.parametrize("handled", ["applied", "removed"])
def test_handled_tenant_does_not_suppress_other_tenant_enrichment(different_tenants, handled):
    jobs = physical_jobs()
    # The copper alert has a verified official URL and still needs its JD.
    jobs["juniper"]["application_status"] = handled
    jobs["copper"].update(raw_description_word_count=0, description_word_count=0,
                          description_quality_signals=False, description=None,
                          current_word_count=0, description_state="NEEDS_ENRICHMENT")
    eligible, _ = plan_daily_enrichment([jobs["copper"]], 25, now=NOW)
    assert [job["record_key"] for job in eligible] == ["copper"]
    selected, _ = plan_daily_enrichment(list(jobs.values()), 25, now=NOW)
    assert [job["record_key"] for job in selected] == ["copper"]


@pytest.mark.parametrize("same_posting", [True, False])
def test_activity_groups_only_same_independently_verified_posting(isolated_db, same_posting):
    entry = admit_board(BOARD, COMPANY)
    save_proven("first", GH, entry)
    second_url = GH_ALIAS if same_posting else OTHER_GH
    second_company = COMPANY if same_posting else OTHER_COMPANY
    second_entry = entry if same_posting else admit_board("https://job-boards.greenhouse.io/copperfinch", second_company)
    save_proven("second", second_url, second_entry, source="wellfound")
    jobs = physical_jobs()
    for job in jobs.values():
        job.update(ai_score=95, recommendation="apply", has_current_complete_ai_assessment=True)
    calls = []
    employers = {GH:COMPANY, second_url:second_company}

    def handle(request):
        url = str(request.url)
        calls.append(url)
        return httpx.Response(200, text=page(company=employers[url], title=TITLE, ident="101"),
                              headers={"content-type":"text/html"})

    settings = actionability.Settings(country="United States", batch_size=10)
    with database.get_connection() as connection, httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = actionability.refresh(list(jobs.values()), connection, client, settings, NOW)
    expected = [GH] if same_posting else [GH, second_url]
    assert result["checks"] == len(expected)
    assert calls == expected


def test_legacy_specific_posting_activity_stays_available_on_own_record(alias_pair):
    with database.get_connection() as connection:
        connection.execute("""UPDATE job_enrichment_attempts
            SET verified_posting_key_source='official_found_verified', ownership_registry_entry_id=NULL
            WHERE record_key='first'""")
    job = physical_jobs()["first"]

    def handle(request):
        assert str(request.url) == GH
        return httpx.Response(200, text=page(company=COMPANY, title=TITLE, ident="101"),
                              headers={"content-type":"text/html"})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        result = actionability.check_job(job, client, actionability.Settings(country="United States"), NOW)
    assert result.status == "ACTIVE"


@pytest.mark.grouping_off
def test_unqualified_official_locs_never_share_status_through_missing_scope(alias_pair):
    with database.get_connection() as connection:
        connection.execute("""
            UPDATE job_enrichment_attempts
            SET official_job_url = 'https://job-boards.greenhouse.io/jobs/101'
        """)
    repo.update_application_status("first", "removed")
    with database.get_connection() as connection:
        assert repo.automatic_statuses(connection) == {"first": "removed", "alias": "new"}
    assert physical_jobs()["alias"]["application_status"] == "new"


def test_native_ats_urls_require_the_board_even_without_saved_verification(isolated_db):
    seed_record("first")
    seed_record("second")
    with database.get_connection() as connection:
        connection.executemany(
            "UPDATE raw_jobs SET source_job_id = NULL, apply_url = ? WHERE record_key = ?",
            [(GH, "first"), (OTHER_GH, "second")],
        )
    repo.update_application_status("first", "removed")
    with database.get_connection() as connection:
        assert repo.automatic_statuses(connection) == {"first": "removed", "second": "new"}
    assert len(physical_jobs()) == 2


def test_glassdoor_source_fallback_requires_specific_unambiguous_listing():
    def key(url, record_key):
        return repo.association_source_identity("glassdoor", None, url, record_key)

    listing = "https://glassdoor.com/jobs?jobListingId=123"
    assert key(listing, "first") == key(f"{listing}&utm_source=alert", "second")
    assert key(listing, "first") != key(listing.replace("123", "456"), "second")
    for url in (
        "https://glassdoor.com/jobs",
        "https://glassdoor.com/careers?jobListingId=123",
        "https://glassdoor.com.evil.test/jobs?jobListingId=123",
        f"{listing}&jobListingId=456",
    ):
        assert key(url, "first") == "glassdoor|record:first"


def test_activity_redirect_does_not_confirm_other_board_with_same_posting_id(alias_pair):
    job = physical_jobs()["first"]

    def handle(request):
        if str(request.url) == GH:
            return httpx.Response(302, headers={"location": OTHER_GH})
        return httpx.Response(200, text=page(company=COMPANY, title=TITLE, ident="101"),
                              headers={"content-type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
        result = actionability.check_job(job, client, actionability.Settings(country="United States"), NOW)
    assert result.status == "UNKNOWN"
    assert result.reason == "Redirect did not retain exact trusted posting identity"


def seed_eligibility_scope_records():
    from src.test_p5c1_independent_review import seed_same_source_distinct_tenants

    seed_same_source_distinct_tenants()
    seed_record("alias")
    with database.get_connection() as connection:
        connection.execute(
            "UPDATE raw_jobs SET source_job_id = NULL, apply_url = ? WHERE record_key = 'alias'",
            [GH_ALIAS],
        )


def eligibility_decision(key, url, decision, prompt_version):
    from src.ai.job_eligibility import JobEligibilityAnalysis, JobEligibilityDecision

    return JobEligibilityDecision(
        canonical_job_key=repo.exact_posting_identity("linkedin", None, url, key),
        exact_posting_key=repo.association_source_identity("linkedin", None, url, key),
        record_key=key, resume_hash=RESUME, model_name="model-1", prompt_version=prompt_version,
        analysis=JobEligibilityAnalysis(decision=decision, confidence="high", reason="Synthetic evidence"),
    )


def eligibility_scoring_keys():
    rows = repo.load_candidate_jobs(RESUME, "model-1", limit=10, minimum_rule_score=0)
    return {row["record_key"] for row in rows}


def test_current_screening_writes_cannot_replace_another_tenants_decision(isolated_db):
    seed_eligibility_scope_records()
    current = repo.ELIGIBILITY_PROMPT_VERSION
    repo.save_job_eligibility_decision(eligibility_decision("first", GH, "exclude", current))
    repo.save_job_eligibility_decision(eligibility_decision("second", OTHER_GH, "eligible", current))
    with database.get_connection() as connection:
        rows = connection.execute(
            "SELECT record_key, decision FROM resume_job_eligibility ORDER BY record_key",
        ).fetchall()
        assert rows == [("first", "exclude"), ("second", "eligible")]
    assert eligibility_scoring_keys() == {"second"}
    assert repo.count_unscored_candidate_jobs(RESUME, "model-1", 0) == 1
    assert repo.load_unscreened_job_eligibility_candidates(RESUME, limit=10) == []


def test_historical_exclusion_rescreening_stays_with_its_own_tenant(isolated_db):
    seed_eligibility_scope_records()
    legacy_key = repo.exact_posting_identity("linkedin", None, GH, "first")
    with database.get_connection() as connection:
        connection.execute("""
            INSERT INTO resume_job_eligibility
                (resume_hash, canonical_job_key, record_key, decision, confidence, reason, model_name, prompt_version)
            VALUES (?, ?, 'first', 'exclude', 'high', 'Synthetic v1 exclusion', 'model-1', 'v1')
        """, [RESUME, legacy_key])
        original = connection.execute("SELECT * FROM resume_job_eligibility WHERE prompt_version = 'v1'").fetchall()
    assert eligibility_scoring_keys() == {"second"}
    current = repo.ELIGIBILITY_PROMPT_VERSION
    repo.save_job_eligibility_decision(eligibility_decision("second", OTHER_GH, "eligible", current))
    assert eligibility_scoring_keys() == {"second"}
    repo.save_job_eligibility_decision(eligibility_decision("first", GH, "eligible", current))
    scored = eligibility_scoring_keys()
    assert "second" in scored and len(scored & {"first", "alias"}) == 1
    with database.get_connection() as connection:
        assert connection.execute("SELECT * FROM resume_job_eligibility WHERE prompt_version = 'v1'").fetchall() == original


def test_stale_screen_cannot_attach_to_a_different_posting_scope(isolated_db):
    seed_eligibility_scope_records()
    decision = eligibility_decision("first", OTHER_GH, "exclude", repo.ELIGIBILITY_PROMPT_VERSION)
    repo.save_job_eligibility_decision(decision)
    assert eligibility_scoring_keys() == {"alias", "second"}


def test_screening_failure_is_local_to_the_exact_posting_scope(isolated_db):
    from types import SimpleNamespace
    from src.job_screening import screening_failed_for_job

    seed_eligibility_scope_records()
    jobs = {job["record_key"]: job for job in repo.load_candidate_jobs(
        RESUME, "model-1", limit=10, minimum_rule_score=0,
    )}
    scoped = repo.association_source_identity("linkedin", None, GH, "first")
    summary = SimpleNamespace(failed_record_keys=("first",), failed_posting_keys=(scoped,))
    matched = set(jobs) & {"first", "alias"}
    assert len(matched) == 1
    assert screening_failed_for_job(summary, jobs[matched.pop()])
    assert not screening_failed_for_job(summary, jobs["second"])


def test_old_source_tracking_key_can_corroborate_own_scoped_assessment_proof(alias_pair):
    tracker = "https://alerts.awstrack.me/L0/https:%2F%2Fexample.test%2Fjobs%2F101/fictional"
    with database.get_connection() as connection:
        connection.execute(
            "UPDATE raw_jobs SET source_job_id=NULL, apply_url=? WHERE record_key='first'", [tracker],
        )
        old = repo.exact_posting_identity("linkedin", None, tracker, "first")
        assert repo.association_source_identity("linkedin", None, tracker, "first") == "linkedin|record:first"
        assert old != "linkedin|record:first"
        _, aid = add_historical_pointer(connection, exact="exact:" + old)
        before = history(connection)
        jobs = [{"record_key": "first"}, {"record_key": "alias"}]
        assessments.overlay_saved_scores(connection, RESUME, jobs)
        assert {job["record_key"]: job.get("candidate_assessment_id") for job in jobs} == {
            "first": aid, "alias": aid,
        }
        assert history(connection) == before
