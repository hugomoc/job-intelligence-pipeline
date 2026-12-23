"""Fail-first downstream identity regressions on the reviewed P1c-2 base."""

import json
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

import httpx
import pytest

from src import actionability, candidate_assessments as assessments, database
from src import employer_ownership_registry as registry
from src import enrich_jobs
from src.ai.resume_matcher import MATCHER_PROMPT_VERSION
from src.enrichment.employer_careers import corporate_roots
from src.enrichment.job_description import extract_job_description_from_html
from src.enrichment.job_identity import normalize_company_name, validate_job_identity
from src.enrichment.official_job_resolver import OfficialJobResolutionResult
from src.repositories import recommendation_repository as repo
from src.test_actionability import page
from src.test_candidate_assessments import score, seed_score
from src.test_recommendation_repository import create_review_supporting_tables, seed_job, seed_resume_profile
from src.test_verified_display_deduplication import posting
from src.verified_posting_identity import (
    OWNERSHIP_CHAIN_BASIS,
    VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP,
    verified_posting_key_from_url,
)

COMPANY = "Juniper Vale Analytics"
OTHER_COMPANY = "Copper Finch Data"
TITLE = "Senior Data Engineer"
BOARD = "https://job-boards.greenhouse.io/junipervale"
GH = BOARD + "/jobs/101"
GH_ALIAS = "https://boards.greenhouse.io/junipervale/jobs/101"
OTHER_BOARD = "https://job-boards.greenhouse.io/copperfinch"
OTHER_GH = OTHER_BOARD + "/jobs/101"
OTHER_REQ = BOARD + "/jobs/202"
WORKDAY = "https://junipervale.wd1.myworkdayjobs.com/en-US/{site}/job/US/Data-Engineer_R101"
UUID = "123e4567-e89b-12d3-a456-426614174000"
NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
RESUME = "fictional-resume"
DESCRIPTION = (
    "Responsibilities: Design and maintain Python and SQL data pipelines and warehouses. "
    "Requirements: Build testing and documentation, and collaborate with analytics engineering. "
) * 10


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "jobs.duckdb")
    monkeypatch.setattr(registry, "now_utc", lambda: NOW)
    database.initialize_database()
    create_review_supporting_tables()
    repo.initialize_job_eligibility_table()
    seed_resume_profile(RESUME)


def seed_record(key, *, source="linkedin", source_id=None, company=COMPANY, description=DESCRIPTION):
    seed_job(key, description, title=TITLE, source=source)
    with database.get_connection() as connection:
        connection.execute(
            """UPDATE raw_jobs SET company_name = ?, source_job_id = ?, apply_url = ?
               WHERE record_key = ?""",
            [company, source_id or key, f"https://{source}.example/jobs/{key}", key],
        )


def admit_board(board, company):
    """Persist synthetic independently observed A and B/C evidence using P1."""
    employer_key = normalize_company_name(company)
    root = corporate_roots(company)[0]
    evidence = {
        "company": employer_key, "company_name": company, "organization_name": company,
        "corporate_root": root, "corporate_url": root, "root_source": "generated",
        "corporate_basis": "A_jsonld", "organization_page_url": root,
        "basis": OWNERSHIP_CHAIN_BASIS, "careers_url": board, "published_destination": board,
    }
    observation = registry.open_observation(employer_key, company)
    for kind in (registry.KIND_CORPORATE_ROOT, registry.KIND_RECRUITMENT):
        registry.record_admission(observation, dict(evidence, kind=kind))
    summary = registry.persist_observations([observation])
    assert len(summary["admitted"]) == 2, summary
    return registry.load_entry(registry.recruitment_entry_id(employer_key, root, board))


def save_proven(key, url, entry, *, source="linkedin", source_id=None):
    """Write a fetched posting through the P1c-2 save-time authority gate."""
    company = entry["employer_display_name"]
    seed_record(key, source=source, source_id=source_id, company=company)
    document = {
        "@type": "JobPosting", "title": TITLE, "hiringOrganization": {"name": company},
        "jobLocation": {"name": "Remote"}, "description": DESCRIPTION,
        "url": url, "identifier": {"value": urlsplit(url).path.rsplit("/", 1)[1]},
    }
    html = '<script type="application/ld+json">' + json.dumps(document) + '</script>'
    fetched = extract_job_description_from_html(url, url, 200, html)
    identity = validate_job_identity(
        original_title=TITLE, original_company=company, original_location="Remote",
        resolved_title=fetched.resolved_title, resolved_company=fetched.resolved_company,
        resolved_location=fetched.resolved_location,
    )
    provenance = dict(registry.registry_proof(entry), posting_url=url)
    resolution = OfficialJobResolutionResult(
        status="FOUND_VERIFIED", official_job_url=url, official_url_source="employer",
        official_url_resolved_at=NOW, official_url_confidence=identity.confidence,
        official_url_validation_reason=identity.reason, resolved_title=fetched.resolved_title,
        resolved_company=fetched.resolved_company, resolved_location=fetched.resolved_location,
        description_result=fetched, identity_validation=identity, employer_provenance=provenance,
        ownership_attestation="registry",
    )
    job = {"record_key": key, "source": source, "title": TITLE, "company_name": company,
           "location": "Remote", "apply_url": f"https://{source}.example/jobs/{key}"}
    enrich_jobs.save_enrichment_attempt(job, fetched, status="enriched",
                                        identity_validation=identity, official_resolution=resolution)
    with database.get_connection() as connection:
        stored = connection.execute(
            """SELECT verified_posting_key_source, ownership_registry_entry_id
               FROM job_enrichment_attempts WHERE record_key = ?""", [key],
        ).fetchone()
    assert stored == (VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP, entry["entry_id"])


def cards():
    return {job["record_key"] for job in repo.load_all_jobs(RESUME)}


def physical_jobs():
    return {job["record_key"]: job for job in repo.load_all_jobs(RESUME, for_session_snapshot=True)}


def stored_actions():
    with database.get_connection() as connection:
        return dict(connection.execute("SELECT record_key, status FROM application_status").fetchall())


def effective_actions():
    with database.get_connection() as connection:
        return repo.automatic_statuses(connection)


def display_posting(key, url, *, source="linkedin", company=COMPANY, stored_key=None):
    return posting(key, source=source, company_name=company, official_job_url=url,
                   verified_posting_key=stored_key or verified_posting_key_from_url(url))


@pytest.fixture
def different_tenants(isolated_db):
    save_proven("juniper", GH, admit_board(BOARD, COMPANY))
    save_proven("copper", OTHER_GH, admit_board(OTHER_BOARD, OTHER_COMPANY), source="wellfound")


@pytest.fixture
def alias_pair(isolated_db):
    entry = admit_board(BOARD, COMPANY)
    save_proven("first", GH, entry)
    save_proven("alias", GH_ALIAS, entry, source="wellfound")
    return entry


def test_independently_proven_greenhouse_aliases_share_identity_and_one_card(alias_pair):
    with database.get_connection() as connection:
        identities = assessments.job_identities(connection)
    assert identities["first"] == identities["alias"]
    assert len(cards()) == 1


@pytest.mark.parametrize("status", ["applied", "removed"])
def test_exact_verified_alias_inherits_status_without_writing_a_second_action(alias_pair, status):
    repo.update_application_status("first", status)
    assert stored_actions() == {"first": status}
    assert effective_actions() == {"first": status, "alias": status}
    assert {job["application_status"] for job in physical_jobs().values()} == {status}


def test_different_greenhouse_tenants_keep_separate_recommendation_cards(different_tenants):
    assert cards() == {"juniper", "copper"}


def test_status_write_overlay_does_not_apply_to_another_tenant(different_tenants):
    snapshot = list(physical_jobs().values())
    change = repo.update_application_status("juniper", "applied", snapshot)
    assert stored_actions() == {"juniper": "applied"}
    unrelated = [row["application_status"] for row in change.overlays if row["record_key"] == "copper"]
    assert unrelated in ([], ["new"])


def test_automatic_and_recommendation_status_do_not_read_another_tenants_action(different_tenants):
    repo.update_application_status("juniper", "removed")
    automatic = effective_actions()
    displayed = physical_jobs()["copper"]["application_status"]
    assert (automatic, displayed) == ({"juniper": "removed", "copper": "new"}, "new")


@pytest.mark.parametrize(("left", "right"), [
    pytest.param(
        "https://careers-junipervale.icims.com/jobs/101/engineer/job",
        "https://careers-copperfinch.icims.com/jobs/101/engineer/job", id="icims-tenants"),
    pytest.param(f"https://jobs.lever.co/junipervale/{UUID}",
                 f"https://jobs.lever.co/copperfinch/{UUID}", id="lever-boards"),
    pytest.param(f"https://jobs.ashbyhq.com/junipervale/{UUID}",
                 f"https://jobs.ashbyhq.com/copperfinch/{UUID}", id="ashby-boards"),
    pytest.param("https://jobs.smartrecruiters.com/JuniperVale/101-data-engineer",
                 "https://jobs.smartrecruiters.com/CopperFinch/101-data-engineer", id="smartrecruiters-boards"),
    pytest.param(WORKDAY.format(site="External"), WORKDAY.format(site="Internal"),
                 id="workday-career-sites"),
])
def test_legacy_provider_locator_does_not_collapse_distinct_scopes(left, right):
    assert verified_posting_key_from_url(left)
    assert verified_posting_key_from_url(left) == verified_posting_key_from_url(right)
    jobs = [display_posting("a", left), display_posting("b", right, source="wellfound")]
    assert {job["record_key"] for job in repo.prepare_job_display(jobs)} == {"a", "b"}


@pytest.mark.parametrize(("left", "right"), [
    pytest.param(WORKDAY.format(site="External"),
                 WORKDAY.format(site="External").replace("junipervale", "copperfinch"), id="workday"),
    pytest.param("https://junipervale.breezy.hr/p/0123456789ab-engineer",
                 "https://copperfinch.breezy.hr/p/0123456789ab-engineer", id="breezy"),
    pytest.param(f"https://junipervale.pinpointhq.com/postings/{UUID}",
                 f"https://copperfinch.pinpointhq.com/postings/{UUID}", id="pinpoint"),
    pytest.param(f"https://ats.rippling.com/junipervale/jobs/{UUID}",
                 f"https://ats.rippling.com/copperfinch/jobs/{UUID}", id="rippling"),
])
def test_scoped_provider_keys_keep_equal_posting_ids_separate(left, right):
    jobs = [display_posting("a", left), display_posting("b", right, source="wellfound")]
    assert all(repo.trusted_display_posting_key(job) for job in jobs)
    assert {job["record_key"] for job in repo.prepare_job_display(jobs)} == {"a", "b"}


@pytest.mark.parametrize("suspect", [
    pytest.param("https://job-boards.greenhouse.io/jobs/101", id="missing-board"),
    pytest.param("https://boards-api.greenhouse.io/v1/boards/jobs/101", id="ambiguous-api-path"),
    pytest.param(BOARD + "/jobs/202?gh_jid=101", id="conflicting-path-query"),
    pytest.param("https://job-boards.greenhouse.io.invalid/junipervale/jobs/101", id="lookalike-host"),
    pytest.param(BOARD, id="generic-board"),
])
def test_unreliable_official_url_cannot_merge_with_a_specific_posting(suspect):
    jobs = [display_posting("a", GH),
            display_posting("b", suspect, source="wellfound", stored_key="greenhouse:101")]
    assert {job["record_key"] for job in repo.prepare_job_display(jobs)} == {"a", "b"}


def test_unsupported_shared_platform_cannot_supply_cross_source_scope():
    shared = "https://recruiting.ultipro.com/SharedPortal/jobs/101"
    jobs = [display_posting("a", shared), display_posting("b", shared, source="wellfound")]
    assert {job["record_key"] for job in repo.prepare_job_display(jobs)} == {"a", "b"}


@pytest.mark.grouping_off
def test_native_source_id_with_missing_ats_proof_still_shares_effective_status(isolated_db):
    seed_record("old", source_id="10001")
    seed_record("copy", source_id="10001")
    seed_record("another-source", source="wellfound", source_id="10001")
    with database.get_connection() as connection:
        connection.execute("INSERT INTO application_status (record_key, status) VALUES ('old', 'applied')")
    assert effective_actions() == {"old": "applied", "copy": "applied", "another-source": "new"}
    assert stored_actions() == {"old": "applied"}
    visible = cards()
    assert "another-source" in visible
    assert len(visible) == 2


def test_action_for_native_source_duplicate_is_stored_only_on_the_action_record(isolated_db):
    seed_record("old", source_id="10001")
    seed_record("copy", source_id="10001")
    repo.update_application_status("old", "applied")
    assert effective_actions()["copy"] == "applied"
    assert stored_actions() == {"old": "applied"}


def competing_source_group(entry):
    save_proven("a", GH, entry, source_id="10001")
    save_proven("b", OTHER_REQ, entry, source_id="10001")
    save_proven("c", OTHER_REQ, entry, source="wellfound")
    with database.get_connection() as connection:
        # Explicit ordering for the base's latest-attempt selection.
        connection.execute(
            "UPDATE job_enrichment_attempts SET last_attempted_at = ? WHERE record_key = 'b'",
            [datetime(2030, 1, 1, tzinfo=timezone.utc)],
        )


def test_competing_official_proofs_do_not_bridge_application_status(isolated_db):
    competing_source_group(admit_board(BOARD, COMPANY))
    repo.update_application_status("c", "removed")
    assert stored_actions() == {"c": "removed"}
    assert effective_actions()["a"] == "new"


def test_competing_official_proofs_remain_accessible_despite_representative_selection(isolated_db):
    competing_source_group(admit_board(BOARD, COMPANY))
    repo.update_application_status("c", "removed")
    official_urls = {job["official_job_url"] for job in physical_jobs().values()}
    displayed = cards()
    assert ({"a", "c"} - displayed, {GH, OTHER_REQ} - official_urls) == (set(), set())


def store_assessment(key):
    with database.get_connection() as connection:
        assessments.initialize(connection)
        candidate = assessments.register_candidate(connection, "Mira", "Example")
        assessments.associate_resume(connection, candidate, RESUME, confirmed=True)
        identity = assessments.scoring_identity(connection, key)
        assessment_id, inserted = assessments.append_assessment(connection, candidate, identity, score(key, h=RESUME))
        assert inserted
    return assessment_id


def assessment_rows():
    with database.get_connection() as connection:
        return connection.execute("SELECT * FROM candidate_assessments ORDER BY assessment_id").fetchall()


def test_competing_source_proofs_block_unverified_sibling_and_keep_assessment_separate(isolated_db):
    entry = admit_board(BOARD, COMPANY)
    competing_source_group(entry)
    seed_record("unverified-sibling", source_id="10001")
    saved = store_assessment("c")
    history = assessment_rows()
    with database.get_connection() as connection:
        assert assessments.scoring_identity(connection, "unverified-sibling") is None
        assert assessments.completed_record_keys(connection, RESUME) == {"b", "c"}
        # A's raw source ID alone cannot make C's posting authoritative for A.
        columns = connection.execute("SELECT * FROM job_enrichment_attempts WHERE record_key = 'c'")
        proof = dict(zip([col[0] for col in columns.description], columns.fetchone()))
        assert enrich_jobs.ownership_record_entry(proof, {"company_name": COMPANY}, GH, connection=connection) is None
    assert history[0][0] == saved
    assert assessment_rows() == history


def test_unambiguous_source_group_bridges_to_the_supported_official_identity(isolated_db):
    entry = admit_board(BOARD, COMPANY)
    seed_record("unverified-sibling", source_id="10001")
    save_proven("b", GH, entry, source_id="10001")
    save_proven("c", GH_ALIAS, entry, source="wellfound")
    store_assessment("b")
    with database.get_connection() as connection:
        assert assessments.scoring_identity(connection, "unverified-sibling") == assessments.scoring_identity(connection, "c")
        assert assessments.completed_record_keys(connection, RESUME) == {"unverified-sibling", "b", "c"}


@pytest.mark.grouping_off
@pytest.mark.parametrize(("second_status", "delay"), [
    pytest.param("removed", timedelta(minutes=1), id="later-removal"),
    pytest.param("removed", timedelta(0), id="equal-timestamps"),
    pytest.param("new", timedelta(minutes=1), id="explicit-reset"),
])
def test_conflict_does_not_pick_a_group_status_or_hide_explicit_actions(alias_pair, second_status, delay):
    save_proven("untouched", GH, alias_pair, source="lensa")
    # Invoke the production action path so the fixture distinguishes a real
    # reset from an untouched sibling without inventing persisted provenance.
    repo.update_application_status("first", "applied")
    repo.update_application_status("alias", "removed")
    if second_status == "new":
        repo.update_application_status("alias", "new")
    with database.get_connection() as connection:
        connection.execute("UPDATE application_status SET updated_at = ? WHERE record_key = 'first'", [NOW])
        connection.execute("UPDATE application_status SET updated_at = ? WHERE record_key = 'alias'", [NOW + delay])
    expected_history = {"first": "applied", "alias": second_status}
    assert stored_actions() == expected_history
    effective = effective_actions()
    untouched = physical_jobs()["untouched"]
    visible = cards()
    assert stored_actions() == expected_history
    assert (effective, untouched["application_status_scope"], {"first", "alias"} - visible) == (
        {**expected_history, "untouched": "new"}, "default", set(),
    )


@pytest.mark.grouping_off
def test_conflicting_explicit_actions_remain_accessible_in_recommendation_view(alias_pair):
    repo.update_application_status("first", "applied")
    repo.update_application_status("alias", "removed")
    assert {key: job["application_status"] for key, job in physical_jobs().items()} == {
        "first": "applied", "alias": "removed",
    }
    assert cards() == {"first", "alias"}


@pytest.mark.parametrize("different_employers", [False, True], ids=["different-requisitions", "another-employer"])
def test_same_description_keeps_distinct_postings_visible_and_independent(isolated_db, different_employers):
    entry = admit_board(BOARD, COMPANY)
    save_proven("first", GH, entry)
    if different_employers:
        # Almost the same job text but on a separate board and employer.
        seed_record("second", source="wellfound", company=OTHER_COMPANY,
                    description=DESCRIPTION.replace("warehouses", "reporting warehouses", 1))
    else:
        save_proven("second", OTHER_REQ, entry, source="wellfound")
    repo.update_application_status("first", "removed")
    assert effective_actions() == {"first": "removed", "second": "new"}
    assert cards() == {"first", "second"}


def legacy_rows():
    # Synthetic archived rows keep the historical label and specific URL but
    # lack a P1 relationship link or a direct authoritative source posting.
    with database.get_connection() as connection:
        connection.execute(
            """UPDATE job_enrichment_attempts SET
                   verified_posting_key_source = 'official_found_verified',
                   official_url_source = 'search', ownership_registry_entry_id = NULL"""
        )
        connection.execute(f"DELETE FROM {registry.ALIAS_TABLE}")
        connection.execute(f"DELETE FROM {registry.TABLE}")


def test_scoped_legacy_label_shares_effective_status_without_writing_history(alias_pair):
    legacy_rows()
    repo.update_application_status("first", "applied")
    assert stored_actions() == {"first": "applied"}
    assert physical_jobs()["first"]["official_url_status"] == "FOUND_VERIFIED"
    with database.get_connection() as connection:
        assert connection.execute(f"SELECT count(*) FROM {registry.TABLE}").fetchone() == (0,)
        assert connection.execute(f"SELECT count(*) FROM {registry.ALIAS_TABLE}").fetchone() == (0,)
    assert effective_actions() == {"first": "applied", "alias": "applied"}


def test_scoped_legacy_locator_collapses_cards_without_transferring_ownership(alias_pair):
    legacy_rows()
    assert len(cards()) == 1
    assert set(physical_jobs()) == {"first", "alias"}
    with database.get_connection() as connection:
        cursor = connection.execute("SELECT * FROM job_enrichment_attempts WHERE record_key = 'first'")
        proof = dict(zip([col[0] for col in cursor.description], cursor.fetchone()))
        assert enrich_jobs.ownership_record_entry(
            proof, {"company_name": COMPANY}, GH_ALIAS, connection=connection,
        ) is None


@pytest.mark.parametrize("invalidity", ["matched", "expired", "contradicted", "quarantined"])
def test_duplicate_reads_and_actions_cannot_grant_or_extend_ownership(alias_pair, invalidity):
    with database.get_connection() as connection:
        if invalidity == "matched":
            connection.execute(
                """UPDATE job_enrichment_attempts SET official_url_status = 'MATCHED_UNVERIFIED',
                       verified_posting_key = NULL, verified_posting_key_source = NULL,
                       verified_posting_key_trust = NULL, ownership_registry_entry_id = NULL
                   WHERE record_key = 'alias'"""
            )
        elif invalidity == "expired":
            connection.execute(f"UPDATE {registry.TABLE} SET expires_at = ?", [NOW])
        elif invalidity == "contradicted":
            connection.execute(f"UPDATE {registry.TABLE} SET validity_state = 'contradicted'")
        else:
            connection.execute(
                f"UPDATE {registry.TABLE} SET status_reason = ?, validity_state = 'contradicted'",
                [registry.QUARANTINE_REASON],
            )
        before = connection.execute(f"SELECT * FROM {registry.TABLE} ORDER BY entry_id").fetchall()
        aliases = connection.execute(f"SELECT * FROM {registry.ALIAS_TABLE} ORDER BY alias_id").fetchall()
    snapshot = list(physical_jobs().values())
    repo.update_application_status("first", "applied", snapshot)
    effective = effective_actions()
    with database.get_connection() as connection:
        assert connection.execute(f"SELECT * FROM {registry.TABLE} ORDER BY entry_id").fetchall() == before
        assert connection.execute(f"SELECT * FROM {registry.ALIAS_TABLE} ORDER BY alias_id").fetchall() == aliases
        cursor = connection.execute("SELECT * FROM job_enrichment_attempts WHERE record_key = 'alias'")
        proof = dict(zip([col[0] for col in cursor.description], cursor.fetchone()))
        assert enrich_jobs.ownership_record_entry(proof, {"company_name": COMPANY}, GH_ALIAS, connection=connection) is None
    if invalidity == "matched":
        # P11 (approved policy): the matched copy of the same requisition
        # shares the posting's status and card. Ownership stays unattested (asserted above).
        assert effective["alias"] == "applied"
        assert cards() == {"first"}


def test_cross_tenant_collision_does_not_mark_candidate_assessment_complete(different_tenants):
    saved = store_assessment("juniper")
    history = assessment_rows()
    with database.get_connection() as connection:
        completed = assessments.completed_record_keys(connection, RESUME)
        identities = assessments.job_identities(connection)
    jobs = physical_jobs()
    assert jobs["juniper"]["candidate_assessment_id"] == saved
    assert assessment_rows() == history
    assert (
        completed, identities["juniper"] == identities["copper"],
        jobs["copper"].get("candidate_assessment_id"),
    ) == ({"juniper"}, False, None)


def save_legacy_score(key, resume=RESUME):
    seed_score(dict(score(key, h=resume), model_name="model-1", prompt_version=MATCHER_PROMPT_VERSION))


def test_cross_tenant_collision_cannot_supply_a_legacy_recommendation_score(different_tenants):
    save_legacy_score("juniper")
    jobs = physical_jobs()
    assert jobs["juniper"]["ai_score"] == 95
    assert jobs["copper"]["canonical_job_key"] != jobs["juniper"]["canonical_job_key"]
    assert jobs["copper"]["ai_score"] is None


def test_cross_tenant_collision_cannot_hide_unscored_posting_from_legacy_queue(different_tenants):
    def selected():
        queue = repo.load_candidate_jobs(
            resume_hash=RESUME, model_name="model-1", limit=10,
            minimum_rule_score=0, reuse_any_model=False,
        )
        return {job["record_key"] for job in queue}

    assert selected() == {"juniper", "copper"}
    save_legacy_score("juniper")
    assert selected() == {"copper"}


def test_legacy_score_for_different_resume_cannot_supply_an_alias_score(alias_pair):
    save_legacy_score("first", resume="different-fictional-resume")
    assert all(job["ai_score"] is None for job in physical_jobs().values())


@pytest.mark.parametrize("same_scope", [False, True], ids=["different-tenants", "same-posting-alias"])
def test_activity_refresh_deduplicates_by_scoped_posting_identity(isolated_db, same_scope):
    second_url = GH_ALIAS if same_scope else OTHER_GH
    second_company = COMPANY if same_scope else OTHER_COMPANY
    jobs = [display_posting("first", GH),
            display_posting("second", second_url, source="wellfound", company=second_company)]
    companies = {GH: COMPANY, second_url: second_company}
    fetched = []

    def respond(request):
        url = str(request.url)
        fetched.append(url)
        return httpx.Response(200, text=page(company=companies[url], title=TITLE, ident="101"),
                              headers={"content-type": "text/html"})

    with database.get_connection() as connection, httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = actionability.refresh(jobs, connection, client, actionability.Settings(batch_size=10), NOW)
        cached = connection.execute("SELECT record_key FROM job_actionability ORDER BY record_key").fetchall()
    expected_urls = [GH] if same_scope else [GH, second_url]
    expected_cached = [("first",)] if same_scope else [("first",), ("second",)]
    assert (fetched, cached, result["checks"]) == (expected_urls, expected_cached, len(expected_urls))
