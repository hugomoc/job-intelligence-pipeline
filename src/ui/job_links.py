"""Choose safe job links for the Streamlit job card."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from src.enrichment.ats.greenhouse import greenhouse_posting_scope
from src.enrichment.company_pages import alert_opens_posting, description_page, posting_for_button
from src.enrichment.official_job_resolver import is_aggregator_job
from src.enrichment.retrieval_policy import unsafe_alert_link, unsafe_recovered_link
from src.residency_eligibility import residency_restriction
from src.ui.job_visibility import has_verified_non_aggregator_official_url
from src.verified_posting_identity import JOB_ID_QUERY_PARAMETERS


OFFICIAL_FOUND_VERIFIED = "FOUND_VERIFIED"
OFFICIAL_MATCHED_UNVERIFIED = "MATCHED_UNVERIFIED"
_GREENHOUSE_PUBLIC_HOSTS = {
    "boards-api.greenhouse.io": "job-boards.greenhouse.io",
    "boards-api.eu.greenhouse.io": "job-boards.eu.greenhouse.io",
}


@dataclass(frozen=True)
class JobOpenTarget:
    label: str
    url: str | None
    note: str | None = None


def identity_validation_passed(job: dict[str, Any]) -> bool:
    if job.get("enrichment_status") != "enriched":
        return False

    confidence = job.get("identity_confidence")

    if confidence is None:
        return True

    try:
        return float(confidence) >= 0.78
    except (TypeError, ValueError):
        return False


def matched_identity_passed(job: dict[str, Any]) -> bool:
    """A stored matched posting keeps its link through a later transient failure.

    MATCHED_UNVERIFIED is persisted only after the save guard validated the
    posting's identity; the latest attempt's status (e.g. blocked) does not
    revoke it. The stored identity confidence must still pass.
    """
    return identity_validation_passed(dict(job, enrichment_status="enriched"))


def public_job_navigation_url(url: str | None) -> str | None:
    """Turn a Greenhouse API detail URL into a readable posting for navigation."""
    if (not url or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url)
            or re.search(r"%(?![0-9a-fA-F]{2})", url)):
        return url
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
        public_host = _GREENHOUSE_PUBLIC_HOSTS.get(host)
        if (parts.scheme != "https" or not public_host
                or parts.netloc.lower() not in (host, f"{host}:443")):
            return url
        scope = greenhouse_posting_scope(url)
    except ValueError:
        return url
    if scope is None:
        return url

    _, board, job_id = scope
    api_path = f"/v1/boards/{board}/jobs/{job_id}"
    if not job_id.isascii() or parts.path not in (api_path, api_path + "/"):
        return url
    if any(name.casefold() in JOB_ID_QUERY_PARAMETERS | {"id"} and value != job_id
           for name, value in parse_qsl(parts.query, keep_blank_values=True)):
        return url

    # API query controls and fragments do not belong to the public URL.
    return f"https://{public_host}/{board}/jobs/{job_id}"


# P10: third-party job boards where applying requires an account sign-in on
# that board (user-confirmed for ClearanceJobs). Presentation only: such a link
# is never employer/ATS evidence, verification or a reason to automate sign-in.
LOGIN_REQUIRED_THIRD_PARTY_DOMAINS = ("clearancejobs.com",)
LOGIN_REQUIRED_LABEL = "Open third-party listing (sign-in required)"
LOGIN_REQUIRED_NOTE = ("Third-party listing; applying requires signing in to that site. "
                       "Not a verified employer posting. Current actionability is unknown.")


def login_required_third_party(url: str | None) -> bool:
    try:
        host = (urlsplit(str(url or "")).hostname or "").casefold().rstrip(".")
    except ValueError:
        return False
    return any(host == domain or host.endswith("." + domain) for domain in LOGIN_REQUIRED_THIRD_PARTY_DOMAINS)


# R-01: what automatic recovery has done for a job that has no usable link.
# Only finished recovery asks the person to look the posting up.
LINK_PENDING = "Link recovery pending"
LINK_DEFERRED_BUDGET = "Link recovery deferred: search budget"
LINK_DEFERRED_COOLDOWN = "Link recovery deferred: source cooldown"
LINK_DEFERRED_SEARCH = "Link recovery deferred: search unavailable"
LINK_NOT_FOUND = "No usable application link found"
LINK_NOT_STORED = "No application link stored"
_UNSAFE_LINK_NOTES = {
    "protected_alert": "The original alert link is reserved for identifying the email card.",
    "membership": "The original alert link leads to a membership page.",
    "authentication": "The original alert link leads to a sign-in page.",
    "application_form": "The original alert link leads directly to an application form.",
}


def automatic_recovery_applies(job: dict[str, Any]) -> bool:
    """The daily queue still works on this posting (its own relevance rules)."""
    from src.actionability import is_fit_recommended
    from src.job_title_filter import classify_job_title
    title = classify_job_title(job.get("title"))
    return (str(job.get("application_status") or "new").lower() == "new"
            and title.category in {"STRONG_MATCH", "POSSIBLE_MATCH"} and title.matched_pattern is not None
            and not job.get("critical_skill_gaps") and not job.get("far_from_home")
            and (not job.get("has_current_complete_ai_assessment") or is_fit_recommended(job)))


def missing_link_state(job: dict[str, Any], now=None) -> tuple[str, str]:
    """(label, explanation) for a job without a usable link, from stored state only."""
    from datetime import timedelta
    from src.enrich_jobs import EXPIRED_HTTP_STATUSES
    from src.enrichment.official_job_resolver import guessed_board_owed, paid_search_pending
    from src.enrichment.staffing_agencies import is_staffing_agency
    from src.ui.job_pipeline_state import (
        OFFICIAL_RETRY_COOLDOWN_DAYS, as_utc_datetime, is_official_retry_in_cooldown,
    )
    if not automatic_recovery_applies(job):
        return LINK_NOT_STORED, "No usable link is stored, and automatic recovery does not process this job."
    status = str(job.get("official_url_status") or "").strip()
    error = str(job.get("enrichment_error_message") or "")
    if paid_search_pending(job):
        if job.get("pending_paid_search_since") is not None and "public search has not completed" in error.casefold() \
                and "request budget exhausted" not in error:
            return LINK_DEFERRED_SEARCH, "Public search could not finish; it resumes automatically."
        return LINK_DEFERRED_BUDGET, "Public search is waiting for its request budget; it resumes automatically."
    if job.get("enrichment_status") == "official_resolution_only" and "cooldown active" in error:
        return LINK_DEFERRED_COOLDOWN, "The alert site asked for a pause; its page is read automatically in a later run."
    if job.get("enrichment_http_status") in EXPIRED_HTTP_STATUSES:
        return LINK_NOT_FOUND, ("The alert's listing page is gone, which ends automatic retries; "
                                "look up the employer's posting manually.")
    if guessed_board_owed(job):
        return LINK_DEFERRED_COOLDOWN, ("Public search found none; a job board that asked for a pause "
                                        "is checked automatically in a later run.")
    if status in {"SEARCH_DEFERRED", "ERROR"}:
        return LINK_DEFERRED_SEARCH, "Public search could not finish; it is retried automatically."
    if is_staffing_agency(job.get("company_name")) and job.get("enrichment_status"):
        return LINK_NOT_FOUND, "Staffing agency posting: look it up on the agency's site manually."
    if not status:
        return LINK_PENDING, "Automatic recovery has not finished for this job yet."
    if not is_official_retry_in_cooldown(job, now):
        return LINK_PENDING, "An earlier attempt found no usable link; an automatic retry is due."
    attempted = as_utc_datetime(job.get("official_url_resolved_at") or job.get("enrichment_attempted_at"))
    retry = attempted + timedelta(days=OFFICIAL_RETRY_COOLDOWN_DAYS)
    return LINK_NOT_FOUND, (f"Automatic recovery found none and retries after {retry.date().isoformat()}; "
                            "until then, look up the employer's posting manually.")


def select_job_open_target(job: dict[str, Any]) -> JobOpenTarget:
    """Verified careers/ATS posting, then a matched posting, then the company's own saved page,
    then a permitted alert link, and last the page the description was read from.

    Every tier passes the same destination policy, whatever the alert's source.
    """
    unsafe = {field: unsafe_recovered_link(job, field)
              for field in ("official_job_url", "resolved_candidate_url")}
    unsafe["apply_url"] = unsafe_alert_link(job)   # its shape, or the page it was seen to open
    company_page = posting_for_button(job)         # before a blocked alert link, maybe this very page, is removed
    target = _select_job_open_target(dict(job, **{field: None for field, reason in unsafe.items() if reason}), company_page)
    if not target.url and (source_page := description_page(job)):
        # J-40: a job whose description was read from a page that may be opened is never without a link.
        target = JobOpenTarget("Open description source", source_page,
                               "The page this description was read from; not an employer link.")
    if not target.url:
        # The fit recommendation stands; only the destination is missing.
        if unsafe["official_job_url"] and job.get("official_url_status") == "FOUND_VERIFIED":
            return JobOpenTarget(LINK_NOT_FOUND, None, "The employer posting is verified, but its only stored link opens "
                                 "a protected page; look up the posting on the employer's site manually.")
        label, note = missing_link_state(job)
        return JobOpenTarget(label, None, " ".join(filter(None, (_UNSAFE_LINK_NOTES.get(unsafe["apply_url"]), note))))
    if login_required_third_party(target.url):
        target = JobOpenTarget(LOGIN_REQUIRED_LABEL, target.url, LOGIN_REQUIRED_NOTE)
    if residency_restriction(job):
        target = replace(target, label="Inspect posting")
    return replace(target, url=public_job_navigation_url(target.url))


def _select_job_open_target(job: dict[str, Any], company_page: str | None = None) -> JobOpenTarget:
    official_url = str(job.get("official_job_url") or "").strip()
    official_status = str(job.get("official_url_status") or "").strip()

    from src.job_domains import is_third_party_url
    if official_url and is_third_party_url(official_url):
        return JobOpenTarget("Inspect third-party listing", official_url,
            "Third-party listing; not verified employer/ATS evidence. Current actionability is unknown.")

    if has_verified_non_aggregator_official_url(job):
        from src.actionability import effective_status
        status = effective_status(job)
        if status != "ACTIVE":
            return JobOpenTarget(
                label="Open official job" if status == "UNKNOWN" else "Inspect posting (" + status.lower().replace("_", " ") + ")",
                url=official_url,
                note="Current actionability is unconfirmed." if status == "UNKNOWN" else "Posting is not currently actionable for a new application.",
            )
        return JobOpenTarget(
            label="Open official job",
            url=official_url,
            note="Verified official employer/ATS posting.",
        )

    resolved_url = str(job.get("resolved_candidate_url") or "").strip()
    if (official_status == OFFICIAL_MATCHED_UNVERIFIED and resolved_url
            and matched_identity_passed(job)):
        # P1c-1: the existing matched-posting presentation, also for aggregator
        # alerts. Same job, employer ownership not verified.
        return JobOpenTarget(
            label="Open matched posting (not verified)",
            url=resolved_url,
            note="Resolved page passed identity validation.",
        )

    company_target = JobOpenTarget(
        label="Open company posting (not verified)",
        url=company_page,
        note="Saved page of this job on the company's own site; not verified as its official posting.",
    ) if company_page and not alert_opens_posting(job, company_page) else None

    if is_aggregator_job(job):
        if company_target:
            return company_target
        from src.ui.pending_verification import usable_source_url
        source_url = str(job.get("apply_url") or "").strip()
        return JobOpenTarget(
            label="Open original source listing — unverified",
            url=source_url if usable_source_url(source_url) else None,
            note="Aggregator listing. Employer posting and current activity are not verified.",
        )

    resolved_url = str(job.get("resolved_candidate_url") or "").strip()

    if resolved_url and identity_validation_passed(job):
        # An identity-matched candidate page is not a verified official posting.
        return JobOpenTarget(
            label=("Open verified job" if official_status == OFFICIAL_FOUND_VERIFIED
                   else "Open matched posting (not verified)"),
            url=resolved_url,
            note="Resolved page passed identity validation.",
        )

    if company_target:
        return company_target

    source_url = str(job.get("apply_url") or "").strip()

    if official_status and official_status != OFFICIAL_FOUND_VERIFIED:
        return JobOpenTarget(
            label="Open source page",
            url=source_url or None,
            note=f"Official job link status: {official_status}.",
        )

    return JobOpenTarget(
        label="Open job",
        url=source_url or None,
        note="Verified official application link unavailable; this opens the source listing.",
    )
