"""Run deterministic offline tests for GitHub Actions CI.

This repository has standalone script-style tests instead of a pytest suite.
The list below intentionally excludes manual integration probes that require
Yahoo credentials, local resume files, Playwright/browser navigation, or AI
API keys.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent

CI_TESTS = [
    "src/test_scoring_queue_guards.py",
    "src/test_description_attachment.py",
    "src/test_job_links.py",
    "src/test_connection_scoped_filters.py",
    "src/test_candidate_assessments.py",
    "src/test_scoring_diagnostics.py",
    "src/test_scoring_input_fingerprint.py",
    "src/test_eval_metrics.py",
    "src/test_evidence_checks.py",
    "src/test_v9_evidence.py",
    "src/test_v9_gemini_harness.py",
    "src/test_v9_frozen_inputs.py",
    "src/test_resolution_graph_equivalence.py",
    "src/test_status_performance.py",
    "src/test_similar_role_history.py",
    "src/test_p6c_independent_review.py",
    "src/test_actionability.py",
    "src/test_residency_eligibility.py",
    "src/test_suspicious_view_audit.py",
    "src/test_cached_fit_audit.py",
    "src/test_audit_49_scores.py",
    "src/test_promote_reviewed_49.py",
    "src/test_shared_requirement_policy.py",
    "src/test_requirement_language_regression.py",
    "src/test_description_quality.py",
    "src/test_verified_official_description.py",
    "src/test_aggregator_visibility.py",
    "src/test_ats_adapters.py",
    "src/test_ats_metadata.py",
    "src/test_audit_verified_posting_keys.py",
    "src/test_audit_linkedin_expired_descriptions.py",
    "src/test_quarantine_confirmed_linkedin_descriptions.py",
    "src/test_bebee_parser.py",
    "src/test_builtin_parser.py",
    "src/test_config.py",
    "src/test_daily_workflow_service.py",
    "src/test_enrichment_recovery.py",
    "src/test_enrichment_retrieval_policy.py",
    "src/test_employer_first_retrieval.py",
    "src/test_p1c1_pr94_interactions.py",
    "src/test_pending_verification.py",
    "src/test_main_jobs_visibility.py",
    "src/test_ats_posting_detail_fallbacks.py",
    "src/test_end_date_default.py",
    "src/test_retrieval_diagnostics.py",
    "src/test_archive_fixtures.py",
    "src/test_employer_careers.py",
    "src/test_discovery_defects.py",
    "src/test_pinpoint_rippling_ats.py",
    "src/test_p1c1_ownership_enforcement.py",
    "src/test_p1c1_review_corrections.py",
    "src/test_p1c1_independent_review.py",
    "src/test_p1c1_trust_boundary.py",
    "src/test_p1c2_ownership_registry.py",
    "src/test_p1c2_independent_review.py",
    "src/test_p1c2_independent_review_v2.py",
    "src/test_p1c2_review_corrections.py",
    "src/test_locale_career_job_detail.py",
    "src/test_database_isolation.py",
    "src/test_dice_parser.py",
    "src/test_dice_ingestion.py",
    "src/test_drain_enrichment_backlog.py",
    "src/test_enrich_jobs_official_retry.py",
    "src/test_glassdoor_parser.py",
    "src/test_indeed_parser.py",
    "src/test_job_admission.py",
    "src/test_targeted_cleanup.py",
    "src/test_public_search.py",
    "src/test_job_description_enrichment.py",
    "src/test_job_eligibility.py",
    "src/test_job_identity.py",
    "src/test_job_recommendation_service.py",
    "src/test_identity_evidence_boundary.py",
    "src/test_location_identity.py",
    "src/test_job_pipeline_state.py",
    "src/test_job_review_visibility.py",
    "src/test_p5_recommendation_link_separation.py",
    "src/test_job_title_filter.py",
    "src/test_title_filter_word_order.py",
    "src/test_jobdiva_careers_resolver.py",
    "src/test_jobleads_parser.py",
    "src/test_joblookup_parser.py",
    "src/test_jobot_parser.py",
    "src/test_jobright_parser.py",
    "src/test_jobright_card_binding.py",
    "src/test_jobright_card_binding_safety.py",
    "src/test_workflow_observability.py",
    "src/test_ladders_parser.py",
    "src/test_lensa_identity_validation.py",
    "src/test_lensa_matching.py",
    "src/test_lensa_parser.py",
    "src/test_levels_parser.py",
    "src/test_linkedin_parser.py",
    "src/test_official_job_resolver.py",
    "src/test_p6_employer_unicode_normalization.py",
    "src/test_p7_geographic_validation.py",
    "src/test_p8_linkedin_cooldown.py",
    "src/test_p9_aggregator_ownership.py",
    "src/test_p21_application_url_safety.py",
    "src/test_p10_recovery.py",
    "src/test_p16_independent_budgets.py",
    "src/test_p16_pending_paid_search.py",
    "src/test_p17_daily_queue.py",
    "src/test_p17b_resume_geography.py",
    "src/test_r01_employer_first_recovery.py",
    "src/test_joblookup_job_identity.py",
    "src/test_bulk_remove.py",
    "src/test_serper_links.py", "src/test_one_run_at_a_time.py",
    "src/test_location_order.py",
    "src/test_neighborhoods_near_home.py",
    "src/test_employer_short_name.py",
    "src/test_p15_email_ingestion.py",
    "src/test_p11_deduplication_reuse.py",
    "src/test_closed_jobs.py", "src/test_posting_check_answers.py",
    "src/test_host_pauses.py", "src/test_fewer_requests.py", "src/test_run_summary.py", "src/test_run_logs.py",
    "src/test_duplicate_jobs.py",
    "src/test_duplicate_jobs_status.py",
    "src/test_score_each_job_once.py",
    "src/test_other_copies.py",
    "src/test_title_gap_jobs.py",
    "src/test_slow_jobs_page.py",
    "src/test_score_cutoffs.py",
    "src/test_missing_requirements.py",
    "src/test_readable_copies.py", "src/test_alert_page_before_copies.py",
    "src/test_jsearch_copies.py",
    "src/test_ats_search.py",
    "src/test_ats_search_page_text.py",
    "src/test_ats_search_screen.py",
    "src/test_ats_search_sites.py",
    "src/test_company_pages.py", "src/test_same_company_page.py", "src/test_email_alert_layouts.py",
    "src/test_company_posting_button.py", "src/test_employer_page_link.py", "src/test_same_opening.py", "src/test_j40_link_review.py",
    "src/test_hybrid_and_remote_locations.py",
    "src/test_rescore_after_wrong_description.py",
    "src/test_guessed_board_identity.py",
    "src/test_more_job_boards.py",
    "src/test_recognise_more_job_sites.py",
    "src/test_workday_company_names.py",
    "src/test_readable_run_logs.py",
    "src/test_run_logs_far_title_sites_code.py",
    "src/test_right_pages_refused.py",
    "src/test_named_company_website.py",
    "src/test_named_careers_page.py",
    "src/test_embedded_job_boards.py",
    "src/test_run_log_button_and_summary.py",
    "src/test_state_limits.py",
    "src/test_daily_run_fixes.py",
    "src/test_jobs_search_and_remote_copies.py",
    "src/test_pagination.py",
    "src/test_recommendation_repository.py",
    "src/test_remotehunter_parser.py",
    "src/test_resume_matcher_validation.py",
    "src/test_streamlit_labels.py",
    "src/test_verified_posting_identity.py",
    "src/test_verified_display_deduplication.py",
    "src/test_verified_identity_persistence.py",
    "src/test_verified_identity_recovery.py",
    "src/test_welcometothejungle_parser.py",
    "src/test_wellfound_parser.py",
    "src/test_ziprecruiter_parser.py",
]

# These modules use pytest fixtures and parametrization. The deterministic
# pytest run executes them in full.
PYTEST_ONLY = {
    "src/test_consolidated_workflow.py",
    "src/test_combined_work_mode.py",
    "src/test_california_jobs.py",
    "src/test_california_city_names.py",
    "src/test_far_jobs_hidden.py",
    "src/test_far_jobs_not_searched.py",
    "src/test_title_gap_jobs_not_scored.py",
    "src/test_ashby_workplace_type.py",
    "src/test_icims_results_frame.py",
    "src/test_p2_p3a_dispatch_membership.py",
    "src/test_ingestion_persistence_boundaries.py",
    "src/test_p2_p3a_enrichment_queue.py",
    "src/test_p5b_duplicate_identity.py",
    "src/test_p5c1_independent_review.py",
    "src/test_p5c1_posting_association.py",
    "src/test_p5c2_status_conflicts.py",
    "src/test_p6b_similar_role_history.py",
    "src/test_p6c_history_integration.py",
}


MANUAL_ONLY = {
    # Requires Yahoo credentials and reads live Glassdoor alert emails.
    "src/test_glassdoor_reader.py": "manual Yahoo mailbox reader",
    # Requires a live Lensa URL and Playwright browser navigation.
    "src/test_lensa_resolver.py": "manual Playwright/live Lensa resolver",
    # Requires Yahoo credentials and captures a live LinkedIn email fixture.
    "src/test_linkedin_reader.py": "manual Yahoo mailbox reader",
    # Requires a user-supplied local PDF or DOCX resume.
    "src/test_resume_extractor.py": "manual local resume file CLI",
    # Requires a local resume and an authenticated AI API call.
    "src/test_resume_profiler.py": "manual AI profile CLI requiring a resume/API key",
    # Requires Yahoo credentials and connects to live IMAP folders.
    "src/test_yahoo_connection.py": "manual Yahoo IMAP credential check",
    # Requires Yahoo credentials and reads live Indeed alert emails.
    "src/test_yahoo_reader.py": "manual Yahoo mailbox reader",
    # Requires Yahoo credentials and captures a live ZipRecruiter email fixture.
    "src/test_ziprecruiter_reader.py": "manual Yahoo mailbox reader",
}


def validate_test_inventory() -> None:
    """Require an execution mode for every src/test_*.py module."""
    discovered = {
        path.as_posix()
        for path in sorted((REPO_ROOT / "src").glob("test_*.py"))
    }
    discovered = {
        str(Path(path).relative_to(REPO_ROOT))
        if Path(path).is_absolute()
        else path
        for path in discovered
    }
    classified = set(CI_TESTS) | set(MANUAL_ONLY) | PYTEST_ONLY
    unclassified = sorted(discovered - classified)
    missing = sorted(classified - discovered)

    if unclassified or missing:
        if unclassified:
            print("Unclassified test files:")
            for path in unclassified:
                print(f" - {path}")

        if missing:
            print("Classified test files missing from repository:")
            for path in missing:
                print(f" - {path}")

        raise SystemExit(1)


def isolated_database_environment(environment: dict[str, str], scratch_dir: str) -> dict[str, str]:
    """Script tests never open data/jobs.duckdb: keep an explicit override
    (CI sets one) or use a disposable path, and make src.database fail closed."""
    if not environment.get("JOB_INTELLIGENCE_DB_PATH", "").strip():
        environment["JOB_INTELLIGENCE_DB_PATH"] = str(Path(scratch_dir) / "jobs.duckdb")
    environment["JOB_INTELLIGENCE_FORBID_DEFAULT_DB"] = "1"
    return environment


# These regression modules use pytest fixtures and parametrized tests.
PYTEST_IN_LEGACY = {
    "src/test_enrichment_retrieval_policy.py",
    "src/test_employer_first_retrieval.py",
    "src/test_p6_employer_unicode_normalization.py",
    "src/test_p7_geographic_validation.py",
    "src/test_p8_linkedin_cooldown.py",
    "src/test_p9_aggregator_ownership.py",
    "src/test_p21_application_url_safety.py",
    "src/test_p10_recovery.py",
    "src/test_p16_independent_budgets.py",
    "src/test_p16_pending_paid_search.py",
    "src/test_p17_daily_queue.py",
    "src/test_p17b_resume_geography.py",
    "src/test_r01_employer_first_recovery.py",
    "src/test_joblookup_job_identity.py",
    "src/test_bulk_remove.py",
    "src/test_serper_links.py", "src/test_one_run_at_a_time.py",
    "src/test_location_order.py",
    "src/test_neighborhoods_near_home.py",
    "src/test_employer_short_name.py",
    "src/test_p15_email_ingestion.py",
    "src/test_p11_deduplication_reuse.py",
    "src/test_closed_jobs.py", "src/test_posting_check_answers.py",
    "src/test_host_pauses.py", "src/test_fewer_requests.py", "src/test_run_summary.py", "src/test_run_logs.py",
    "src/test_duplicate_jobs.py",
    "src/test_duplicate_jobs_status.py",
    "src/test_score_each_job_once.py",
    "src/test_other_copies.py",
    "src/test_title_gap_jobs.py",
    "src/test_slow_jobs_page.py",
    "src/test_score_cutoffs.py",
    "src/test_missing_requirements.py",
    "src/test_readable_copies.py", "src/test_alert_page_before_copies.py",
    "src/test_jsearch_copies.py",
    "src/test_ats_search.py",
    "src/test_ats_search_page_text.py",
    "src/test_ats_search_screen.py",
    "src/test_ats_search_sites.py",
    "src/test_company_pages.py", "src/test_same_company_page.py", "src/test_email_alert_layouts.py",
    "src/test_company_posting_button.py", "src/test_employer_page_link.py", "src/test_same_opening.py", "src/test_j40_link_review.py",
    "src/test_hybrid_and_remote_locations.py",
    "src/test_title_filter_word_order.py",
    "src/test_rescore_after_wrong_description.py",
    "src/test_guessed_board_identity.py",
    "src/test_more_job_boards.py",
    "src/test_recognise_more_job_sites.py",
    "src/test_workday_company_names.py",
    "src/test_readable_run_logs.py",
    "src/test_run_logs_far_title_sites_code.py",
    "src/test_right_pages_refused.py",
    "src/test_named_company_website.py",
    "src/test_named_careers_page.py",
    "src/test_embedded_job_boards.py",
    "src/test_run_log_button_and_summary.py",
    "src/test_jobs_search_and_remote_copies.py",
    "src/test_p1c1_pr94_interactions.py",
    "src/test_jobright_card_binding.py",
    "src/test_jobright_card_binding_safety.py",
    "src/test_workflow_observability.py",
    # These hold tests marked grouping_off, which conftest.py applies.
    "src/test_actionability.py",
    "src/test_aggregator_visibility.py",
    "src/test_candidate_assessments.py",
    "src/test_description_attachment.py",
    "src/test_employer_careers.py",
    "src/test_enrich_jobs_official_retry.py",
    "src/test_enrichment_recovery.py",
    "src/test_main_jobs_visibility.py",
    "src/test_p1c1_independent_review.py",
    "src/test_p1c1_ownership_enforcement.py",
    "src/test_p1c1_review_corrections.py",
    "src/test_p1c1_trust_boundary.py",
    "src/test_p1c2_independent_review.py",
    "src/test_p1c2_independent_review_v2.py",
    "src/test_p1c2_ownership_registry.py",
    "src/test_p1c2_review_corrections.py",
    "src/test_recommendation_repository.py",
    "src/test_residency_eligibility.py",
    "src/test_state_limits.py",
    "src/test_daily_run_fixes.py",
    "src/test_scoring_input_fingerprint.py",
    "src/test_scoring_queue_guards.py",
    "src/test_status_performance.py",
    "src/test_suspicious_view_audit.py",
}


def run_test(test_path: str, scratch_dir: str) -> None:
    print(f"\n=== Running {test_path} ===", flush=True)
    environment = isolated_database_environment(os.environ.copy(), scratch_dir)
    environment["PYTHONPATH"] = str(REPO_ROOT)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["RUN_LIVE_EMAIL_TESTS"] = "0"
    environment["SERPER_API_KEY"] = ""  # Offline fixtures must not use local credentials.
    environment["TAVILY_API_KEY"] = ""
    environment["JSEARCH_API_KEY"] = ""
    # Legacy HTML search fixtures opt in to DDG explicitly; production never does.
    environment["PUBLIC_SEARCH_PROVIDER"] = "duckduckgo"

    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", test_path]
        if test_path in PYTEST_IN_LEGACY else [sys.executable, test_path],
        cwd=REPO_ROOT,
        env=environment,
        check=True,
    )


def main() -> None:
    validate_test_inventory()

    print("Covered by the deterministic pytest run:")
    for path in sorted(PYTEST_ONLY):
        print(f" - {path}")

    print("Excluded from deterministic CI:")
    for path, reason in sorted(MANUAL_ONLY.items()):
        print(f" - {path}: {reason}")

    with tempfile.TemporaryDirectory(prefix="job-ci-tests-") as scratch_dir:
        for test_path in CI_TESTS:
            run_test(test_path, scratch_dir)

    print("\nAll deterministic offline CI tests passed.")


if __name__ == "__main__":
    main()
