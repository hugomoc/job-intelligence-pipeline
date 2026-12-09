"""Thin Workable candidate discovery using the public account widget feed."""

from __future__ import annotations

import httpx

from src.enrichment.ats.base import (
    OfficialJobCandidate,
    company_slug_candidates,
    filter_and_rank_candidates,
    make_candidate,
    response_json,
    safe_get,
)


SOURCE = "workable"
WIDGET_URL = "https://apply.workable.com/api/v1/widget/accounts/{account}"
# Bounded guessing: an unknown employer costs at most this many probes here.
MAX_SLUG_GUESSES = 2


def posting_url(account: str, shortcode: str) -> str:
    return f"https://apply.workable.com/{account}/j/{shortcode}/"


def parse_workable_jobs(
    payload: object,
    account: str,
    company_name: str | None,
) -> list[OfficialJobCandidate]:
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list):
        return []

    candidates: list[OfficialJobCandidate] = []
    for item in jobs:
        if not isinstance(item, dict) or not item.get("shortcode"):
            continue
        # The feed's own link may be a tenantless short link; build the
        # tenant-qualified posting URL from this account and shortcode.
        location = ", ".join(str(item[key]) for key in ("city", "state", "country") if item.get(key)) or None
        candidate = make_candidate(
            url=posting_url(account, str(item["shortcode"])),
            title=item.get("title"),
            company=company_name,
            location=location,
            source=SOURCE,
            job_id=item.get("shortcode"),
        )
        if candidate:
            candidates.append(candidate)
    return candidates


def discover_candidates(
    job: dict,
    client: httpx.Client,
) -> list[OfficialJobCandidate]:
    company_name = str(job.get("company_name") or "")
    candidates: list[OfficialJobCandidate] = []

    for account in company_slug_candidates(company_name)[:MAX_SLUG_GUESSES]:
        response = safe_get(client, WIDGET_URL.format(account=account))
        if response is None:
            continue
        candidates.extend(parse_workable_jobs(response_json(response), account, company_name))
        if candidates:
            break

    return filter_and_rank_candidates(job=job, candidates=candidates)
