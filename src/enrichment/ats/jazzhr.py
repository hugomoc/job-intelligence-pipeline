"""Thin JazzHR candidate discovery from a tenant's public applytojob.com listing."""

from __future__ import annotations

import re
from urllib.parse import urljoin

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


SOURCE = "jazzhr"
LISTING_URL = "https://{tenant}.applytojob.com/apply"
MAX_SLUG_GUESSES = 2
_POSTING_PATH = re.compile(r"^/apply/([A-Za-z0-9]{6,24})(?:/|$)")


def parse_jazzhr_listing(
    html_text: str,
    base_url: str,
    company_name: str | None,
) -> list[OfficialJobCandidate]:
    soup = BeautifulSoup(html_text, "html.parser")
    candidates: list[OfficialJobCandidate] = []
    for anchor in soup.find_all("a", href=True):
        url = urljoin(base_url, anchor["href"])
        path = re.sub(r"^https://[^/]+", "", url)
        match = _POSTING_PATH.match(path)
        title = clean_text(anchor.get_text(" ", strip=True))
        if not match or not title or not url.startswith(base_url.rsplit("/apply", 1)[0]):
            continue
        candidate = make_candidate(url=url, title=title, company=company_name, location=None,
                                   source=SOURCE, job_id=match.group(1))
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
        candidates.extend(parse_jazzhr_listing(response.text, listing, company_name))
        if candidates:
            break

    return filter_and_rank_candidates(job=job, candidates=candidates)
