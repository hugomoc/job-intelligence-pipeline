"""The web searches of the job board search: which ones are due, their dates, and Tavily then Serper.

A date is saved per site and role, and only after that search succeeded. A search that failed, was
skipped or found no credits keeps its old date, so the next run covers the gap.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
import math
import os

from src.ats_search import boards as sites
from src.ats_search.boards import Listing, Site
from src.ats_search.settings import normalized
from src.enrichment import search_credits
from src.enrichment.public_search import PublicSearchError, serper_request, tavily_answer

OVERLAP_DAYS = 1
TAVILY_RESULTS = 20
# The pages' own text comes with the results, at no extra credit.
PAGE_TEXT = {"include_raw_content": "markdown", "max_age_hours": 24}
PAGE_TEXT_OFF = ("Tavily reported more than 1 credit for a basic search, so page text was turned off for the rest of the run. "
                 "Job pages were opened instead.")
SERPER_MAX_PAGES = 50               # only a guard against a search that never ends
MAX_FAILURES = 3                    # in a row; then a provider is left alone for this run
KEYS = {"tavily": "TAVILY_API_KEY", "serper": "SERPER_API_KEY"}
NAMES = {"tavily": "Tavily", "serper": "Serper"}
NO_CREDITS = "quota_exhausted"


@dataclass(frozen=True)
class Search:
    site: Site
    roles: tuple[str, ...]
    start: date
    end: date


def due(roles, dates, today: date, first_days: int, *, again=False) -> list[Search]:
    """The searches to make today. ``again``: also those already made today (the button)."""
    searches = []
    for site in sites.SITES.values():
        for group in ([(role,) for role in roles] if site.one_search_per_role else [tuple(roles)]):
            starts = {role: _start(dates.get((site.key, normalized(role))), today, first_days) for role in group}
            if not again:
                starts = {role: start for role, start in starts.items()
                          if dates.get((site.key, normalized(role))) != today}
            if starts:
                searches.append(Search(site, tuple(starts), min(starts.values()), today))
    return searches


def _start(last: date | None, today: date, first_days: int) -> date:
    return today - timedelta(days=first_days) if last is None else min(last, today) - timedelta(days=OVERLAP_DAYS)


def query(search: Search, *, with_sites=False) -> str:
    quoted = ['"' + role.replace('"', "") + '"' for role in search.roles]
    text = quoted[0] if len(quoted) == 1 else f"({' OR '.join(quoted)})"
    if not with_sites:
        return f"{text} job"
    domains = [f"site:{domain}" for domain in search.site.domains]
    return f"{domains[0] if len(domains) == 1 else '(' + ' OR '.join(domains) + ')'} {text}"


class SearchFailed(Exception):
    """``found``: what earlier pages of the same search brought."""

    def __init__(self, found=(), no_credits=False):
        self.found, self.no_credits = list(found), no_credits
        super().__init__("no search credits left" if no_credits else "the search failed")


@dataclass
class Providers:
    """Tavily first, Serper as backup. A provider without key or credits is not asked again in this run."""
    client: object
    out: dict[str, str] = field(default_factory=dict)          # provider -> why it is not asked any more
    failures: dict[str, int] = field(default_factory=dict)
    texts: dict[str, tuple[str, str]] = field(default_factory=dict)    # posting -> (page title, markdown)
    page_text: bool = True

    def __post_init__(self):
        for provider, key in KEYS.items():
            if not os.environ.get(key, "").strip():
                self.out[provider] = "auth_configuration"

    @property
    def none_left(self) -> bool:
        return len(self.out) == len(KEYS)

    @property
    def credits_gone(self) -> bool:
        return self.none_left and NO_CREDITS in self.out.values()

    def run(self, search: Search) -> list[Listing]:
        found: dict[str, Listing] = {}
        for provider, ask in (("tavily", self._tavily), ("serper", self._serper)):
            if provider in self.out:
                continue
            try:
                ask(search, found)
                self.failures[provider] = 0
                return list(found.values())
            except PublicSearchError as error:
                self.failures[provider] = self.failures.get(provider, 0) + 1
                if error.stop_provider or self.failures[provider] >= MAX_FAILURES:
                    self.out[provider] = error.category
        raise SearchFailed(found.values(), self.credits_gone)

    def _tavily(self, search, found) -> None:
        answer = tavily_answer(self.client, {
            "query": query(search), "max_results": TAVILY_RESULTS, "include_domains": list(search.site.domains),
            "start_date": search.start.isoformat(), "end_date": search.end.isoformat(), "include_usage": True,
            **(PAGE_TEXT if self.page_text else {})}, search_credits.BOARDS)
        self._check_credits(answer.get("usage"))
        _collect(answer["results"], "url", search.site, found)
        for row in answer["results"]:
            text = row.get("raw_content") if isinstance(row, dict) else None
            if isinstance(text, str) and text.strip() and (listing := sites.named(row.get("url"))):
                self.texts.setdefault(listing.key, (str(row.get("title") or ""), text))

    def _check_credits(self, usage) -> None:
        credits = usage.get("credits") if isinstance(usage, dict) else None
        if isinstance(credits, (int, float)) and not isinstance(credits, bool) and 1 < credits < math.inf:
            search_credits.count("tavily", search_credits.BOARDS, math.ceil(credits) - 1)     # one was counted before
            self.page_text = False

    def _serper(self, search, found) -> None:
        dates = ",".join(("cdr:1", f"cd_min:{search.start:%m/%d/%Y}", f"cd_max:{search.end:%m/%d/%Y}"))
        for page in range(1, SERPER_MAX_PAGES + 1):
            rows = serper_request(self.client, {
                "q": query(search, with_sites=True), "num": 10, "page": page, "tbs": dates}, search_credits.BOARDS)
            if not _collect(rows, "link", search.site, found):
                return


def _collect(rows, field_name, site: Site, found) -> int:
    """How many new job links of this site the results bring. Only links are used, never the snippet."""
    before = len(found)
    for row in rows:
        listing = sites.named(row.get(field_name)) if isinstance(row, dict) else None
        if listing is not None and listing.site == site.key:
            found.setdefault(listing.key, listing)
    return len(found) - before
