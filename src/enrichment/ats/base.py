"""Shared types and helpers for thin ATS candidate discovery adapters."""

from __future__ import annotations

import json
import re
import time
import zlib
from dataclasses import dataclass
from typing import Any, Iterable, Protocol
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from src.enrichment.guessed_boards import guessed_boards_of
from src.enrichment.host_pauses import guard_of
from src.resolvers.job_matching import (
    normalize_text,
    score_candidate,
)


MAX_ATS_RESULTS = 20
MAX_ATS_PAGES = 2
ATS_REQUEST_TIMEOUT = 20


@dataclass(frozen=True)
class OfficialJobCandidate:
    """Discovery/ranking hints only; fields are not fetched identity evidence."""

    url: str
    label: str
    source: str
    title: str | None = None
    company: str | None = None
    location: str | None = None
    job_id: str | None = None
    employer_provenance: dict | None = None
    # The board address was guessed from the company name, not published or known.
    guessed_board: bool = False
    # J-29: this board is linked from the company's named website (short_company_names.LinkedBoard).
    linked_board: Any = None


class ATSAdapter(Protocol):
    source: str

    def discover_candidates(
        self,
        job: dict,
        client: httpx.Client,
    ) -> list[OfficialJobCandidate]:
        ...


def clean_text(value: object) -> str:
    return " ".join(str(value or "").split()).strip()


def company_slug_candidates(company_name: str | None) -> list[str]:
    normalized = normalize_text(company_name)

    if not normalized:
        return []

    stop_words = {
        "and",
        "co",
        "company",
        "corp",
        "corporation",
        "group",
        "holdings",
        "inc",
        "incorporated",
        "llc",
        "ltd",
        "solutions",
        "technologies",
        "technology",
        "the",
    }
    tokens = [
        token
        for token in normalized.split()
        if token not in stop_words
    ]

    compact = "".join(tokens)
    hyphenated = "-".join(tokens)
    underscored = "_".join(tokens)

    candidates = [
        value
        for value in (
            compact,
            hyphenated,
            underscored,
            normalized.replace(" ", ""),
            normalized.replace(" ", "-"),
        )
        if value
    ]

    return list(dict.fromkeys(candidates))


def response_json(response: httpx.Response) -> Any | None:
    try:
        return response.json()
    except Exception:
        try:
            return json.loads(response.text)
        except Exception:
            return None


class BoardAnswers:
    """What each job board answered in this run, so one board is read once for all its jobs.

    Only a page (200) or a 404 is kept. Bodies are compressed: a run can read hundreds of boards.
    """

    def __init__(self):
        self.pages: dict[str, tuple] = {}
        self.missing: set[tuple[str, bool]] = set()     # (address, asked as a guess)

    def keep(self, url: str, response: httpx.Response) -> None:
        self.pages[url] = (response.request, response.headers.get("content-type", ""),
                           zlib.compress(response.content, 1))

    def page(self, url: str, *, direct: bool = False) -> httpx.Response | None:
        if url not in self.pages:
            return None
        request, content_type, body = self.pages[url]
        if direct and str(request.url) != url:
            return None                                 # it was reached through a redirect
        return httpx.Response(200, headers={"content-type": content_type}, content=zlib.decompress(body),
                              request=request)


def board_answers(client) -> BoardAnswers | None:
    """The answers of the run that owns this client; None outside a run."""
    if guard_of(client) is None:
        return None
    answers = getattr(client, "_board_answers", None)
    if not isinstance(answers, BoardAnswers):
        answers = client._board_answers = BoardAnswers()
    return answers


def safe_get(
    client: httpx.Client,
    url: str,
) -> httpx.Response | None:
    # A failed endpoint probe is not a failed job. Cache only this exact GET, for
    # the run (or briefly outside one); never retain quota/auth/rate-limit responses.
    host = urlsplit(url).hostname or ''
    if any(not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?', label)
           for label in host.split('.')):
        return None
    memory = guessed_boards_of(client)
    platform = memory.platform if memory is not None else None
    answers = board_answers(client)
    if answers is not None:
        if (page := answers.page(url)) is not None:
            return page
        if (url, platform is not None) in answers.missing:
            return None
    if platform is not None and memory.not_found(platform, url):
        return None
    cache = getattr(client, '_ats_probe_cache', None)
    if cache is None:
        cache = client._ats_probe_cache = {}
    now = time.monotonic()
    for key in list(cache):
        if cache[key][0] <= now:
            del cache[key]
    if url in cache:
        return cache[url][1]
    try:
        response = client.get(url)
    except httpx.RequestError as error:
        if isinstance(error, httpx.ConnectError):
            if len(cache) >= 128:
                cache.pop(next(iter(cache)))
            cache[url] = (now + 15, None)
        return None

    if platform is not None and response.status_code == 404 and not response.history:
        memory.remember(platform, url)
    if answers is not None:
        if response.status_code == 200:
            answers.keep(url, response)
        elif response.status_code == 404:
            answers.missing.add((url, platform is not None))
    elif response.status_code in (200, 404):
        if len(cache) >= 128:
            cache.pop(next(iter(cache)))
        cache[url] = (now + (30 if response.status_code == 404 else 60),
                      response if response.status_code == 200 else None)
    if response.status_code >= 400:
        return None

    return response


def walk_json(value: Any):
    if isinstance(value, dict):
        yield value

        for child in value.values():
            yield from walk_json(child)

    elif isinstance(value, list):
        for child in value:
            yield from walk_json(child)


def string_from_path(
    value: dict[str, Any],
    *path: str,
) -> str | None:
    current: Any = value

    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)

    cleaned = clean_text(current)
    return cleaned or None


def location_from_value(value: Any) -> str | None:
    if isinstance(value, str):
        return clean_text(value) or None

    if isinstance(value, dict):
        pieces = [
            value.get("name"),
            value.get("locationName"),
            value.get("city"),
            value.get("region"),
            value.get("state"),
            value.get("country"),
        ]

        cleaned = [
            clean_text(piece)
            for piece in pieces
            if clean_text(piece)
        ]

        return ", ".join(dict.fromkeys(cleaned)) or None

    return None


def make_candidate(
    url: str | None,
    title: str | None,
    company: str | None,
    location: str | None,
    source: str,
    base_url: str | None = None,
    job_id: str | None = None,
) -> OfficialJobCandidate | None:
    if not url:
        return None

    full_url = urljoin(base_url, url) if base_url else url
    title_text = clean_text(title)

    if not title_text:
        return None

    company_text = clean_text(company) or company
    location_text = clean_text(location) or None
    label_parts = [
        title_text,
        company_text,
        location_text,
    ]
    label = " | ".join(
        str(part)
        for part in label_parts
        if part
    )

    return OfficialJobCandidate(
        url=full_url,
        label=label,
        source=source,
        title=title_text,
        company=company_text,
        location=location_text,
        job_id=clean_text(job_id) or None,
    )


def unique_candidates(
    candidates: Iterable[OfficialJobCandidate | None],
) -> list[OfficialJobCandidate]:
    unique: list[OfficialJobCandidate] = []
    seen: set[str] = set()

    for candidate in candidates:
        if candidate is None or candidate.url in seen:
            continue

        seen.add(candidate.url)
        unique.append(candidate)

    return unique


def filter_and_rank_candidates(
    job: dict,
    candidates: Iterable[OfficialJobCandidate | None],
    max_results: int = MAX_ATS_RESULTS,
) -> list[OfficialJobCandidate]:
    from src.enrichment.job_identity import title_without_extras
    # Work-mode prefixes and pay are not part of a job's name (user decision, December 24, 2026).
    expected_title = title_without_extras(job.get("title"))
    expected_company = str(job.get("company_name") or "")
    scored: list[tuple[int, int, OfficialJobCandidate]] = []

    for candidate in unique_candidates(candidates):
        match = score_candidate(
            expected_title=expected_title,
            expected_company=expected_company,
            candidate_title=title_without_extras(candidate.title or candidate.label),
            candidate_company=candidate.company or expected_company,
        )

        if match.score < 70 or match.title_score < 75:
            continue

        metadata_bonus = sum(
            1
            for value in (
                candidate.title,
                candidate.company,
                candidate.location,
                candidate.job_id,
            )
            if value
        )

        scored.append(
            (
                match.score,
                metadata_bonus,
                candidate,
            )
        )

    scored.sort(
        key=lambda item: (
            item[0],
            item[1],
        ),
        reverse=True,
    )

    return [
        candidate
        for _, _, candidate in scored[:max_results]
    ]


def anchors_from_html(
    html_text: str,
    base_url: str,
    source: str,
    expected_company: str | None,
) -> list[OfficialJobCandidate]:
    soup = BeautifulSoup(
        html_text,
        "html.parser",
    )
    candidates: list[OfficialJobCandidate] = []

    for anchor in soup.find_all("a", href=True):
        href = anchor.get("href")
        text = clean_text(anchor.get_text(" ", strip=True))

        if not text or not href:
            continue

        from src.verified_posting_identity import breezy_posting_scope
        if (not re.search(r"/job|jobs|posting|requisition", href, re.I)
                and not breezy_posting_scope(urljoin(base_url, href))):
            continue

        parent_text = clean_text(
            anchor.parent.get_text(" ", strip=True)
            if anchor.parent
            else ""
        )
        location = None

        if parent_text and parent_text != text:
            location = parent_text.replace(text, " ").strip()

        candidate = make_candidate(
            url=href,
            title=text,
            company=expected_company,
            location=location,
            source=source,
            base_url=base_url,
        )

        if candidate:
            candidates.append(candidate)

    return unique_candidates(candidates)
