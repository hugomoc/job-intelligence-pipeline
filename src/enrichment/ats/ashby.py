"""Thin Ashby job-board candidate discovery."""

from __future__ import annotations

import json
import re
from urllib.parse import urlparse

import httpx

from src.enrichment.ats.base import (
    OfficialJobCandidate,
    company_slug_candidates,
    filter_and_rank_candidates,
    location_from_value,
    make_candidate,
    response_json,
    safe_get,
    walk_json,
)


SOURCE = "ashby"

_POSTING_PATH = re.compile(r"/[^/]+/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?:/application)?/?", re.I)
_PAGE_DATA = re.compile(r"\bwindow\.__appData\s*=\s*(?={)")
_NAMED_TYPE = re.compile(r"\b(?:remote|hybrid|on[- ]?site)\b", re.I)
_OFFICE_LABELS = {"hybrid": "Hybrid", "onsite": "On-site"}


def _page_posting(soup, url: str) -> dict:
    """The page's own data for the posting its address names, or {}. Never another job's."""
    parsed = urlparse(url)
    address = _POSTING_PATH.fullmatch(parsed.path)
    if (parsed.hostname or "").casefold() != "jobs.ashbyhq.com" or not address:
        return {}
    for script in soup.find_all("script"):
        text = script.get_text()
        if not (found := _PAGE_DATA.search(text)):
            continue
        try:
            data = json.JSONDecoder().raw_decode(text, found.end())[0]
        except ValueError:
            continue
        posting = data.get("posting")
        if isinstance(posting, dict) and str(posting.get("id") or "").casefold() == address[1].casefold():
            return posting
    return {}


def stated_location(soup, url: str, place: str | None, countries: list[str], job_id: str | None) -> str | None:
    """The posting's places with the work type Ashby states (J-21), or None when it states none.

    Ashby marks a hybrid job as TELECOMMUTE in its JobPosting data, so that data alone reads as
    remote. ``place``, ``countries`` and ``job_id`` come from that data: the address, the countries it
    hires in and the posting it describes. The countries stay as a last alternative of their own: the
    saved location is compared again with every other alert for the posting, and an alert for another
    city must agree with it as it did with "Remote - United States".
    """
    posting = _page_posting(soup, url)
    kind = re.sub(r"[^a-z]", "", str(posting.get("workplaceType") or "").casefold())
    if kind != "remote" and kind not in _OFFICE_LABELS or job_id and job_id.casefold() != posting["id"].casefold():
        return None
    first = place or location_from_value(posting.get("locationName"))
    others = posting.get("secondaryLocationNames")
    others = [" ".join(name.split()) for name in others if isinstance(name, str)] if isinstance(others, list) else []
    city = (first or "").split(",")[0].casefold()
    others = [name for name in dict.fromkeys(others) if name and name.casefold() != city]
    if kind == "remote":
        return "; ".join(filter(None, [first, *others, " - ".join(filter(None, ["Remote", ", ".join(countries)]))]))
    label = _OFFICE_LABELS[kind]
    # A further location with a type of its own ("Remote (US)") keeps it.
    others = [name if _NAMED_TYPE.search(name) else f"{name} ({label})" for name in others]
    return "; ".join(filter(None, [f"{first} ({label})" if first else label, *others, ", ".join(countries)]))


def ashby_job_url(
    item: dict,
    board_slug: str,
) -> str | None:
    return (
        item.get("jobUrl")
        or item.get("url")
        or item.get("externalLink")
        or (
            f"https://jobs.ashbyhq.com/{board_slug}/{item.get('id')}"
            if item.get("id")
            else None
        )
    )


def ashby_location(item: dict) -> str | None:
    return (
        location_from_value(item.get("locationName"))
        or location_from_value(item.get("location"))
        or location_from_value(item.get("primaryLocation"))
    )


def parse_ashby_jobs(
    payload: object,
    board_slug: str,
    company_name: str | None,
) -> list[OfficialJobCandidate]:
    candidates: list[OfficialJobCandidate] = []

    for node in walk_json(payload):
        title = node.get("title")

        if not title:
            continue

        url = ashby_job_url(
            item=node,
            board_slug=board_slug,
        )

        candidate = make_candidate(
            url=url,
            title=title,
            company=company_name,
            location=ashby_location(node),
            source=SOURCE,
            job_id=node.get("id") or node.get("jobId"),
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

    for slug in company_slug_candidates(company_name):
        api_url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
        response = safe_get(client, api_url)

        if response is None:
            continue

        candidates.extend(
            parse_ashby_jobs(
                payload=response_json(response),
                board_slug=slug,
                company_name=company_name,
            )
        )

        if candidates:
            break

    return filter_and_rank_candidates(
        job=job,
        candidates=candidates,
    )
