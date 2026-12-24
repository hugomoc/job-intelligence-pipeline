"""careers-page.com (Manatal): a company's public job list and its postings.

A company's page is https://www.careers-page.com/{company} (older links use
{company}.careers-page.com). Its own page reads the job list from the public endpoint
/api/v1.0/c/{company}/jobs/, which accepts a search; each posting,
https://www.careers-page.com/{company}/job/{code}, carries JobPosting JSON-LD. The
application form (/apply) and referral pages are never opened.
"""
from __future__ import annotations

import re
from urllib.parse import quote, urlsplit

import httpx

from src.enrichment.ats.base import (
    OfficialJobCandidate,
    company_slug_candidates,
    filter_and_rank_candidates,
    make_candidate,
    response_json,
    safe_get,
)

SOURCE = "manatal"
HOST = "www.careers-page.com"
DOMAIN = "careers-page.com"
MAX_SLUG_GUESSES = 2
# The list is newest first, 20 a page; a company with many openings needs a few pages.
MAX_PAGES = 3
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]*", re.I)
_RESERVED = frozenset({"www", "api", "app", "static", "help", "support", "blog"})


def company_slug(url) -> str | None:
    """The company's careers-page.com name in a link, for either address form."""
    parts = urlsplit(str(url or ""))
    host = (parts.hostname or "").casefold().rstrip(".")
    segments = [segment for segment in parts.path.split("/") if segment]
    if host == HOST and segments and segments[0] != "api" and _SLUG.fullmatch(segments[0]):
        return segments[0].casefold()
    label = host[: -len("." + DOMAIN)] if host.endswith("." + DOMAIN) else ""
    return label if _SLUG.fullmatch(label or "") and label not in _RESERVED else None


def posting_url(slug: str, code: str) -> str:
    return f"https://{HOST}/{slug}/job/{code}"


def list_url(slug: str, title: str, page: int = 1) -> str:
    search = f"&search={quote(title)}" if title else ""
    return (f"https://{HOST}/api/v1.0/c/{slug}/jobs/?page_size=50&page={page}{search}"
            "&ordering=-is_pinned_in_career_page,-last_published_at")


def parse_manatal_jobs(payload, slug: str) -> list[OfficialJobCandidate]:
    results = payload.get("results") if isinstance(payload, dict) else None
    candidates = []
    for item in results if isinstance(results, list) else ():
        if not isinstance(item, dict) or not re.fullmatch(r"[A-Z0-9]{6,12}", str(item.get("hash") or "")):
            continue
        location = (str(item.get("location_display") or "").strip()
                    or ", ".join(str(item[key]) for key in ("city", "state", "country") if item.get(key)) or None)
        candidate = make_candidate(url=posting_url(slug, item["hash"]), title=item.get("position_name"),
                                   company=None, location=location, source=SOURCE, job_id=item["hash"])
        if candidate:
            candidates.append(candidate)
    return candidates


def discover_tenant(job: dict, client: httpx.Client, slug: str) -> list[OfficialJobCandidate]:
    """The company's job list searched for this job's title, at most ``MAX_PAGES`` pages."""
    from src.enrichment.job_identity import same_title_main_words, title_without_extras
    title = title_without_extras(job.get("title"))
    candidates: list[OfficialJobCandidate] = []
    for page in range(1, MAX_PAGES + 1):
        response = safe_get(client, list_url(slug, title, page))
        payload = response_json(response) if response is not None else None
        if not isinstance(payload, dict):
            break
        candidates.extend(parse_manatal_jobs(payload, slug))
        # The search also returns related titles: read on until this job's own title appears.
        if not payload.get("next") or any(same_title_main_words(job.get("title"), candidate.title)
                                           for candidate in candidates):
            break
    return filter_and_rank_candidates(job=job, candidates=candidates)


def discover_candidates(job: dict, client: httpx.Client) -> list[OfficialJobCandidate]:
    for slug in company_slug_candidates(str(job.get("company_name") or ""))[:MAX_SLUG_GUESSES]:
        found = discover_tenant(job, client, slug)
        if found:
            return found
    return []
