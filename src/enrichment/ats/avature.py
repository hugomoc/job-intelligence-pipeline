"""Thin Avature candidate discovery from a tenant's public SearchJobs listing."""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from src.enrichment.ats.base import (
    OfficialJobCandidate,
    clean_text,
    company_slug_candidates,
    filter_and_rank_candidates,
    make_candidate,
    safe_get,
)


SOURCE = "avature"
LISTING_URL = "https://{tenant}.avature.net/careers/SearchJobs"
MAX_SLUG_GUESSES = 2


def parse_avature_listing(
    html_text: str,
    base_url: str,
    company_name: str | None,
) -> list[OfficialJobCandidate]:
    from src.verified_posting_identity import additive_ats_posting_scope

    host = urlsplit(base_url).hostname
    soup = BeautifulSoup(html_text, "html.parser")
    candidates: list[OfficialJobCandidate] = []
    for anchor in soup.find_all("a", href=True):
        url = urljoin(base_url, anchor["href"])
        scope = additive_ats_posting_scope(url)
        title = clean_text(anchor.get_text(" ", strip=True))
        # Only this tenant's own JobDetail postings.
        if not scope or scope[0] != SOURCE or urlsplit(url).hostname != host or not title:
            continue
        candidate = make_candidate(url=url, title=title, company=company_name, location=None,
                                   source=SOURCE, job_id=scope[2])
        if candidate:
            candidates.append(candidate)
    return candidates


def discover_candidates(
    job: dict,
    client: httpx.Client,
) -> list[OfficialJobCandidate]:
    company_name = str(job.get("company_name") or "")
    candidates: list[OfficialJobCandidate] = []

    for slug in company_slug_candidates(company_name)[:MAX_SLUG_GUESSES]:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug):
            continue
        listing = LISTING_URL.format(tenant=slug)
        response = safe_get(client, listing)
        if response is None:
            continue
        candidates.extend(parse_avature_listing(response.text, listing, company_name))
        if candidates:
            break

    return filter_and_rank_candidates(job=job, candidates=candidates)
