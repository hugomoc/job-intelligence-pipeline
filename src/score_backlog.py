"""CLI workflow for catching up unscored jobs for a cached resume.

This is the non-Streamlit path for morning/backlog runs. It reuses the cached
structured profile for screening and contact-redacted original resume text for
fit scoring, then refreshes dbt analytics when new scores are saved.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass

from src.ai.resume_matcher import (
    MATCHER_PROMPT_VERSION,
    ResumeMatcherError,
    get_openai_model_name,
    is_gemini_daily_quota_error,
    score_resume_against_job,
    score_resume_against_job_openai,
)
from src.ai.resume_profiler import get_model_name
from src.repositories.recommendation_repository import (
    count_cached_canonical_scores,
    load_candidate_jobs,
)
from src.scoring_diagnostics import log_scoring_failure, log_scoring_skip, exhausted_gemini_503, log_job_identity
from src.database import get_connection
from src.job_screening import (
    ScreeningBudget,
    screen_unscreened_jobs,
    screening_failed_for_job,
    screening_status_line,
)
from src.score_jobs_ai import (
    initialize_ai_tables,
    load_cached_profile,
    load_cached_resume_text,
    save_job_score,
)
from src.ui.job_recommendation_service import run_dbt_build


@dataclass(frozen=True)
class BacklogSummary:
    resume_hash: str
    model_name: str
    candidates_selected: int
    already_scored: int
    scores_saved: int
    jobs_failed: int
    gemini_scores_saved: int
    openai_scores_saved: int
    quota_exhausted: bool
    dbt_was_run: bool
    jobs_skipped: int = 0
    screening_failures: int = 0
    screening_limit: int = 0
    screening_attempts: int = 0
    screening_decisions_saved: int = 0
    saved_record_keys: tuple[str, ...] = ()


def is_quota_exhausted(error: ResumeMatcherError) -> bool:
    """Return true only for explicit Gemini daily quota exhaustion."""
    return is_gemini_daily_quota_error(error)


def is_openai_quota_exhausted(error: ResumeMatcherError) -> bool:
    error_message = str(error)

    return (
        "insufficient_quota" in error_message
        or (
            "429" in error_message
            and "quota" in error_message.casefold()
            and "openai" in error_message.casefold()
        )
    )


def should_switch_to_openai(error: ResumeMatcherError) -> bool:
    """Use OpenAI when Gemini cannot handle the request.

    Quota exhaustion is the common case, but Gemini can also reject the
    project with permission errors. In either case, keeping the backlog moving
    is better than failing every selected job.
    """
    error_message = str(error)

    return (
        is_quota_exhausted(error)
        or exhausted_gemini_503(error)
        or "PERMISSION_DENIED" in error_message
        or "denied access" in error_message.casefold()
    )


def load_latest_resume_hash(model_name: str) -> str | None:
    """Return the newest cached resume regardless of profiling model."""
    initialize_ai_tables()

    with get_connection() as connection:
        result = connection.execute(
            """
            SELECT resume_hash
            FROM resume_profiles
            ORDER BY created_at DESC NULLS LAST
            LIMIT 1
            """
        ).fetchone()

    if not result:
        return None

    return str(result[0])


from src.workflow_observability import cli, stage, stage_counts


@stage("scoring")
def score_backlog(
    resume_hash: str | None,
    limit: int,
    minimum_rule_score: int,
    record_keys: tuple[str, ...] | None = None,
    screening_budget: ScreeningBudget | None = None,
) -> BacklogSummary:
    """Run (capped) eligibility screening and full scoring for a batch of jobs.

    Screening is bounded by ``screening_budget`` or, by default, the validated
    SCREENING_MAX_PER_RUN setting (default 0), independently of ``limit``.
    """
    # Validate before any provider or database work.
    screening_budget = ScreeningBudget.from_config() if screening_budget is None else screening_budget
    initialize_ai_tables()

    model_name = get_model_name()
    selected_resume_hash = resume_hash or load_latest_resume_hash(
        model_name=model_name,
    )

    from src.candidate_assessments import latest_candidate_resume
    with get_connection() as connection:
        selected_resume_hash = latest_candidate_resume(connection, selected_resume_hash)

    if selected_resume_hash is None:
        raise ValueError(
            "No cached resume profile was found. Upload a resume in "
            "Streamlit once before running the backlog scorer."
        )

    resume_profile = load_cached_profile(
        resume_hash=selected_resume_hash,
        model_name=model_name,
    )

    if resume_profile is None:
        fallback_resume_hash = load_latest_resume_hash(
            model_name=model_name,
        )

        if (
            fallback_resume_hash
            and fallback_resume_hash != selected_resume_hash
        ):
            print(
                "Selected resume profile was not found. "
                "Using the latest cached resume profile."
            )
            selected_resume_hash = fallback_resume_hash
            resume_profile = load_cached_profile(
                resume_hash=selected_resume_hash,
                model_name=model_name,
            )

        if resume_profile is None:
            raise ValueError(
                "No cached resume profile was found for the selected resume. "
                "Upload the resume in Streamlit once before running the backlog scorer."
            )

    resume_text = load_cached_resume_text(
        selected_resume_hash
    )

    if resume_text is None:
        raise ValueError(
            "The cached resume predates exact-resume scoring. "
            "Upload the resume in Streamlit once to cache contact-redacted "
            "resume text before scoring new jobs."
        )

    already_scored = count_cached_canonical_scores(
        resume_hash=selected_resume_hash,
        model_name=model_name,
        prompt_version=MATCHER_PROMPT_VERSION,
        reuse_any_model=True,
    )

    from src import run_journal, run_journal_steps     # readable run logs (J-07), reporting only
    with run_journal.ai_purpose("eligibility screening"):
        screening_summary = screen_unscreened_jobs(
            resume_hash=selected_resume_hash,
            resume_profile=resume_profile,
            limit=limit,
            model_name=model_name,
            **({"record_keys": record_keys} if record_keys is not None else {}),
            budget=screening_budget,
        )
    screening_attempts = getattr(screening_summary, "attempts", 0)
    screening_saved = getattr(screening_summary, "screened", 0)
    print(screening_status_line(screening_budget.limit,
                                screening_attempts if isinstance(screening_attempts, int) else 0,
                                screening_saved if isinstance(screening_saved, int) else 0))

    if screening_summary.screened:
        print(
            "Eligibility screening summary: "
            f"{screening_summary.eligible} eligible, "
            f"{screening_summary.needs_description} need description, "
            f"{screening_summary.excluded} excluded."
        )

    candidate_jobs = load_candidate_jobs(
        resume_hash=selected_resume_hash,
        model_name=model_name,
        limit=limit,
        minimum_rule_score=minimum_rule_score,
        prompt_version=MATCHER_PROMPT_VERSION,
        reuse_any_model=True,
        **({"record_keys": record_keys} if record_keys is not None else {}),
    )

    scores_saved = 0
    saved_record_keys: list[str] = []
    jobs_skipped = 0
    failed_screen_keys = getattr(screening_summary, "failed_record_keys", ())
    screening_failures = len(failed_screen_keys) if isinstance(failed_screen_keys,(tuple,list,set,frozenset)) else 0
    print(f"Eligibility screening failures: {screening_failures}")
    jobs_failed = 0
    gemini_scores_saved = 0
    openai_scores_saved = 0
    quota_exhausted = False
    use_openai_fallback = False

    last_position = 0
    journal_job = None
    purpose = run_journal._PURPOSE.set("fit score")
    for index, job in enumerate(candidate_jobs, start=1):
        last_position = index
        if journal_job is not None:
            run_journal.clear_job(journal_job)
        journal_job = run_journal.set_job(job)
        from src.candidate_assessments import scoring_claim
        if screening_failed_for_job(screening_summary, job):
            jobs_skipped += 1
            stage_counts("scoring", screening_skip=1)
            log_scoring_skip(job,index,len(candidate_jobs),"screening_failed_this_execution")
            continue
        claim_details = {}
        with scoring_claim(selected_resume_hash, job, details=claim_details) as acquired:
            if not acquired:
                jobs_skipped += 1
                stage_counts("scoring", claim_skip=1)
                log_scoring_skip(job,index,len(candidate_jobs),claim_details.get("reason", "candidate_already_completed_or_claimed"),claim_details)
                continue
            title = job.get("title") or "Untitled job"
            company = job.get("company_name") or "Unknown company"

            print(
                f"Scoring {index}/{len(candidate_jobs)}: "
                f"{title} | {company}"
            )
            run_journal_steps.scoring_turn(job, index, len(candidate_jobs))

            log_job_identity(job, claim_details)
            try:
                if use_openai_fallback:
                    stage_counts("scoring", assessment_requests=1)
                    match = score_resume_against_job_openai(
                        resume_profile=resume_profile,
                        resume_text=resume_text,
                        job=job,
                        model_name=get_openai_model_name(),
                    )
                else:
                    stage_counts("scoring", assessment_requests=1)
                    match = score_resume_against_job(
                        resume_profile=resume_profile,
                        resume_text=resume_text,
                        job=job,
                        model_name=model_name,
                    )

            except ResumeMatcherError as error:
                log_scoring_failure(job, index, len(candidate_jobs),
                                    "OpenAI" if use_openai_fallback else "Gemini", error)

                if should_switch_to_openai(error):
                    if is_quota_exhausted(error):
                        quota_exhausted = True
                        print(
                            "Gemini quota is exhausted. "
                            "Switching to OpenAI fallback."
                        )
                    else:
                        print(
                            "Gemini is unavailable for scoring. "
                            "Switching to OpenAI fallback."
                        )

                    use_openai_fallback = True

                    try:
                        stage_counts("scoring", assessment_requests=1)
                        match = score_resume_against_job_openai(
                            resume_profile=resume_profile,
                            resume_text=resume_text,
                            job=job,
                            model_name=get_openai_model_name(),
                        )

                    except ResumeMatcherError as fallback_error:
                        log_scoring_failure(job, index, len(candidate_jobs), "OpenAI", fallback_error)
                        jobs_failed += 1
                        run_journal_steps.not_scored(job, "the AI calls failed (Gemini, then OpenAI)",
                                                     result=run_journal.FAILED)
                        print(
                            "OpenAI fallback also failed for this job."
                        )

                        if is_openai_quota_exhausted(
                            fallback_error
                        ):
                            print(
                                "OpenAI quota is exhausted. "
                                "Stopping the remaining backlog scoring requests."
                            )
                            break

                        continue

                    save_job_score(
                        resume_hash=selected_resume_hash,
                        match=match,
                    )
                    scores_saved += 1
                    saved_record_keys.append(job["record_key"])
                    if match.recommendation in {"apply","review","skip"}:
                        stage_counts("scoring", **{match.recommendation:1})
                    elif match.recommendation == "consider":
                        stage_counts("scoring", review=1)
                    openai_scores_saved += 1
                    run_journal_steps.scored(job, match, "OpenAI, after Gemini failed")

                    print(
                        "Saved fallback score: "
                        f"{match.overall_score}% "
                        f"{match.recommendation.upper()} "
                        f"({match.analysis.confidence} confidence)"
                    )

                    continue

                if (
                    use_openai_fallback
                    and is_openai_quota_exhausted(error)
                ):
                    jobs_failed += 1
                    run_journal_steps.not_scored(job, "the OpenAI quota is used up", result=run_journal.FAILED)
                    print(
                        "OpenAI quota is exhausted. "
                        "Stopping the remaining backlog scoring requests."
                    )
                    break

                jobs_failed += 1
                run_journal_steps.not_scored(job, "the AI call failed", result=run_journal.FAILED)
                continue

            save_job_score(
                resume_hash=selected_resume_hash,
                match=match,
            )
            scores_saved += 1
            saved_record_keys.append(job["record_key"])
            if match.recommendation in {"apply","review","skip"}:
                stage_counts("scoring", **{match.recommendation:1})
            elif match.recommendation == "consider":
                stage_counts("scoring", review=1)

            if use_openai_fallback:
                openai_scores_saved += 1
            else:
                gemini_scores_saved += 1
            run_journal_steps.scored(job, match, "OpenAI" if use_openai_fallback else "Gemini")

            print(
                "Saved score: "
                f"{match.overall_score}% "
                f"{match.recommendation.upper()} "
                f"({match.analysis.confidence} confidence)"
            )

    if journal_job is not None:
        run_journal.clear_job(journal_job)
    run_journal._PURPOSE.reset(purpose)
    for index, job in enumerate(candidate_jobs[last_position:], start=last_position+1):
        jobs_skipped += 1
        stage_counts("scoring", provider_stop=1)
        log_scoring_skip(job,index,len(candidate_jobs),"not_attempted_provider_stop")
    print(f"Scoring outcomes: selected={len(candidate_jobs)}; saved={scores_saved}; failed={jobs_failed}; skipped={jobs_skipped}; screening_failures={screening_failures}")
    dbt_was_run = False

    if scores_saved:
        print("Refreshing dbt analytics...")
        with run_journal.in_step("14-finish"):
            run_journal.step_note("dbt refresh starts: new scores were saved.")
            try:
                run_dbt_build()
            except Exception as error:
                run_journal.error(error, what="the dbt refresh failed", job={}, caught=False)
                raise
            run_journal.step_note("dbt refresh done.")
        dbt_was_run = True

    return BacklogSummary(
        resume_hash=selected_resume_hash,
        model_name=model_name,
        candidates_selected=len(candidate_jobs),
        already_scored=already_scored,
        scores_saved=scores_saved,
        saved_record_keys=tuple(saved_record_keys),
        jobs_failed=jobs_failed,
        gemini_scores_saved=gemini_scores_saved,
        openai_scores_saved=openai_scores_saved,
        quota_exhausted=quota_exhausted,
        dbt_was_run=dbt_was_run,
        jobs_skipped=jobs_skipped,
        screening_failures=screening_failures,
        screening_limit=screening_budget.limit,
        screening_attempts=screening_attempts if isinstance(screening_attempts, int) else 0,
        screening_decisions_saved=screening_saved if isinstance(screening_saved, int) else 0,
    )


@cli("scoring")
def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Resume AI scoring for unscored jobs using an existing "
            "cached resume profile."
        )
    )
    parser.add_argument(
        "--resume-hash",
        required=False,
        help=(
            "Resume hash for a profile already cached by Streamlit. "
            "Defaults to the latest cached profile."
        ),
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum number of unscored jobs to attempt. Default: 20.",
    )
    parser.add_argument(
        "--min-rule-score",
        type=int,
        default=35,
        help="Minimum rule-match score to include. Default: 35.",
    )

    arguments = parser.parse_args()

    if arguments.limit < 1:
        print("--limit must be at least 1.")
        raise SystemExit(1)

    if not 0 <= arguments.min_rule_score <= 100:
        print("--min-rule-score must be between 0 and 100.")
        raise SystemExit(1)

    try:
        summary = score_backlog(
            resume_hash=arguments.resume_hash,
            limit=arguments.limit,
            minimum_rule_score=arguments.min_rule_score,
        )
    except Exception as error:
        print(f"Backlog scoring could not start: {error}")
        raise SystemExit(1) from error

    print("")
    print("Backlog scoring summary")
    print(f"Model: {summary.model_name}")
    print(f"Already scored before this run: {summary.already_scored}")
    print(f"Candidates selected: {summary.candidates_selected}")
    print(f"New scores saved: {summary.scores_saved}")
    print(f"Gemini scores saved: {summary.gemini_scores_saved}")
    print(f"OpenAI scores saved: {summary.openai_scores_saved}")
    print(f"Jobs failed: {summary.jobs_failed}")
    print(f"Jobs skipped: {summary.jobs_skipped}")
    print(f"Eligibility screening failures: {summary.screening_failures}")
    print(screening_status_line(summary.screening_limit, summary.screening_attempts,
                                summary.screening_decisions_saved))
    print(f"Quota exhausted: {summary.quota_exhausted}")
    print(f"dbt build run: {summary.dbt_was_run}")


if __name__ == "__main__":
    main()
