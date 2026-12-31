"""Streamlit entrypoint for the daily job-intelligence workflow.

This file should stay presentation-focused: collect user input, call service
functions, and render results. Database queries, email ingestion, enrichment,
and AI scoring live in src/ so they can be tested without Streamlit.
"""

from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import date, timedelta
import gc
from html import escape

import streamlit as st
from streamlit.runtime.scriptrunner import StopException

from src.enrich_jobs import DEFAULT_ENRICHMENT_LIMIT
from src.residency_eligibility import effective_recommendation, residency_restriction
from src.repositories.recommendation_repository import (
    derive_fit_priority,
    load_all_jobs,
    load_pipeline_operation_metrics,
    resolve_display_resume_hash,
    update_application_status,
)
from src.resume.extractor import ResumeExtractionError, create_resume_hash
from src.scoring_run_repository import load_latest_completed_ingestion_run, load_latest_scoring_run
from src.ui.date_filters import (apply_latest_ingestion_end_date, pacific_date, pacific_today,
    TITLE_FIT_LABELS, matches_title_categories)
from src.ui.daily_workflow_service import (
    DailyWorkflowError,
    all_unscored_choice_label,
    all_unscored_max_attempts,
    load_scoring_backlog_status,
    requested_score_limit,
    run_description_enrichment,
    run_email_ingestion,
    run_job_board_search,
    run_missing_requirements_check,
    run_unscored_job_backlog,
)
from src.job_screening import (
    SCREENING_MAX_PER_RUN_ENV,
    ScreeningConfigurationError,
    screening_max_per_run,
    screening_status_line,
)
from src.ui.job_recommendation_service import (
    JobRecommendationServiceError,
    prepare_resume_upload,
    process_resume_upload,
)
from src import closed_jobs, missing_requirements, run_lock, run_summary, text_results
from src.database import database_kept_open, locked_message, wait_for_lock
from src.ui.job_copies import (LINK_WARNING, applied_note, closed_note, job_sources, matches_status, render_copies, render_repeats,
    far_note, hide_far_jobs, render_waiting, split_jobs)
from src.score_labels import TITLE_GAP
from src.ats_search import nice_to_have, page_text
from src.ats_search.boards import SITES as SEARCHED_SITES
from src.ui import job_board_search
from src.ui.job_links import select_job_open_target
from src.ui.job_pipeline_state import derive_job_pipeline_state, with_scoring_queue_membership
from src.ui.job_visibility import (
    REVIEW_BUCKET_LOW_FIT,
    REVIEW_BUCKET_NEEDS_REVIEW,
    REVIEW_BUCKET_RECOMMENDED,
    REVIEW_FILTER_ALL_RELEVANT,
    REVIEW_FILTER_OPTIONS,
    JOB_STATE_UNVERIFIED_SCORED,
    count_job_review_buckets,
    job_card_state,
    filter_jobs_by_review_filter,
)
from src.ui.pagination import PAGE_SIZE_OPTIONS, paginate_items
from src.enrichment.queue_coverage import something_failed, status_text
from src.ui import bulk_remove, job_search, run_logs
from src.enrichment import company_pages, jsearch_copies
from src.enrichment.readable_copies import DESCRIPTION_NOTES
from src.ui.pending_verification import description_evidence_label
from src.ui.job_visibility import is_employer_verified
from src.work_location import GROUP_NAMES, ORDERED_GROUPS, WORK_TYPES, outside_accepted
from src.description_attachment import (
    attachment_form_mode,
    save_attached_description,
    superseded_after_scoring,
    undo_attached_description,
    validate_pasted_description,
)

from src.ui.jobs_snapshot import (
    invalidate_data, jobs_snapshot, display_snapshot, scoring_snapshot,
    patch_status, apply_closed_change, actionability_saved, load_similar_role_history, operation_snapshot, similar_role_summaries,
)


def refresh_jobs_view():
    invalidate_data(st.session_state, "explicit refresh")
    st.session_state["show_saved_jobs"] = True


def change_application_status(record_key, status):
    try:
        patch_status(st.session_state, record_key, status, update_application_status)
    except Exception:
        # On an uncertain persistence error, reconstruct once rather than leave
        # potentially stale status in the view. No network check is requested.
        invalidate_data(st.session_state, "status persistence error")
        st.session_state["status_change_error"] = "Could not update application status. Please retry."


def change_closed(work, *args, title=None):
    """Closed, Not closed and Undo: one save for the whole job, then the view is patched."""
    st.session_state.pop("closed_result", None)
    try:
        change = apply_closed_change(st.session_state, work(*args))
    except Exception:
        invalidate_data(st.session_state, "closed mark persistence error")
        st.session_state["status_change_error"] = "Could not save the closed mark. Please retry."
        return
    if title:
        st.session_state["closed_result"] = {"title": title, "change": change}


def show_closed_result():
    result = st.session_state.get("closed_result")
    if not result:
        return
    message, undo = st.columns([5, 1], vertical_alignment="center")
    if not result["change"].saved:
        message.info(f"{result['title']} stays Applied. It was not marked closed.")
        return
    message.success(f"{result['title']} marked closed. It moved to the Closed filter.")
    undo.button("Undo", key="closed-undo", on_click=change_closed,
                args=(closed_jobs.undo_mark, result["change"]), width="stretch")


def separate_copy(record_key):
    from src import job_groups
    job_groups.separate(record_key)
    invalidate_data(st.session_state, "copy separated from its job")


def remove_company_pair(company_a, company_b):
    from src import job_groups
    job_groups.remove_company_pair(company_a, company_b)
    invalidate_data(st.session_state, "company pair removed")


def repeats_snapshot():
    """The stored groups, read once per change of the jobs snapshot."""
    version = st.session_state.get("jobs_snapshot_version", 0)
    cached = st.session_state.get("repeats_snapshot")
    if cached is None or cached["version"] != version:
        from src import job_groups
        from src.database import get_connection
        with get_connection() as connection:
            cached = {"version": version, "jobs": job_groups.repeats(connection),
                      "pairs": job_groups.company_pairs(connection), "unproven": job_groups.unproven_links(connection)}
        st.session_state["repeats_snapshot"] = cached
    return cached


def enrichment_queue_statistics(limit, retry_failed, recent_hidden):
    """The Operations tab's queue counts, read once per change of the data."""
    from src.ui.daily_workflow_service import load_daily_enrichment_plan
    queue_key = (st.session_state.get("resume_hash"),
                 st.session_state.get("dataset_version", 0), limit,
                 retry_failed, recent_hidden, date.today())
    cached_queue = st.session_state.get("daily_enrichment_queue")
    if cached_queue is None or cached_queue["key"] != queue_key:
        _, queue_stats = load_daily_enrichment_plan(
            limit=limit, resume_hash=st.session_state.get("resume_hash"),
            retry_failed=retry_failed,
            recent_hidden_days=5 if recent_hidden else None,
        )
        cached_queue = {"key": queue_key, "statistics": queue_stats}
        st.session_state["daily_enrichment_queue"] = cached_queue
    return cached_queue["statistics"]


LATEST_INGESTION_RUN_CACHE_KEY = "latest_completed_ingestion_run_cache"


def latest_completed_ingestion_run():
    """One small query per session dataset version, not per rerun.

    The cache is dropped after a successful "Run daily" so End date advances.
    """
    version = st.session_state.get("dataset_version", 0)
    cached = st.session_state.get(LATEST_INGESTION_RUN_CACHE_KEY)
    if cached is None or cached["version"] != version:
        cached = {"version": version, "run": load_latest_completed_ingestion_run()}
        st.session_state[LATEST_INGESTION_RUN_CACHE_KEY] = cached
    return cached["run"]


def manual_rescore(record_key):
    from src.ui.job_recommendation_service import rescore_saved_job
    try:
        rescore_saved_job(record_key, st.session_state.get('resume_hash'))
        invalidate_data(st.session_state, 'manual rescore completed')
    except Exception:
        st.error('Rescore failed. The previous saved assessment is unchanged.')


def attach_text_key(record_key):
    return f"attach-text-{record_key}"


def attach_message_key(record_key):
    return f"attach-message-{record_key}"


def attach_warning_key(record_key):
    return f"attach-warning-{record_key}"


def save_description_attachment(record_key, title=None, company=None):
    """Validate the submitted form value, then save without AI or network calls."""
    submitted = st.session_state.get(attach_text_key(record_key), "")
    validation = validate_pasted_description(submitted, title=title, company=company)
    if not validation.accepted:
        st.session_state[attach_message_key(record_key)] = ("error", validation.reason)
        return
    try:
        outcome = save_attached_description(
            record_key, submitted, resume_hash=st.session_state.get("resume_hash"))
    except Exception:
        st.session_state[attach_message_key(record_key)] = (
            "error", "The description could not be saved. Nothing was changed.")
        return
    kind = {"saved": "success", "unchanged": "info"}.get(outcome.status, "error")
    st.session_state[attach_message_key(record_key)] = (kind, outcome.message)
    if outcome.status == "saved":
        # Forms submit the latest text in the same click; retain nonblocking
        # wrong-job warnings after clearing the text area on success.
        warning = outcome.warning or validation.warning
        if warning:
            st.session_state[attach_warning_key(record_key)] = warning
        st.session_state[attach_text_key(record_key)] = ""
        invalidate_data(st.session_state, "description attached")


def undo_description_attachment(record_key):
    try:
        outcome = undo_attached_description(record_key, resume_hash=st.session_state.get("resume_hash"))
    except Exception:
        st.session_state[attach_message_key(record_key)] = (
            "error", "Undo failed. Nothing was changed.")
        return
    st.session_state[attach_message_key(record_key)] = (
        "success" if outcome.status == "undone" else "error", outcome.message)
    if outcome.status == "undone":
        invalidate_data(st.session_state, "description attachment undone")


def render_attach_description(job: dict, mode: str) -> None:
    """V1 form: New, unscored jobs without a complete description (or your own paste)."""
    record_key = job["record_key"]
    label = "Attach description" if mode == "attach" else "Replace pasted description"
    with st.expander(label, expanded=bool(st.session_state.get(attach_message_key(record_key)))):
        message = st.session_state.pop(attach_message_key(record_key), None)
        if message:
            getattr(st, message[0])(message[1])
        warning = st.session_state.pop(attach_warning_key(record_key), None)
        if warning:
            st.warning(f"{warning} Use Undo before scoring if this is the wrong job.")
        st.markdown(f"**{job.get('title') or 'Untitled job'}** · {job.get('company_name') or 'Unknown company'}")
        target = select_job_open_target(job)
        if target.url:
            st.link_button(f"Open original posting ({target.label})", target.url)
        state_label = description_evidence_label(dict(
            description_state=job.get("description_state"),
            description_word_count=job.get("raw_description_word_count") or job.get("description_word_count") or 0))
        verification = "Verified employer posting" if is_employer_verified(job) else "Unverified posting"
        st.caption(f"Current description: {state_label} · {verification}")
        if job.get("manual_description_active"):
            st.caption(f"Description source: user pasted · {job.get('manual_description_attached_at')}")
        st.caption("Saving makes this job eligible for normal AI scoring if it passes the other "
                   "requirements. It does not verify the employer or posting. No AI request is made now.")
        # A form sends the latest paste and the submit event together. Do not
        # disable Save based on a value the server has not received yet.
        with st.form(key=f"attach-form-{record_key}", clear_on_submit=False):
            text = st.text_area("Paste the complete job description", key=attach_text_key(record_key), height=220)
            preview = validate_pasted_description(text, title=job.get("title"), company=job.get("company_name"))
            if text.strip():
                st.caption(f"Words: {preview.word_count}"
                           + (f" · {preview.duplicates_removed} repeated block(s) removed"
                              if preview.duplicates_removed else ""))
                if not preview.accepted:
                    st.error(preview.reason)
                elif preview.warning:
                    st.warning(preview.warning)
                else:
                    st.caption("Complete job description detected.")
            save_label = "Save description" if mode == "attach" else "Replace description"
            st.form_submit_button(save_label, key=f"attach-save-{record_key}",
                                  on_click=save_description_attachment,
                                  args=(record_key, job.get("title"), job.get("company_name")))
        if job.get("manual_description_has_previous"):
            st.button("Undo last paste", key=f"attach-undo-{record_key}",
                      on_click=undo_description_attachment, args=(record_key,))


STATUS_LABELS = {
    "apply": "APPLY",
    "review": "REVIEW",
    "skip": "SKIP",
    "residency_ineligible": "Residency ineligible",
}

APPLICATION_STATUS_LABELS = {
    "new": "Not applied",
    "applied": "Applied",
    "removed": "Removed",
}

DESCRIPTION_STATE_LABELS = {
    "FULL_JD": "Full JD",
    "PARTIAL_JD": "Partial JD",
    "NEEDS_ENRICHMENT": "Needs enrichment",
    "ENRICHMENT_REJECTED": "Rejected enrichment",
}

FIT_PRIORITY_OPTIONS = [
    "All",
    "High",
    "Medium",
    "Low",
    "Mismatch",
]

JOBS_PAGE_KEY = "jobs_current_page"
JOBS_FILTER_STATE_KEY = "jobs_filter_state"
JOBS_PAGE_SIZE_KEY = "jobs_page_size"
JOBS_PREVIOUS_PAGE_SIZE_KEY = "jobs_previous_page_size"


def format_seen_date(value: object) -> str | None:
    if value is None:
        return None

    if hasattr(value, "date"):
        return str(value.date())

    value_text = str(value).strip()

    if not value_text:
        return None

    return value_text.split()[0]


def default_date_range(job_dates: list[date], days: int = 7) -> tuple[date, date]:
    from src.ui.date_filters import default_date_range as inventory_range
    return inventory_range(job_dates, days)


def get_city(location: str | None) -> str:
    """Extract a city-like value from a job location."""

    if not location:
        return "Unknown"

    location = location.strip()

    if not location:
        return "Unknown"

    if location.casefold() == "remote" or location.casefold().endswith(" (remote)"):
        return "Remote"

    # Example: "San Diego, CA" becomes "San Diego"
    return location.split(",", maxsplit=1)[0].strip()


def fit_priority_label(job: dict) -> str:
    """Return the shared review-priority label for filtering/display."""
    return str(
        job.get("fit_priority_label")
        or derive_fit_priority(job).label
    )


def fit_priority_source(job: dict) -> str:
    return str(
        job.get("fit_priority_source")
        or derive_fit_priority(job).source
    )


def render_list(title: str, items: list[str]) -> None:
    if not items:
        st.caption("None listed")
        return

    for item in items:
        st.markdown(f"- {item}")


def render_persisted_scoring_log(
    resume_hash: str | None,
) -> None:
    latest_run = load_latest_scoring_run(
        resume_hash=resume_hash,
    )

    if latest_run is None or run_logs.zip_covers(latest_run.started_at):
        return                       # its log is in the run's zip, at the top of the page

    completed = (
        latest_run.completed_at
        or latest_run.started_at
    )
    completed_text = completed.astimezone().strftime(
        "%Y-%m-%d %H:%M:%S %Z"
    )

    title = f"AI scoring log — {completed_text}"
    facts = " | ".join(
        [
            f"Workflow: {latest_run.workflow}",
            f"Status: {latest_run.status}",
            f"Prompt: {latest_run.prompt_version}",
            f"Gemini: {latest_run.gemini_scores_saved}",
            f"OpenAI: {latest_run.openai_scores_saved}",
            f"Failed: {latest_run.jobs_failed}",
        ]
    )
    if latest_run.log_lines:
        run_logs.show_log(st, "scoring", latest_run.log_lines, place="results", title=title, note=facts,
                          file_name=f"scoring-{completed.astimezone():%Y%m%d-%H%M}.log")
    else:
        with st.expander(title):
            st.caption(facts)
            st.caption(
                "No detailed log lines were recorded for this run."
            )


def render_scoring_backlog_status(
    placeholder,
    resume_hash: str | None,
    minimum_rule_score: int,
):
    backlog_status = scoring_snapshot(st.session_state, resume_hash, minimum_rule_score,
        load_scoring_backlog_status)

    with placeholder.container():
        if backlog_status.resume_hash is None:
            st.caption(
                "Upload a resume once before AI scoring backlog "
                "counts are available."
            )
            return backlog_status

        st.metric(
            "Still without AI score",
            backlog_status.unscored_candidates,
        )
        st.caption(
            "Already scored for this resume: "
            f"{backlog_status.cached_scores}. "
            "Already-scored jobs will not be sent again."
        )

    return backlog_status


def remove_generic_incomplete_risks(
    risks: list[str],
) -> list[str]:
    return [
        risk
        for risk in risks
        if "incomplete job description" not in risk.casefold()
    ]


def render_assessment_badges(job: dict, pipeline_label: str) -> None:
    """Render escaped, self-contained badges without changing page-wide styles."""
    score = job.get("ai_score")
    recommendation = effective_recommendation(job)
    background, foreground, border = {
        "apply": ("#153d2b", "#86efac", "#347455"),
        "review": ("#423313", "#fcd34d", "#806324"),
    }.get(recommendation if score is not None else "", ("#282f3a", "#cbd5e1", "#4b5563"))
    style = (
        f"background:{background};color:{foreground};border:1px solid {border};"
        "border-radius:8px;padding:6px 8px;min-height:40px;box-sizing:border-box;"
        "display:inline-flex;align-items:center;font-weight:700;line-height:1;"
    )
    if score is None:
        label = STATUS_LABELS[recommendation] if recommendation in ("residency_ineligible", "skip") else "Unscored"
        badges = (
            f'<span style="{style}font-size:14px;" '
            f'title="{escape(pipeline_label, quote=True)}">{label}</span>'
        )
    else:
        score_text = escape(f"{score}%", quote=True)
        label = escape(STATUS_LABELS.get(recommendation, recommendation.upper()), quote=True)
        badges = (
            f'<span style="{style}font-size:24px;" aria-label="AI fit {score_text}">{score_text}</span>'
            f'<span style="{style}font-size:12px;letter-spacing:0.04em;">{label}</span>'
        )
    st.html(
        '<div role="group" aria-label="AI assessment" '
        'style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">'
        f'{badges}</div>'
    )


def render_job_listing(job: dict, similar_role=None, select=None) -> None:
    record_key = job["record_key"]
    application_status = job.get(
        "application_status",
        "new",
    )
    cached_backlog = st.session_state.get("scoring_backlog_snapshot", {}).get("status")
    eligible_keys = cached_backlog.candidate_posting_keys if cached_backlog else ()
    pipeline_state = derive_job_pipeline_state(with_scoring_queue_membership(job, eligible_keys))
    from src.actionability import effective_status
    current_actionability = effective_status(job)
    restriction = residency_restriction(job)

    with st.container(border=True):
        header, assessment, actions = st.columns([4, 2, 5], gap="small")

        with header:
            if select:
                select(job)
            st.subheader(job["title"])
            st.caption(
                " | ".join(
                    value
                    for value in [
                        job.get("company_name"),
                        job.get("work_location") or job.get("location"),
                        job.get("salary_text"),
                        ", ".join(job_sources(job)),
                    ]
                    if value
                )
            )
            if job.get("work_label"):
                st.markdown(f"**{job['work_label']}**")

        card_state = job_card_state(job)
        with assessment:
            render_assessment_badges(job, pipeline_state.label)
            if missing_line := missing_requirements.card_markdown(job):
                st.caption(missing_line)
            if skills_line := nice_to_have.card_line(job):
                st.caption(skills_line)
            st.markdown(f"**{card_state}**")
            st.caption(APPLICATION_STATUS_LABELS.get(application_status, application_status))
            if job.get("application_status_conflict"):
                st.warning("Conflicting application statuses for this posting.")

        open_target = select_job_open_target(job)
        with actions:
            open_action, apply_action, remove_action, closed_action = st.columns(4, gap="small")
            with open_action:
                if open_target.url:
                    st.link_button(open_target.label, open_target.url, width="stretch")
                else:
                    st.caption(open_target.label)
            if application_status == "new":
                with apply_action:
                    st.button(
                        "Mark applied", key=f"apply-{record_key}", type="primary",
                        on_click=change_application_status,
                        args=(record_key, "applied"), width="stretch",
                    )
                with remove_action:
                    st.button(
                        "Mark removed", key=f"remove-{record_key}",
                        on_click=change_application_status,
                        args=(record_key, "removed"), width="stretch",
                    )
                with closed_action:
                    if job.get("job_closed"):
                        st.button("Not closed", key=f"reopen-{record_key}", on_click=change_closed,
                                  args=(closed_jobs.reopen, record_key), width="stretch",
                                  help="Bring this job back to the New list.")
                    else:
                        st.button("Closed", key=f"closed-{record_key}", on_click=change_closed,
                                  args=(closed_jobs.mark_closed, record_key), kwargs={"title": job["title"]},
                                  width="stretch", help="Mark every copy of this job as closed.")

        metadata = []
        if job.get("posted_age_text"):
            metadata.append(f"Posted: {job['posted_age_text']}")
        sent_date = format_seen_date(job.get("discovered_at"))
        if sent_date:
            metadata.append(f"{'Found' if job.get('source') in SEARCHED_SITES else 'Email date'}: {sent_date}")
        if job.get("best_search_title"):
            metadata.append(
                f"Best search: {job['best_search_title']} ({job.get('rule_score') or 0})"
            )
        title_fit = TITLE_FIT_LABELS.get(job.get("title_classification"), "Possible")
        title_score = job.get("title_match_score")
        title_caption = f"Title Fit: {title_fit}"
        if title_score is not None:
            title_caption += f" ({title_score})"
        metadata.extend([
            title_caption,
            f"Fit priority: {fit_priority_label(job)}",
            "Description: " + description_evidence_label(dict(
                description_state=job.get("description_state"),
                description_word_count=job.get("raw_description_word_count")
                or job.get("description_word_count") or 0)),
        ])
        st.caption(" · ".join(metadata))

        notes = []
        if restriction:
            st.warning(f"Residency restriction — {restriction}")
        if application_status == "new" and (title_gaps := job.get("critical_skill_gaps")):
            notes.append(f"{TITLE_GAP}: {', '.join(title_gaps).replace(' organizational IC scope', ' level')}")
        if job.get("similar_job_previously_removed"):
            notes.append("Similar job previously removed")
        if similar_role:
            if similar_role.removed and "Similar job previously removed" in notes:
                notes.remove("Similar job previously removed")
            earlier = similar_role.applied + similar_role.removed
            posting = "posting" if earlier == 1 else "postings"
            notes.extend((
                "Previously seen similar role",
                f"{earlier} earlier {posting}",
                f"{similar_role.applied} Applied",
                f"{similar_role.removed} Removed",
                f"Matching stored descriptions: {similar_role.matching}",
                f"Description comparison unavailable: {earlier - similar_role.matching}",
                f"Most recent recorded prior action · {pacific_date(similar_role.latest)}",
            ))
        if job.get("application_status_scope") == "verified_posting":
            notes.append(
                f"Previously {application_status} via "
                f"{job.get('application_status_source') or 'another source'}"
            )
        elif job.get("application_status_scope") == "same_job":
            notes.append(f"{APPLICATION_STATUS_LABELS.get(application_status, application_status)} on another copy "
                         f"of this job ({job.get('application_status_source') or 'another source'})")
        if closed := closed_note(job):
            notes.append(closed)
        if applied := applied_note(job):
            notes.append(applied)
        if job.get("has_current_complete_ai_assessment"):
            notes.append({"ACTIVE": "Active", "INACTIVE": "Inactive / posting closed",
                "LOCATION_MISMATCH": "Location mismatch", "UNKNOWN": "Current status unknown"}[current_actionability])
        if open_target.note:
            notes.append(open_target.note)
        if job.get("link_unproven"):
            notes.append(LINK_WARNING)
        if card_state == JOB_STATE_UNVERIFIED_SCORED:
            notes.append("Unverified posting: the fit assessment stands, but the employer "
                         "link and current activity are not confirmed")
        if job.get("has_incomplete_description"):
            word_count = job.get("description_word_count")
            notes.append(
                f"Incomplete job description ({word_count} words)."
                if word_count is not None else "Incomplete job description."
            )
        if job.get("enrichment_status") == "resolution_rejected":
            notes.append("Enrichment: identity mismatch rejected.")
        if job.get("manual_description_active"):
            notes.append("Description: user pasted (unverified)")
        elif job.get("manual_description_status") == "superseded":
            notes.append("Your pasted description was replaced by a verified official description")
        elif copy_note := DESCRIPTION_NOTES.get(job.get("description_source")):
            notes.append(copy_note)
        elif job.get("description_source") == page_text.SOURCE:
            notes.append(page_text.NOTE)
        elif company_note := company_pages.card_note(job):
            notes.append(company_note)
        elif listing_note := jsearch_copies.card_note(job):
            notes.append(listing_note)
        if superseded_after_scoring(job):
            notes.append("This assessment used your earlier pasted description; a verified official "
                         "description has since replaced it. Use 'Rescore this job' to update it")
        if notes:
            st.caption(" · ".join(notes))

        render_copies(st, job)

        if job.get("ai_score") is not None:
            with st.expander("Scoring details"):
                if job.get("summary"):
                    st.write(job["summary"])
                for label, field in (
                    ("Matching strengths", "matching_strengths"),
                    ("Missing hard requirements", "hard_requirements_missing"),
                    ("Missing preferred qualifications", "preferred_qualifications_missing"),
                    ("Risks", "risk_factors"),
                ):
                    if job.get(field):
                        st.caption(label)
                        render_list(label, job[field])

        if (
            pipeline_state.details
            or job.get("enrichment_status")
            or job.get("official_job_url")
            or job.get("verified_posting_key")
            or job.get("actionability_reason")
            or job.get("title_filter_reason")
        ):
            with st.expander("Enrichment details"):
                st.caption(f"Pipeline state: {pipeline_state.label}")
                st.caption(f"Priority source: {fit_priority_source(job)}")
                if job.get("title_filter_reason"):
                    st.caption(f"Title fit reason: {job['title_filter_reason']}")
                if job.get("actionability_reason"):
                    st.caption(job["actionability_reason"])

                for detail_label, detail_value in pipeline_state.details:
                    st.caption(f"{detail_label}: {detail_value}")

                if job.get("identity_validation_reason"):
                    st.caption(
                        "Validation: "
                        f"{job['identity_validation_reason']}"
                    )

                if job.get("identity_confidence") is not None:
                    st.caption(
                        "Identity confidence: "
                        f"{job['identity_confidence']}"
                    )

                if job.get("resolved_candidate_title"):
                    st.caption(
                        "Candidate title: "
                        f"{job['resolved_candidate_title']}"
                    )

                if job.get("resolved_candidate_company"):
                    st.caption(
                        "Candidate company: "
                        f"{job['resolved_candidate_company']}"
                    )

                if job.get("resolved_candidate_url"):
                    st.caption(
                        "Resolved URL: "
                        f"{job['resolved_candidate_url']}"
                    )

                if job.get("official_url_status"):
                    st.caption(
                        "Official URL status: "
                        f"{job['official_url_status']}"
                    )

                if job.get("official_job_url"):
                    st.caption(
                        "Official URL: "
                        f"{job['official_job_url']}"
                    )

                if job.get("verified_posting_key"):
                    st.caption(
                        "Verified posting key: "
                        f"{job['verified_posting_key']}"
                    )

                if job.get("matched_prior_source"):
                    st.caption(
                        "Same verified opening as: "
                        f"{job['matched_prior_source']}"
                    )

                if job.get("reused_description"):
                    st.caption("Description reused from verified duplicate.")

                if job.get("ai_score_scope") == "verified_posting":
                    st.caption("AI score reused from another copy of this posting.")
                elif job.get("ai_score_scope") == "same_job":
                    st.caption("AI score reused from another copy of this job.")

                if job.get("official_url_validation_reason"):
                    st.caption(
                        "Official validation: "
                        f"{job['official_url_validation_reason']}"
                    )

        attach_mode = attachment_form_mode(job)
        if attach_mode:
            render_attach_description(job, attach_mode)

        if job.get("candidate_assessment_id") and not restriction:
            with st.expander("Advanced actions"):
                st.button(
                    "Rescore this job", key=f"rescore-{record_key}",
                    help="Creates a new assessment using your latest resume; keeps previous assessments.",
                    on_click=manual_rescore, args=(record_key,),
                )


st.set_page_config(
    page_title="Job Intelligence",
    page_icon=None,
    layout="wide",
)

st.title("Job Intelligence")
latest_run_place = st.empty()       # filled below, and again when a run of this page ends

if st.session_state.get("status_change_error"):
    st.error(st.session_state.pop("status_change_error"))
show_closed_result()

text_results.restore()
wait_for_lock()      # for this page's own reads too, for example while a run's dbt step has the database


def explain_locked_database(error):
    """End the page with a plain message when the database stayed locked: nothing more could be read."""
    if locked_message(error):
        st.error(locked_message(error))
        raise StopException()                                # st.stop() does nothing in a run's own thread


if "show_saved_jobs" not in st.session_state:
    st.session_state["show_saved_jobs"] = False

with st.sidebar:
    st.header("Scoring")
    daily_minimum_rule_score = st.number_input(
        "Minimum rule score",
        min_value=0,
        max_value=100,
        value=0,
        step=5,
    )
    all_eligible = st.checkbox(
        "All eligible", value=True,
        help="Process the entire daily enrichment queue. Search and scoring budgets remain separate.",
    )
    diagnostic_limit = st.number_input(
        "Enrichment / employer lookup batch", min_value=1, value=DEFAULT_ENRICHMENT_LIMIT, step=5,
        disabled=all_eligible, help="Optional controlled run limit. Scoped recovery retains its own limit.",
    )
    recent_hidden_recovery = st.checkbox(
        "Recover hidden jobs discovered in the past five days", value=False,
        help="Only postings first discovered in the last 120 hours and absent from the All view. Older backlog is excluded.",
    )
    enrichment_limit = None if all_eligible else int(diagnostic_limit)
    if all_eligible and recent_hidden_recovery:
        enrichment_limit = DEFAULT_ENRICHMENT_LIMIT
    retry_deferred_lookups = st.checkbox(
        "Include eligible deferred employer lookups", value=True,
        help="Shares the daily queue with fresh work. Seven-day cooldowns and identity checks remain enforced.",
    )
    enrichment_search_budget = st.number_input(
        "Maximum search provider requests", min_value=0, max_value=400,
        value=25, step=1,
        help="Hard limit per workflow, including failed and fallback searches. ATS/page fetches are separate.",
    )
    backlog_status_placeholder = st.empty()
    try:
        backlog_status = render_scoring_backlog_status(
            placeholder=backlog_status_placeholder,
            resume_hash=st.session_state.get("resume_hash"),
            minimum_rule_score=int(daily_minimum_rule_score),
        )
    except Exception as error:
        explain_locked_database(error)
        raise
    score_limit_choice = st.selectbox(
        "Unscored jobs to process",
        options=[
            "20",
            "50",
            "100",
            all_unscored_choice_label(),
        ],
        help=(
            "Batch size for this run. Already-scored jobs are "
            "skipped automatically. All unscored counts the eligible "
            "backlog after ingestion and enrichment, up to the cap."
        ),
    )
    # None = resolve "All unscored" after ingestion/enrichment (capped).
    daily_score_limit = requested_score_limit(score_limit_choice)
    # An invalid screening setting blocks every scoring workflow up front, so
    # no ingestion/enrichment work is spent before the scoring step fails.
    screening_config_valid = True
    try:
        configured_screening_limit = screening_max_per_run()
        st.caption(screening_status_line(configured_screening_limit, 0, 0)
                   if configured_screening_limit == 0 else
                   f"Eligibility screening: up to {configured_screening_limit} jobs per run "
                   f"({SCREENING_MAX_PER_RUN_ENV}).")
    except ScreeningConfigurationError as screening_config_error:
        screening_config_valid = False
        st.error(f"Scoring is blocked: {screening_config_error}")

run_ingestion_clicked = st.sidebar.button(
    "Ingest emails",
)
score_backlog_clicked = st.sidebar.button(
    "Score unscored jobs",
    disabled=not screening_config_valid,
)
enrich_descriptions_clicked = st.sidebar.button(
    "Enrich descriptions",
)
search_job_boards = job_board_search.checkbox(st)
run_daily_clicked = st.sidebar.button(
    "Ingest, enrich and score",
    type="primary",
    disabled=not screening_config_valid,
)


def may_start(clicked):
    """Whether this click starts a run. During another run it only says so."""
    if clicked and not run_lock.acquire():
        st.warning(run_lock.MESSAGE)
        return False
    return clicked


if not may_start(run_ingestion_clicked or score_backlog_clicked or enrich_descriptions_clicked or run_daily_clicked):
    run_ingestion_clicked = score_backlog_clicked = enrich_descriptions_clicked = run_daily_clicked = False
run_steps_finished = False


def show_run_error(error, text):
    if locked_message(error):
        show_workflow_recording()
    explain_locked_database(error)
    st.error(text)


from src.workflow_observability import Workflow, bind, stage
from src import code_version, run_journal
try:
    code_version.startup()                # once per app start: the commit and code files it started with
    run_journal.finish_crashed_runs()     # once per app start: a zip for each run that crashed (J-07)
except Exception:
    pass
workflow_kind = next((kind for clicked, kind in (
    (run_daily_clicked, "daily"), (run_ingestion_clicked, "ingestion"),
    (enrich_descriptions_clicked, "enrichment"), (score_backlog_clicked, "scoring")
) if clicked), None)
observed_workflow = Workflow(workflow_kind, recent_hidden_recovery) if workflow_kind else None


def show_latest_run(place):
    try:
        with latest_run_place.container():
            run_logs.show_latest_run(st, place=place)
    except OSError as error:
        latest_run_place.warning(f"The latest run could not be read: {error.strerror or error}.")


show_latest_run("before-run" if observed_workflow else "top")
latest_run_shown = observed_workflow is None                     # a run of this page: shown again when it ends


def show_workflow_recording(evaluation=None, jobs=None):
    global latest_run_shown
    if observed_workflow is None:
        return
    status = observed_workflow.finish(resume=st.session_state.get("resume_hash"), ui=True,
                                     evaluation=evaluation, jobs=jobs)
    if observed_workflow.health in {"degraded", "unavailable"}:
        st.warning(status)
    else:
        st.caption(status)
    if not latest_run_shown:
        latest_run_shown = True
        show_latest_run("top")
    if observed_workflow.kind == "daily" and observed_workflow.consolidated_publication == "published":
        # A run with a zip has this log in it, at the top of the page.
        st.session_state["last_consolidated_daily_log"] = () if run_logs.has_zip(getattr(
            observed_workflow, "directory", None)) else tuple(observed_workflow.consolidated_log.splitlines())
        st.session_state["last_consolidated_daily_file"] = run_logs.run_file_name("workflow", observed_workflow)
    elif observed_workflow.consolidated_publication in {"failed", "unavailable"}:
        st.warning(f"The daily workflow log was not saved: {observed_workflow.problem or 'the reason is unknown'}.")
    for name, problem in observed_workflow.log_problems.items():
        st.warning(f"The {run_logs.NAMES.get(name, name)} log was not saved: {problem}.")
    run_logs.show_run_results(st, observed_workflow)


@contextmanager
def preserve_workflow_on_error(stage_name=None, *, handled=()):
    try:
        yield
    except handled:
        raise
    except BaseException as error:
        if observed_workflow is not None:
            outcome = "failed" if isinstance(error, Exception) else "interrupted"
            if outcome == "failed" or not run_steps_finished:     # else only its page was replaced
                observed_workflow.outcome = outcome
            if stage_name:
                observed_workflow.event("stage_finished", stage=stage_name, outcome=outcome, metrics={})
            observed_workflow.projection = {"status": "unavailable", "reason": "ui_workflow_incomplete"}
            show_workflow_recording()
        explain_locked_database(error)
        raise


show_saved_jobs_clicked = st.sidebar.button(
    "Show saved jobs",
)
st.sidebar.button("Refresh saved jobs", on_click=refresh_jobs_view)
clear_view_clicked = st.sidebar.button(
    "Clear view",
)

if clear_view_clicked:
    st.session_state["show_saved_jobs"] = False
    st.session_state.pop("resume_hash", None)
    st.rerun()

if show_saved_jobs_clicked:
    st.session_state["show_saved_jobs"] = True

actionability_requested = False
check_current_postings_clicked = may_start(st.sidebar.button("Check current postings"))

from src.ui.candidate_identity import candidates as registered_candidates, cache_token as candidate_cache_token
with preserve_workflow_on_error("resume_preparation"):
    candidate_choices = registered_candidates()
    if len(candidate_choices) == 1:
        st.session_state['candidate_id'] = candidate_choices[0][0]
        if not st.session_state.get('resume_hash'):
            st.session_state['resume_hash'] = candidate_choices[0][3]
    elif candidate_choices:
        chosen_candidate = st.sidebar.selectbox('Candidate', candidate_choices,
            format_func=lambda row: f"{row[1]} {row[2]} ({row[0][:8]})")
        if st.session_state.get('candidate_id') != chosen_candidate[0]:
            invalidate_data(st.session_state, 'candidate changed')
            st.session_state['candidate_id'] = chosen_candidate[0]
            st.session_state['resume_hash'] = chosen_candidate[3]
    else:
        with st.sidebar.form('register_candidate'):
            st.caption('Register your identity once. Updated resumes stay linked to this candidate.')
            candidate_first = st.text_input('First name')
            candidate_last = st.text_input('Last name')
            candidate_linkedin = st.text_input('LinkedIn profile URL (optional)')
            confirm_identity = st.checkbox('I confirm this candidate identity')
            register_clicked = st.form_submit_button('Register candidate')
        if register_clicked and confirm_identity:
            from src.ui.candidate_identity import register
            try:
                st.session_state['candidate_id'] = register(candidate_first, candidate_last, candidate_linkedin)
                st.rerun()
            except ValueError as exc:
                st.error(str(exc))

    uploaded_file = st.file_uploader(
        "Upload a resume",
        type=["pdf", "docx"],
        accept_multiple_files=False,
        disabled=not bool(st.session_state.get("candidate_id")),
    )

    resume_preparation_succeeded = True
    score_uploaded_clicked = False

    if uploaded_file:
        score_uploaded_clicked = may_start(st.button(
            "Score jobs",
            type="primary",
            disabled=not screening_config_valid,
        ))

        uploaded_resume_hash = create_resume_hash(
            uploaded_file.getvalue()
        )

        if not score_uploaded_clicked:
            try:
                if (
                    st.session_state.get("prepared_resume_hash")
                    != uploaded_resume_hash
                ):
                    with st.status(
                        "Preparing resume...",
                        expanded=False,
                    ) as status:
                        prepared_resume = prepare_resume_upload(
                            uploaded_file, candidate_id=st.session_state.get("candidate_id")
                        )
                        status.update(
                            label="Resume ready for scoring",
                            state="complete",
                        )

                    if (
                        st.session_state.get("resume_hash")
                        != prepared_resume.resume.resume_hash
                    ):
                        invalidate_data(
                            st.session_state,
                            "uploaded resume changed",
                        )

                    st.session_state["resume_hash"] = (
                        prepared_resume.resume.resume_hash
                    )
                    st.session_state["prepared_resume_hash"] = (
                        prepared_resume.resume.resume_hash
                    )

                    render_scoring_backlog_status(
                        placeholder=backlog_status_placeholder,
                        resume_hash=st.session_state.get("resume_hash"),
                        minimum_rule_score=int(daily_minimum_rule_score),
                    )

                elif (
                    st.session_state.get("resume_hash")
                    != uploaded_resume_hash
                ):
                    invalidate_data(
                        st.session_state,
                        "uploaded resume reactivated",
                    )
                    st.session_state["resume_hash"] = (
                        uploaded_resume_hash
                    )
                    render_scoring_backlog_status(
                        placeholder=backlog_status_placeholder,
                        resume_hash=st.session_state.get("resume_hash"),
                        minimum_rule_score=int(daily_minimum_rule_score),
                    )

                st.caption(
                    "Uploaded resume is active for backlog scoring."
                )

            except ResumeExtractionError:
                resume_preparation_succeeded = False
                st.error(
                    "The resume could not be read. "
                    "Please upload a readable PDF or DOCX."
                )

            except JobRecommendationServiceError:
                resume_preparation_succeeded = False
                st.error(
                    "The resume could not be prepared for scoring. "
                    "Please try again later."
                )

            except Exception:
                resume_preparation_succeeded = False
                st.error(
                    "Something went wrong while preparing the resume."
                )

def score_uploaded_resume():
    global actionability_requested
    try:
        with st.status("Processing resume...", expanded=True) as status:
            result = process_resume_upload(
                uploaded_file=uploaded_file,
                candidate_id=st.session_state.get("candidate_id"),
                # A new resume has no meaningful pre-run backlog count: bound
                # "All unscored" by the same safety cap.
                limit=(int(daily_score_limit) if daily_score_limit is not None
                       else all_unscored_max_attempts()),
                minimum_rule_score=int(daily_minimum_rule_score),
            )

            st.write(f"Words extracted: {result.word_count}")
            st.write(
                "Resume profile: "
                + ("cached" if result.profile_was_cached else "created")
            )
            st.write(f"Already cached job scores: {result.cached_score_count}")
            st.write(f"New job scores saved: {result.successful_score_count}")
            st.write(f"Gemini scores saved: {result.gemini_score_count}")
            st.write(f"OpenAI scores saved: {result.openai_score_count}")
            st.write(f"Jobs that could not be scored: {result.failed_score_count}")
            st.write(f"Jobs skipped: {result.jobs_skipped}")
            st.write(f"Selected scoring batch option: {score_limit_choice}")
            st.write(f"Jobs selected for scoring: {result.candidate_count}")
            st.write(f"Configured screening limit: {result.screening_limit}")
            st.write(screening_status_line(result.screening_limit, result.screening_attempts,
                                           result.screening_decisions_saved))
            st.write(f"Screening attempts: {result.screening_attempts}")
            st.write(f"New eligibility decisions saved: {result.screening_decisions_saved}")
            st.write("dbt build: " + ("run" if result.dbt_was_run else "not needed"))
            status.update(label="Processing complete", state="complete")

        if result.successful_score_count or st.session_state.get("resume_hash") != result.resume_hash:
            invalidate_data(st.session_state, "scoring/resume changed")
        actionability_requested = True
        st.session_state["resume_hash"] = result.resume_hash
        st.session_state["prepared_resume_hash"] = result.resume_hash
        st.session_state["show_saved_jobs"] = True
        render_scoring_backlog_status(
            placeholder=backlog_status_placeholder,
            resume_hash=st.session_state.get("resume_hash"),
            minimum_rule_score=int(daily_minimum_rule_score),
        )

    except ResumeExtractionError:
        st.error("The resume could not be read. Please upload a readable PDF or DOCX.")

    except JobRecommendationServiceError as error:
        invalidate_data(st.session_state, "scoring workflow error; possible partial writes")
        show_run_error(error, "The scoring workflow could not be completed. Please try again later.")

    except Exception as error:
        invalidate_data(st.session_state, "scoring error; possible partial writes")
        show_run_error(error, "Something went wrong while processing the resume.")


if uploaded_file and score_uploaded_clicked:
    run_lock.run_to_the_end(score_uploaded_resume)

ingestion_succeeded = True
enrichment_succeeded = True
enrichment_result = None
recovery_activity_keys = () if recent_hidden_recovery else None


def ingestion_step():
    global ingestion_succeeded
    ingestion_succeeded = False

    try:
        with preserve_workflow_on_error(handled=(DailyWorkflowError,)), bind(observed_workflow), \
                st.status("Reading email folders...", expanded=True) as status:
            ingestion_result = run_email_ingestion()
            if ingestion_result.inserted_jobs:
                invalidate_data(st.session_state, "ingestion changed jobs")
            st.write(f"New jobs inserted: {ingestion_result.inserted_jobs}")
            st.write(f"Duplicate jobs skipped: {ingestion_result.duplicate_jobs}")
            st.write(f"Previously processed emails skipped: {ingestion_result.skipped_emails}")
            st.write(f"Rule matches refreshed: {ingestion_result.rule_matches}")
            st.write(f"Processed emails recorded: {ingestion_result.processed_emails}")
            st.write(f"Total jobs stored: {ingestion_result.total_jobs}")
            run_logs.show_log(st, "ingestion", ingestion_result.log_lines, place="results",
                              file_name=run_logs.run_file_name("ingestion", observed_workflow))
            status.update(label="Email ingestion complete", state="complete")
            ingestion_succeeded = True
            st.session_state["show_saved_jobs"] = True
            render_scoring_backlog_status(
                placeholder=backlog_status_placeholder,
                resume_hash=st.session_state.get("resume_hash"),
                minimum_rule_score=int(daily_minimum_rule_score),
            )

    except DailyWorkflowError as error:
        if observed_workflow is not None:
            observed_workflow.outcome = "failed"
        invalidate_data(st.session_state, "pipeline workflow error; possible partial writes")
        show_run_error(error, "Email ingestion could not be completed. Please try again later.")


def enrichment_step():
    global enrichment_succeeded, enrichment_result, recovery_activity_keys, actionability_requested
    enrichment_succeeded = False

    try:
        with preserve_workflow_on_error(handled=(DailyWorkflowError,)), bind(observed_workflow), \
                st.status("Visiting job pages...", expanded=True) as status:
            enrichment_result = run_description_enrichment(
                limit=enrichment_limit,
                minimum_words=80,
                resume_hash=st.session_state.get("resume_hash"),
                retry_failed=retry_deferred_lookups,
                search_request_limit=int(enrichment_search_budget),
                recent_hidden_days=5 if recent_hidden_recovery else None,
            )
            recovery_activity_keys = enrichment_result.recovery_record_keys
            actionability_requested = True
            if enrichment_result.jobs_processed or enrichment_result.descriptions_updated:
                invalidate_data(st.session_state, "enrichment changed metadata")
            if getattr(enrichment_result, "run_summary", None) is not None:
                run_summary.render(st, enrichment_result.run_summary.data)
                st.markdown("**Details**")
            st.write(f"Jobs selected: {enrichment_result.jobs_selected}")
            st.write(f"Jobs processed: {enrichment_result.jobs_processed}")
            st.write(
                "Runnable enrichment / employer lookups: "
                f"{enrichment_result.eligible_for_enrichment}"
            )
            st.write(f"Fresh descriptions: {enrichment_result.never_attempted}")
            st.write(f"Eligible deferred retries: {enrichment_result.previously_attempted}")
            st.write(f"Search requests: {enrichment_result.search_requests}/{enrichment_result.search_request_limit}")
            st.write(f"Search cache hits (no request made): {enrichment_result.search_cache_hits}")
            st.write(f"Deferred by search budget (pending, not failed): {enrichment_result.paid_search_deferred}")
            st.write(f"Deferred by rate limit: {enrichment_result.rate_limit_deferred}")
            st.write(f"Genuine retrieval failures: {enrichment_result.genuine_failures}")
            st.write(f"External requests: {enrichment_result.external_requests}")
            st.write(f"Eligible jobs not processed this run: {enrichment_result.unprocessed_eligible}")
            st.write(f"Search circuit: {enrichment_result.search_circuit}")
            coverage = getattr(enrichment_result, "queue_coverage", {})
            if coverage:
                st.write(f"Queue: {status_text(coverage)}")
                remaining = coverage["remaining_eligible"]
                st.write("Still eligible in the original cohort", remaining if remaining is not None else "Unknown")
                if coverage["continuation_warning"]:
                    st.warning("Queue restart order could not be reliably checkpointed.")
                with st.expander("Daily queue reconciliation"):
                    st.json({**coverage, "status": status_text(coverage)})
            if enrichment_result.queue_statistics:
                st.write(enrichment_result.queue_statistics)
            st.write(
                "Needs official lookup: "
                f"{enrichment_result.needs_official_resolution}"
            )
            st.write(f"Descriptions updated: {enrichment_result.descriptions_updated}")
            recovery_rate = (enrichment_result.descriptions_updated / enrichment_result.jobs_processed
                             if enrichment_result.jobs_processed else None)
            st.write("Recovery rate: " + ("n/a" if recovery_rate is None else f"{recovery_rate:.0%}")
                     + f"; policy-skipped: {enrichment_result.policy_skipped}")
            if enrichment_result.source_outcomes:
                st.dataframe([
                    {"Source": source, "Processed": counts["jobs_processed"],
                     "Descriptions updated": counts["descriptions_updated"],
                     "Newly complete": counts["newly_recovered_complete"],
                     "Newly verified": counts["newly_verified"],
                     "Newly matched (not verified)": counts.get("newly_matched", 0)}
                    for source, counts in sorted(enrichment_result.source_outcomes.items())
                ], hide_index=True)
            st.write(f"Pages blocked: {enrichment_result.blocked}")
            st.write(f"No description found: {enrichment_result.no_description}")
            st.write(f"Fetch errors: {enrichment_result.fetch_error}")
            st.write(f"Persistence errors: {enrichment_result.persistence_error}")
            st.write(f"Not improved: {enrichment_result.not_improved}")
            st.write(
                f"Elapsed seconds: {enrichment_result.elapsed_seconds:.1f}"
            )
            if enrichment_result.stopped_for_time_budget:
                st.write("Stopped because the time budget was reached.")
            st.write(f"Rule matches refreshed: {enrichment_result.rule_matches_refreshed}")
            run_logs.show_log(st, "enrichment", enrichment_result.log_lines, place="results",
                              file_name=run_logs.run_file_name("enrichment", observed_workflow))
            waiting = coverage and coverage["status"] != "complete"
            status.update(
                label=f"Description enrichment: {status_text(coverage)}" if waiting else "Description enrichment complete",
                state="error" if waiting and something_failed(coverage) else "complete",
            )
            enrichment_succeeded = True
            st.session_state["show_saved_jobs"] = True
            render_scoring_backlog_status(
                placeholder=backlog_status_placeholder,
                resume_hash=st.session_state.get("resume_hash"),
                minimum_rule_score=int(daily_minimum_rule_score),
            )

    except DailyWorkflowError as error:
        if observed_workflow is not None:
            observed_workflow.outcome = "failed"
        invalidate_data(st.session_state, "pipeline workflow error; possible partial writes")
        show_run_error(error, "Job descriptions could not be enriched. Please try again later.")


def job_board_step(*, again=False, workflow=None):
    """The job board search, in the daily run or alone (``again``). Scoring goes on whatever happens here."""
    try:
        with preserve_workflow_on_error(handled=(DailyWorkflowError,)), bind(workflow or observed_workflow), \
                st.status("Searching job boards...", expanded=True) as status:
            report = run_job_board_search(
                resume_hash=st.session_state.get("resume_hash"), again=again, enabled=search_job_boards,
                enrichment_summary=enrichment_result, tell=lambda text: status.update(label=text))
            if report.status == "done":
                invalidate_data(st.session_state, "job board search")
                run_summary.render_job_boards(st, report.data())
            else:
                for line in report.lines:
                    st.write(line)
            status.update(label=report.lines[0], state="complete")
            return report
    except DailyWorkflowError as error:
        invalidate_data(st.session_state, "job board search error; possible partial writes")
        show_run_error(error, f"{error} The next run continues it.")


def scoring_step():
    global recovery_activity_keys, actionability_requested
    try:
        with preserve_workflow_on_error(handled=(DailyWorkflowError,)), bind(observed_workflow), \
                st.status("Scoring unscored jobs...", expanded=True) as status:
            backlog_result = run_unscored_job_backlog(
                resume_hash=st.session_state.get("resume_hash"),
                limit=daily_score_limit,
                minimum_rule_score=int(daily_minimum_rule_score),
                recent_hidden_days=5 if recent_hidden_recovery else None,
                enrichment_summary=enrichment_result,
                # Scoring never enriches (P16); these only scope recent recovery.
                enrichment_limit=enrichment_limit,
                retry_failed=retry_deferred_lookups,
                workflow=(
                    "ingest_enrich_score"
                    if run_daily_clicked
                    else "score_unscored"
                ),
            )
            if run_daily_clicked:
                # A completed ingestion run was just persisted: re-read it so
                # the Jobs End date advances (ordinary reruns keep the cache).
                st.session_state.pop(LATEST_INGESTION_RUN_CACHE_KEY, None)
            if (backlog_result.scores_saved or getattr(backlog_result, "enrichment_jobs_processed", 0)
                    or st.session_state.get("resume_hash") != backlog_result.resume_hash):
                invalidate_data(st.session_state, "scoring/enrichment/resume changed")
            actionability_requested = True
            recovery_activity_keys = backlog_result.recovery_record_keys
            st.session_state["resume_hash"] = backlog_result.resume_hash
            st.write(f"Already cached job scores: {backlog_result.already_scored}")
            st.write(f"Selected scoring batch option: {backlog_result.selected_option}")
            st.write(f"Effective scoring limit: {backlog_result.effective_limit}")
            st.write(f"Configured screening limit: {backlog_result.screening_limit}")
            st.write(screening_status_line(backlog_result.screening_limit,
                                           backlog_result.screening_attempts,
                                           backlog_result.screening_decisions_saved))
            st.write(f"Screening attempts: {backlog_result.screening_attempts}")
            st.write(f"New eligibility decisions saved: {backlog_result.screening_decisions_saved}")
            st.write(f"Jobs selected for scoring: {backlog_result.candidates_selected}")
            st.write(f"Scoring attempts: {backlog_result.scoring_attempts}")
            remaining = backlog_result.remaining_eligible
            st.write("Eligible unscored jobs remaining: "
                     + ("unknown" if remaining is None else str(remaining)))
            st.write(f"New job scores saved: {backlog_result.scores_saved}")
            st.write(f"Gemini scores saved: {backlog_result.gemini_scores_saved}")
            st.write(f"OpenAI scores saved: {backlog_result.openai_scores_saved}")
            st.write(f"Jobs that could not be scored: {backlog_result.jobs_failed}")
            st.write(f"Jobs skipped: {backlog_result.jobs_skipped}")
            st.write(f"Eligibility screening failures: {backlog_result.screening_failures}")
            st.write("dbt build: " + ("run" if backlog_result.dbt_was_run else "not needed"))
            status.update(label="Scoring complete", state="complete")
            st.session_state["show_saved_jobs"] = True
            render_scoring_backlog_status(
                placeholder=backlog_status_placeholder,
                resume_hash=st.session_state.get("resume_hash"),
                minimum_rule_score=int(daily_minimum_rule_score),
            )

    except DailyWorkflowError as error:
        if observed_workflow is not None:
            observed_workflow.outcome = "failed"
        invalidate_data(st.session_state, "pipeline workflow error; possible partial writes")
        show_run_error(error, "Unscored jobs could not be scored. Please try again later.")


def clicked_steps():
    if run_ingestion_clicked or run_daily_clicked:
        ingestion_step()
    if enrich_descriptions_clicked or (run_daily_clicked and ingestion_succeeded):
        enrichment_step()
    if run_daily_clicked:
        job_board_step()
    if resume_preparation_succeeded and (
            score_backlog_clicked or (run_daily_clicked and ingestion_succeeded and enrichment_succeeded)):
        scoring_step()


if workflow_kind:
    run_lock.run_to_the_end(clicked_steps)
    run_steps_finished = True

scoring_log_place = st.container()
if observed_workflow is None:            # else below, once it is known whether the run's zip holds this log
    with preserve_workflow_on_error():
        render_persisted_scoring_log(st.session_state.get("resume_hash"))

# A manual posting check first resolves missing trusted identities using the
# SAME bounded queue, then reloads saved metadata before checking activity.
def employer_lookup_step():
    global enrichment_result, recovery_activity_keys
    try:
        with st.spinner("Resolving eligible employer identities before activity checks…"):
            enrichment_result = run_description_enrichment(
                limit=enrichment_limit, resume_hash=st.session_state.get("resume_hash"),
                retry_failed=retry_deferred_lookups,
                search_request_limit=int(enrichment_search_budget), actionability_only=True,
                recent_hidden_days=5 if recent_hidden_recovery else None,
            )
        recovery_activity_keys = enrichment_result.recovery_record_keys
        if enrichment_result.jobs_processed:
            invalidate_data(st.session_state, "employer lookup before activity checks")
        st.caption(f"Employer lookups processed: {enrichment_result.jobs_processed}; "
                   f"search requests: {enrichment_result.search_requests}/{enrichment_result.search_request_limit}")
    except DailyWorkflowError as error:
        invalidate_data(st.session_state, "employer lookup error; possible partial writes")
        explain_locked_database(error)
        st.warning("Employer lookups could not complete. Unresolved postings remain unconfirmed.")


if check_current_postings_clicked and observed_workflow is None:
    observed_workflow = Workflow("posting_check")        # the posting check saves its logs too (J-07)
if check_current_postings_clicked and enrichment_result is None:
    def employer_lookup_recorded():
        with bind(observed_workflow):
            employer_lookup_step()
    run_lock.run_to_the_end(employer_lookup_recorded)

@contextmanager
def reading_page_data():
    """Open the database once for several reads. Each result is kept for the session until the data
    changes, so on most reruns nothing is read and the file is not opened."""
    collecting = gc.isenabled()
    gc.disable()        # millions of small objects are created and all stay: scanning them only costs time
    try:
        with database_kept_open():
            yield
    finally:
        if collecting:
            gc.enable()
        text_results.save()


def load_jobs_tab_data():
    with reading_page_data():
        jobs_snapshot(st.session_state, st.session_state.get("resume_hash"),
            lambda **kwargs: load_all_jobs(**kwargs, for_session_snapshot=True),
            dataset_token=candidate_cache_token(st.session_state.get("resume_hash")))
        jobs = display_snapshot(st.session_state)
        for read in (latest_completed_ingestion_run, lambda: load_similar_role_history(st.session_state)):
            try:
                read()
            except Exception:
                pass            # read again below, where the problem is shown
    return jobs


def load_other_tabs_data():
    """Read after the Jobs list is drawn, so the list never waits for the other tabs."""
    minimum_score = int(daily_minimum_rule_score)
    with reading_page_data():
        for read in (
            repeats_snapshot,
            lambda: operation_snapshot(
                st.session_state, st.session_state.get("resume_hash"), minimum_score, saved_jobs,
                scoring_snapshot(st.session_state, st.session_state.get("resume_hash"), minimum_score,
                                 load_scoring_backlog_status), load_pipeline_operation_metrics),
            lambda: enrichment_queue_statistics(enrichment_limit, retry_deferred_lookups, recent_hidden_recovery),
        ):
            try:
                read()
            except Exception:
                pass            # its own tab reads it again and shows the problem there


def filter_saved_postings():
    """After a box of the job board search changed. During a run it waits: that run filters by itself."""
    from src.ats_search import run as board_search, settings as board_settings
    if not board_settings.load().filter_again or not run_lock.acquire():
        return
    try:
        if board_search.refilter_if_needed():
            invalidate_data(st.session_state, "job board filters changed")
    except Exception as error:
        explain_locked_database(error)
        raise
    finally:
        run_lock.release()


filter_saved_postings()

jobs_tab, waiting_tab, repeats_tab, pending_verification_tab, board_search_tab, filtered_out_tab, operations_tab = st.tabs(
    [
        "Jobs",
        "Waiting for description",
        "Repeats",
        "Pending Verification",
        "Job board search",
        "Filtered out",
        "Operations",
    ]
)

with jobs_tab:
    st.subheader("Jobs")

    with preserve_workflow_on_error("jobs_display"):
        if check_current_postings_clicked:
            st.session_state["show_saved_jobs"] = True
        if not st.session_state["show_saved_jobs"]:
            st.info(
                "Load your jobs first: choose Show saved jobs in the sidebar, "
                "start a daily run, or upload a resume."
            )
            all_jobs = []
        else:
            if observed_workflow:
                observed_workflow.event("stage_started", stage="jobs_display")
            all_jobs = load_jobs_tab_data()
            if observed_workflow:
                observed_workflow.event("stage_finished", stage="jobs_display", outcome="completed", metrics={})
            # Network checks require a completed scoring workflow or explicit refresh.
            from src.actionability import refresh_daily
            if actionability_requested or check_current_postings_clicked:
                try:
                    with st.spinner("Checking current posting actionability…"):
                        activity_jobs = (all_jobs if recovery_activity_keys is None else
                            [job for job in all_jobs if job["record_key"] in recovery_activity_keys])
                        with run_lock.held(), bind(observed_workflow), run_journal.in_step("13-closed-jobs"):
                            actionability_metrics = stage("actionability")(refresh_daily)(
                                activity_jobs, guard=getattr(enrichment_result, "rate_limit_guard", None))
                    if getattr(enrichment_result, "run_summary", None) is not None:
                        enrichment_result.run_summary.add_posting_checks()
                    if actionability_metrics["checks"] or actionability_metrics.get("job_site_checks"):
                        actionability_saved(st.session_state)
                        all_jobs = display_snapshot(st.session_state)
                    st.caption("Current posting checks: " + "; ".join(
                        f"{key}: {value}" for key, value in actionability_metrics.items()))
                except Exception:
                    invalidate_data(st.session_state, "actionability error; possible partial writes")
                    st.warning("Current posting checks could not complete. Unchecked jobs keep their current review bucket.")

    with preserve_workflow_on_error("jobs_display"):
        from src.actionability import now_utc, settings
        review_evaluation = (settings(), now_utc())

    if observed_workflow:
        if not resume_preparation_succeeded and workflow_kind in {"daily", "scoring"}:
            failed = observed_workflow.outcome == "failed"
            observed_workflow.event("stage_finished", stage="resume_preparation", outcome="failed", metrics={})
            if not failed:
                observed_workflow.outcome = "partial" if workflow_kind == "daily" else "failed"
        show_workflow_recording(review_evaluation, all_jobs)
        with preserve_workflow_on_error(), scoring_log_place:
            render_persisted_scoring_log(st.session_state.get("resume_hash"))
    run_logs.show_log(st, "workflow", st.session_state.get("last_consolidated_daily_log", ()), place="results",
                      file_name=st.session_state.get("last_consolidated_daily_file"))

    # From here on the Jobs tab holds only jobs with a full description; the rest wait in their own tab.
    saved_jobs = all_jobs
    all_jobs, waiting_jobs, archived_jobs = split_jobs(saved_jobs)
    job_dates = [
        job_date
        for job_date in (
            pacific_date(job.get("sent_at"))
            for job in all_jobs
        )
        if job_date is not None
    ]

    search_text = st.text_input("Search", key="jobs-search", placeholder="Company or title",
                                help="Finds jobs with every word you type in the company or title, on every page.")
    filter_cols = st.columns([1.4, 1.8, 1.8, 1.3, 1.3, 1])

    with filter_cols[0]:
        status_filter = st.selectbox(
            "Status",
            options=[
                "All",
                "New",
                "Applied",
                "Removed",
                "Closed",
            ],
            index=1,
        )

    with filter_cols[1]:
        source_filter = st.selectbox(
            "Source",
            options=[
                "All",
                *sorted(
                    {
                        source
                        for job in all_jobs
                        for source in job_sources(job)
                    }
                ),
            ],
        )

    with filter_cols[2]:
        city_filter = st.selectbox(
            "City",
            options=[
                "All",
                *sorted(
                    {
                        get_city(job.get("location"))
                        for job in all_jobs
                    }
                ),
            ],
            key="all-jobs-city",
        )

    available_dates = sorted(set(job_dates))
    default_start_date, default_end_date = default_date_range(job_dates)

    start_date_input = default_start_date
    end_date_input = default_end_date

    start_date_key = "email_start_date_dropdown_v1"
    end_date_key = "email_end_date_dropdown_v1"

    for date_key in (start_date_key, end_date_key):
        if st.session_state.get(date_key) not in available_dates:
            st.session_state.pop(date_key, None)

    # End date follows the latest *completed* ingestion run (America/Los_Angeles
    # date), once per run; reruns and manual choices are left alone.
    if available_dates:
        apply_latest_ingestion_end_date(
            st.session_state, key=end_date_key, available_dates=available_dates,
            latest_run=latest_completed_ingestion_run(),
        )

    with filter_cols[3]:
        if available_dates:
            start_date_input = st.selectbox(
                "Start date",
                options=available_dates,
                index=available_dates.index(default_start_date),
                key=start_date_key,
                format_func=lambda value: value.strftime("%Y-%m-%d"),
            )
        else:
            st.caption("Load jobs first")

    with filter_cols[4]:
        if available_dates:
            end_date_input = st.selectbox(
                "End date",
                options=available_dates,
                # A session value (run-based or manual) wins; index 0 avoids
                # Streamlit's default-vs-Session-State conflict warning.
                index=(0 if end_date_key in st.session_state
                       else available_dates.index(default_end_date)),
                key=end_date_key,
                format_func=lambda value: value.strftime("%Y-%m-%d"),
            )

    if start_date_input <= end_date_input:
        selected_dates = (start_date_input, end_date_input)
    else:
        selected_dates = (end_date_input, start_date_input)

    with filter_cols[5]:
        scored_filter = st.selectbox(
            "AI score",
            options=[
                "All",
                "Scored",
                "Not scored",
            ],
        )

    extra_filter_cols = st.columns([1.4, 2, 2, 2, 1.4])

    with extra_filter_cols[0]:
        review_visibility_filter = st.selectbox(
            "Review view",
            options=list(REVIEW_FILTER_OPTIONS),
            index=0,
            help=(
                "All relevant (default) shows every relevant discovered job from every "
                "source, verified or not. Recommended shows scored jobs worth applying to: "
                "APPLY jobs with a complete, accepted description (official link verified "
                "or not) and other good fits whose verified posting is currently active. "
                "Needs review shows jobs awaiting a description, score or verification. "
                "Low fit keeps AI rejections and weak title matches. All also includes Low fit."
            ),
        )

    with extra_filter_cols[1]:
        recommendation_filter = st.selectbox(
            "Recommendation",
            options=[
                "All",
                "APPLY",
                "REVIEW",
                "SKIP",
                "Residency ineligible",
                "Not scored",
            ],
        )

    with extra_filter_cols[2]:
        fit_priority_filter = st.selectbox(
            "Fit / priority",
            options=FIT_PRIORITY_OPTIONS,
        )

    with extra_filter_cols[3]:
        description_state_filter = st.selectbox(
            "Description",
            options=[
                "All",
                *DESCRIPTION_STATE_LABELS.values(),
            ],
        )

    with extra_filter_cols[4]:
        work_type_filter = st.selectbox(
            "Work type",
            options=["All", *WORK_TYPES],
            key="jobs-work-type",
            help="Read from the location, title and full description. The employer's own posting wins.",
        )

    selected_title_fits = st.multiselect(
        "Title fit",
        options=[
            "Strong",
            "Possible",
            "Filtered out",
        ],
        default=[
            "Strong",
            "Possible",
            "Filtered out",
        ],
    )

    show_far = st.toggle(
        "Show jobs far from home", key="jobs-show-far",
        help=f"Hybrid and on-site jobs outside the home area of your resume{outside_accepted()}. All other jobs are "
             "always shown. New jobs that are far from home are not searched or scored.")
    far_count = st.empty()

    if isinstance(selected_dates, tuple):
        start_date, end_date = selected_dates
    else:
        start_date = selected_dates
        end_date = selected_dates

    filtered_jobs = job_search.search_jobs(all_jobs, search_text)
    search_steps = [(None, filtered_jobs)]      # what each filter left, to say where other matches are

    if status_filter != "All":
        filtered_jobs = [job for job in filtered_jobs if matches_status(job, status_filter)]
    search_steps.append(("Status", filtered_jobs))

    if source_filter != "All":
        filtered_jobs = [
            job
            for job in filtered_jobs
            if source_filter in job_sources(job)
        ]
    search_steps.append(("Source", filtered_jobs))

    if city_filter != "All":
        filtered_jobs = [
            job
            for job in filtered_jobs
            if get_city(job.get("location")) == city_filter
        ]
    search_steps.append(("City", filtered_jobs))

    if start_date and end_date:
        from src.ui.job_copies import any_copy_in_range
        filtered_jobs = [
            job
            for job in filtered_jobs
            if (
                any_copy_in_range(job, start_date, end_date)
            )
        ]
    search_steps.append(("the dates", filtered_jobs))

    if scored_filter == "Scored":
        filtered_jobs = [
            job
            for job in filtered_jobs
            if job.get("ai_score") is not None
        ]
    elif scored_filter == "Not scored":
        filtered_jobs = [
            job
            for job in filtered_jobs
            if job.get("ai_score") is None
        ]
    search_steps.append(("AI score", filtered_jobs))

    if recommendation_filter == "Not scored":
        filtered_jobs = [
            job
            for job in filtered_jobs
            if job.get("ai_score") is None and effective_recommendation(job) != "skip"
        ]
    elif recommendation_filter != "All":
        filtered_jobs = [
            job
            for job in filtered_jobs
            if STATUS_LABELS.get(effective_recommendation(job)) == recommendation_filter
        ]
    search_steps.append(("Recommendation", filtered_jobs))

    if fit_priority_filter != "All":
        filtered_jobs = [
            job
            for job in filtered_jobs
            if fit_priority_label(job) == fit_priority_filter
        ]
    search_steps.append(("Fit / priority", filtered_jobs))

    if description_state_filter != "All":
        filtered_jobs = [
            job
            for job in filtered_jobs
            if DESCRIPTION_STATE_LABELS.get(
                job.get("description_state")
            )
            == description_state_filter
        ]
    search_steps.append(("Description", filtered_jobs))

    if work_type_filter != "All":
        filtered_jobs = [job for job in filtered_jobs if job.get("work_type") == work_type_filter]
    search_steps.append(("Work type", filtered_jobs))

    selected_title_categories = {
        category
        for category, label in TITLE_FIT_LABELS.items()
        if label in selected_title_fits
    }

    filtered_jobs = [
        job
        for job in filtered_jobs
        if matches_title_categories(job, selected_title_categories)
    ]
    search_steps.append(("Title fit", filtered_jobs))

    pre_review_visibility_jobs = filtered_jobs
    review_bucket_counts = count_job_review_buckets(
        hide_far_jobs(pre_review_visibility_jobs, show_far)[0], evaluation=review_evaluation
    )
    filtered_jobs = filter_jobs_by_review_filter(
        pre_review_visibility_jobs,
        review_visibility_filter, evaluation=review_evaluation,
    )
    search_steps.append(("Review view", filtered_jobs))
    filtered_jobs, far_jobs = hide_far_jobs(filtered_jobs, show_far)
    if far_jobs:
        far_count.caption(f"{far_note(len(far_jobs))} from this list.")
    if search_text.strip() and st.session_state["show_saved_jobs"]:
        elsewhere = job_search.hidden_note(
            search_steps, job_search.search_jobs(waiting_jobs, search_text),
            job_search.search_jobs(archived_jobs, search_text), evaluation=review_evaluation, show_far=show_far)
        st.caption(f"{len(filtered_jobs)} found here" + (f"; {elsewhere}." if elsewhere else "; no other matches."))

    visible_applied_count = sum(
        1
        for job in all_jobs
        if job.get("application_status") == "applied"
    )
    visible_new_count = sum(
        1
        for job in all_jobs
        if matches_status(job, "New")
    )
    visible_closed_count = sum(matches_status(job, "Closed") for job in all_jobs)
    visible_removed_count = sum(
        1
        for job in all_jobs
        if job.get("application_status") == "removed"
    )
    ai_scored_count = sum(
        1
        for job in all_jobs
        if job.get("ai_score") is not None
    )
    title_filtered_count = sum(
        1
        for job in all_jobs
        if job.get("title_classification") == "FILTERED_OUT"
    )
    needs_enrichment_count = sum(
        1
        for job in saved_jobs
        if job.get("description_state") == "NEEDS_ENRICHMENT"
    )
    full_jd_count = sum(
        1
        for job in all_jobs
        if job.get("description_state") == "FULL_JD"
    )
    partial_jd_count = sum(
        1
        for job in saved_jobs
        if job.get("description_state") == "PARTIAL_JD"
    )

    pagination_filter_state = (
        status_filter,
        source_filter,
        city_filter,
        start_date.isoformat() if start_date else None,
        end_date.isoformat() if end_date else None,
        scored_filter,
        review_visibility_filter,
        recommendation_filter,
        fit_priority_filter,
        description_state_filter,
        tuple(selected_title_fits),
        search_text.strip(),
        work_type_filter,
        show_far,
    )

    if st.session_state.get(JOBS_FILTER_STATE_KEY) != pagination_filter_state:
        st.session_state[JOBS_PAGE_KEY] = 1
        st.session_state[JOBS_FILTER_STATE_KEY] = pagination_filter_state

    pagination_cols = st.columns([1.1, 1, 1.1, 1.4, 4])

    with pagination_cols[3]:
        page_size = st.selectbox(
            "Jobs per page",
            options=list(PAGE_SIZE_OPTIONS),
            key=JOBS_PAGE_SIZE_KEY,
        )

    if st.session_state.get(JOBS_PREVIOUS_PAGE_SIZE_KEY) != page_size:
        st.session_state[JOBS_PAGE_KEY] = 1
        st.session_state[JOBS_PREVIOUS_PAGE_SIZE_KEY] = page_size

    preview_page = paginate_items(
        filtered_jobs,
        int(st.session_state.get(JOBS_PAGE_KEY, 1)),
        int(page_size),
    )
    st.session_state[JOBS_PAGE_KEY] = preview_page.current_page

    with pagination_cols[0]:
        previous_clicked = st.button(
            "Previous",
            disabled=(
                preview_page.total_pages == 0
                or preview_page.current_page <= 1
            ),
            key="jobs-page-previous",
        )

    with pagination_cols[2]:
        next_clicked = st.button(
            "Next",
            disabled=(
                preview_page.total_pages == 0
                or preview_page.current_page >= preview_page.total_pages
            ),
            key="jobs-page-next",
        )

    if previous_clicked:
        st.session_state[JOBS_PAGE_KEY] = preview_page.current_page - 1
    elif next_clicked:
        st.session_state[JOBS_PAGE_KEY] = preview_page.current_page + 1

    page = paginate_items(
        filtered_jobs,
        int(st.session_state.get(JOBS_PAGE_KEY, 1)),
        int(page_size),
    )
    st.session_state[JOBS_PAGE_KEY] = page.current_page

    page_label = (
        f"Page {page.current_page} of {page.total_pages}"
        if page.total_pages
        else "Page 0 of 0"
    )
    page_range_label = (
        f"Showing {page.start_number}-{page.end_number}"
        if page.total_items
        else "Showing 0"
    )

    with pagination_cols[1]:
        st.caption(page_label)

    st.caption(
        f"{page.total_items} jobs match filters. "
        f"{page_range_label}. {page_label}. "
        f"{len(all_jobs)} jobs with a full description; {len(waiting_jobs)} waiting and "
        f"{len(archived_jobs)} archived without one. "
        "Card states on this filter: " + (", ".join(
            f"{state} {count}" for state, count in sorted(
                Counter(job_card_state(job) for job in filtered_jobs).items())) or "none") + ". "
        f"Review buckets before Review view filter: "
        f"Recommended {review_bucket_counts[REVIEW_BUCKET_RECOMMENDED]}, "
        f"Needs review {review_bucket_counts[REVIEW_BUCKET_NEEDS_REVIEW]}, "
        f"Low fit {review_bucket_counts[REVIEW_BUCKET_LOW_FIT]}. "
        f"AI-scored: {ai_scored_count}. "
        f"Needs enrichment: {needs_enrichment_count}. "
        f"Full JD: {full_jd_count}. Partial JD: {partial_jd_count}. "
        f"New: {visible_new_count}. Applied: {visible_applied_count}. "
        f"Removed: {visible_removed_count}. Closed: {visible_closed_count}. "
        f"Title-classified as filtered out: {title_filtered_count}"
    )

    if not filtered_jobs and st.session_state["show_saved_jobs"]:
        st.info("No jobs match the selected filters.")

    page_history = similar_role_summaries(st.session_state, page.items)
    bulk_remove.render_job_list(
        st.session_state, page.items, page_history, render_job_listing,
        view=(pagination_filter_state, page.current_page, int(page_size), st.session_state.get("resume_hash")))

def search_boards_now():
    board_run = Workflow("job_boards")                  # the search alone saves its logs too (J-07)

    def work():
        st.session_state["board_search_result"] = (report := job_board_step(again=True, workflow=board_run)) \
            and report.data()
    try:
        run_lock.run_to_the_end(work)
    finally:
        if board_run.outcome == "completed" and not st.session_state.get("board_search_result"):
            board_run.outcome = "partial"
        board_run.finish()
    if st.session_state["board_search_result"]:
        st.session_state["show_saved_jobs"] = True
        st.rerun()


def keep_filtered_job(posting_key):
    from src.ats_search import run as board_search
    if not run_lock.acquire():
        st.session_state["keep_filtered_result"] = run_lock.MESSAGE
        return
    try:
        board_search.keep(posting_key)
        st.session_state["keep_filtered_result"] = "Kept. The job is in Jobs, or in Waiting for description until its text is read."
        invalidate_data(st.session_state, "filtered job kept")
    finally:
        run_lock.release()


with board_search_tab:
    st.subheader("Job board search")
    if may_start(job_board_search.render_search(st)):
        search_boards_now()
    if board_result := st.session_state.get("board_search_result"):
        run_summary.render_job_boards(st, board_result)

with filtered_out_tab:
    st.subheader("Filtered out")
    if keep_result := st.session_state.pop("keep_filtered_result", None):
        st.info(keep_result)
    if not st.session_state["show_saved_jobs"]:
        st.info("Load your jobs first: choose Show saved jobs in the sidebar.")
    else:
        filtered_cached = st.session_state.get("filtered_out_snapshot")
        if filtered_cached is None or filtered_cached["key"] != st.session_state.get("dataset_version", 0):
            with preserve_workflow_on_error():
                filtered_cached = {"key": st.session_state.get("dataset_version", 0), "rows": job_board_search.load_filtered_out()}
            st.session_state["filtered_out_snapshot"] = filtered_cached
        job_board_search.render_filtered_out(st, filtered_cached["rows"], keep_filtered_job)

with waiting_tab:
    st.subheader("Waiting for description")
    if not st.session_state["show_saved_jobs"]:
        st.info("Load your jobs first: choose Show saved jobs in the sidebar.")
    else:
        if search_text.strip():
            st.caption(f'Only jobs that match "{search_text.strip()}", typed in the search box of the Jobs tab.')
        if st.session_state.get("waiting-search") != search_text.strip():
            st.session_state["waiting-search"] = search_text.strip()
            st.session_state["waiting-page"] = 1
        render_waiting(st, job_search.search_jobs(waiting_jobs, search_text),
                       job_search.search_jobs(archived_jobs, search_text), render_job_listing, PAGE_SIZE_OPTIONS, paginate_items,
                       lambda jobs: similar_role_summaries(st.session_state, jobs),
                       lambda jobs: filter_jobs_by_review_filter(jobs, REVIEW_FILTER_ALL_RELEVANT), show_far)

if st.session_state["show_saved_jobs"]:
    load_other_tabs_data()

with repeats_tab:
    st.subheader("Repeats")
    if not st.session_state["show_saved_jobs"]:
        st.info("Choose Show saved jobs to load repeated jobs.")
    else:
        repeated = repeats_snapshot()
        render_repeats(st, repeated["jobs"], repeated["pairs"],
                       {job["record_key"]: job for job in st.session_state.get("jobs_snapshot", [])},
                       repeated["unproven"], separate_copy, remove_company_pair)

with pending_verification_tab:
    st.subheader("Pending Verification")
    if not st.session_state["show_saved_jobs"]:
        st.info("Choose Show saved jobs to load pending discovery listings.")
    else:
        from src.ui.pending_verification import pending_verification_rows, render_pending_verification
        pending_days = st.number_input("Discovery window (days)", min_value=1, max_value=30, value=5,
                                      help="Uses first discovery across proven posting aliases, not the last enrichment attempt.")
        pending_now = review_evaluation[1]
        pending_key = (st.session_state.get("jobs_snapshot_version", 0), int(pending_days),
                       pending_now.replace(minute=0, second=0, microsecond=0))
        pending_cached = st.session_state.get("pending_verification_snapshot")
        if pending_cached is None or pending_cached["key"] != pending_key:
            pending_cached = {"key": pending_key, "as_of": pending_now,
                "rows": pending_verification_rows(st.session_state.get("jobs_snapshot", []),
                                                  saved_jobs, days=int(pending_days), now=pending_now)}
            st.session_state["pending_verification_snapshot"] = pending_cached
        st.caption("Rolling discovery window as of " + pending_cached["as_of"].isoformat() +
                   ". Refresh saved jobs to reload persisted verification results.")
        render_pending_verification(st, pending_cached["rows"])


def check_missing_requirements(jobs):
    def work():
        try:
            with st.spinner(f"Checking {len(jobs)} jobs…"):
                st.session_state["missing_requirements_result"] = run_missing_requirements_check(
                    jobs, resolve_display_resume_hash(st.session_state.get("resume_hash"))).line()
        except DailyWorkflowError as error:
            st.session_state["missing_requirements_result"] = str(error)
        invalidate_data(st.session_state, "missing requirements checked")
    run_lock.run_to_the_end(work)
    st.rerun()


with operations_tab:
    with preserve_workflow_on_error():
        st.subheader("Run summary")
        saved_runs = run_summary.saved_runs()
        if saved_runs:
            chosen_run = st.selectbox("Run", range(len(saved_runs)), key="run-summary-choice",
                                      format_func=lambda index: run_summary.run_label(saved_runs[index]))
            run_summary.render(st, saved_runs[chosen_run or 0])
        else:
            st.caption("No run has been saved yet.")
        st.subheader("Run logs")
        run_logs.show_saved_logs(st)

    if not st.session_state["show_saved_jobs"]:
        st.info("Choose Show saved jobs to load pipeline diagnostics.")
    else:
        st.subheader("Pipeline Status")

        current_backlog = scoring_snapshot(st.session_state,
            st.session_state.get("resume_hash"), int(daily_minimum_rule_score),
            load_scoring_backlog_status)
        operation_metrics = operation_snapshot(st.session_state,
            st.session_state.get("resume_hash"), int(daily_minimum_rule_score),
            saved_jobs, current_backlog, load_pipeline_operation_metrics)

        metric_cols = st.columns(4)
        metric_cols[0].metric("Raw jobs", operation_metrics["raw_jobs"])
        metric_cols[1].metric("Exact postings", operation_metrics["exact_postings"])
        metric_cols[2].metric("Reviewable jobs", operation_metrics["reviewable_jobs"])
        metric_cols[3].metric("AI-score eligible", operation_metrics["ai_score_eligible"])

        status_cols = st.columns(4)
        status_cols[0].metric("New", operation_metrics["new_jobs"])
        status_cols[1].metric("Applied", operation_metrics["applied_jobs"])
        status_cols[2].metric("Removed", operation_metrics["removed_jobs"])
        status_cols[3].metric("AI-scored", operation_metrics["ai_scored"])

        description_cols = st.columns(4)
        description_cols[0].metric("Needs enrichment", operation_metrics["needs_enrichment"])
        description_cols[1].metric("Full JD", operation_metrics["full_jd"])
        description_cols[2].metric("Partial JD", operation_metrics["partial_jd"])
        description_cols[3].metric("Rejected enrichment", operation_metrics["rejected_enrichment"])

        attempts = operation_metrics["enrichment_attempts"]
        attempt_cols = st.columns(5)
        attempt_cols[0].metric("Attempts", sum(attempts.values()))
        attempt_cols[1].metric("Successes", attempts.get("enriched", 0))
        attempt_cols[2].metric("Blocked", attempts.get("blocked", 0))
        attempt_cols[3].metric("No description", attempts.get("no_description", 0))
        attempt_cols[4].metric("Fetch errors", attempts.get("fetch_error", 0))

        st.subheader("Runnable enrichment and employer verification")
        try:
            queue_stats = enrichment_queue_statistics(enrichment_limit, retry_deferred_lookups, recent_hidden_recovery)
            if recent_hidden_recovery:
                st.caption(f"Discovery window: {queue_stats['recovery_cutoff']} through {queue_stats['recovery_as_of']}")
                st.dataframe([{"Source": source, **counts} for source, counts in
                              queue_stats['recovery_by_source'].items()], hide_index=True)
            st.write({name: queue_stats[name] for name in (
                "fresh_description", "eligible_deferred_retries", "employer_verification_pending",
                "full_jd_employer_pending", "fit_recommended_employer_pending", "cooldown",
                "excluded", "retry_disabled", "runnable", "selected")})
            if "selected_by_geography" in queue_stats:
                st.write("Selected by location", {
                    GROUP_NAMES[group]: queue_stats["selected_by_geography"][group]
                    for group in ORDERED_GROUPS if group in queue_stats["selected_by_geography"]})
                st.write("Selected by source", queue_stats["selected_by_source"])
                st.caption(f"Resuming {queue_stats['resumed']} unvisited turns. "
                           f"Deferred by manual limits {queue_stats['manual_deferrals']}.")
            st.caption("Counts overlap; eligible retries include employer-only work. "
                       "Pending verification is not a visible or active posting.")
            st.dataframe([
                {"Source": source,
                 "Pending employer identity (all New)": queue_stats['pending_employer_all_new_by_source'][source],
                 "Eligible-role pending verification": count}
                for source, count in queue_stats["pending_employer_by_source"].items()
            ], hide_index=True)
        except Exception:
            st.caption("Runnable queue diagnostics unavailable; ingest jobs and refresh the saved view.")

        st.subheader("Missing requirements")
        if missing_result := st.session_state.pop("missing_requirements_result", None):
            st.info(missing_result)
        not_checked = missing_requirements.unchecked(saved_jobs)
        next_checked = not_checked[:missing_requirements.MAX_JOBS_PER_RUN]
        st.caption(f"{len(not_checked)} open jobs scoring {missing_requirements.REVIEW_MIN_SCORE} or more are not checked yet. One click checks at most "
                   f"{missing_requirements.MAX_JOBS_PER_RUN}. The cost is an estimate; the AI's thinking can change it.")
        if may_start(st.button(
                f"Check {len(next_checked)} jobs (about ${missing_requirements.estimated_cost(next_checked):.2f})",
                key="check-missing-requirements", disabled=not next_checked)):
            check_missing_requirements(next_checked)

        st.caption(
            "Use the sidebar daily run controls to ingest email folders "
            "and score only jobs that do not already have a current AI score."
        )
