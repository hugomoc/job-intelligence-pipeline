"""Choose safe job links for the Streamlit job card."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from src.enrichment.ats.greenhouse import greenhouse_posting_scope
from src.enrichment.official_job_resolver import is_aggregator_job
from src.enrichment.retrieval_policy import protected_ziprecruiter_url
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


MANUAL_LOOKUP_REQUIRED = "Manual application lookup required"
MANUAL_LOOKUP_NOTE = ("No usable application link is stored for this job; "
                      "look up the employer's posting manually.")


def select_job_open_target(job: dict[str, Any]) -> JobOpenTarget:
    target = _select_job_open_target(job)
    if protected_ziprecruiter_url(target.url):
        target = JobOpenTarget("Employer link pending", None,
            "The ZipRecruiter alert link is reserved for identifying the email card.")
    if not target.url:
        # The fit recommendation stands; only the destination is missing.
        return replace(target, note=" ".join(filter(None, (target.note, MANUAL_LOOKUP_NOTE))))
    if login_required_third_party(target.url):
        target = JobOpenTarget(LOGIN_REQUIRED_LABEL, target.url, LOGIN_REQUIRED_NOTE)
    if residency_restriction(job):
        target = replace(target, label="Inspect posting")
    return replace(target, url=public_job_navigation_url(target.url))


def _select_job_open_target(job: dict[str, Any]) -> JobOpenTarget:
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

    if is_aggregator_job(job):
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
