"""Requests to the job board sites, with the run's existing pauses and protections.

HTTP 429 pauses a host (``host_pauses``), application forms and sign-in pages are never requested
(``retrieval_policy``), and a host that answers 401, 403 or a security check is not asked again in
this run. When ``REFUSALS_PER_SITE`` hosts of one site refuse, the whole site is left alone.
"""
from __future__ import annotations

from collections import defaultdict

import httpx

from src.enrichment.host_pauses import HostPausedSkip, RateLimitGuard, host_of
from src.enrichment.job_description import extract_job_description_from_html
from src.enrichment.retrieval_policy import RetrievalPolicySkip

REFUSALS_PER_SITE = 3
BLOCKED, PAUSED, MISSING, FAILED = "blocked", "paused", "missing", "failed"
WHY = {BLOCKED: "it refused our requests (HTTP 403 or a security check)",
       PAUSED: "it limited our requests (HTTP 429)",
       MISSING: "the page no longer exists", FAILED: "it did not answer correctly"}


class Unreadable(Exception):
    def __init__(self, kind: str):
        self.kind = kind
        super().__init__(WHY[kind])


class Reader:
    def __init__(self, client: httpx.Client, guard: RateLimitGuard):
        self.client, self.guard = client, guard
        self.refused: dict[str, set[str]] = defaultdict(set)     # site -> hosts
        self.lists: dict[tuple, tuple] = {}                      # boards read in this run
        self.unlisted: set[str] = set()                          # postings a feed holds but does not list

    def stopped(self, site: str) -> bool:
        return self.guard.stopped or len(self.refused[site]) >= REFUSALS_PER_SITE

    def send(self, site: str, method: str, url: str, **options) -> httpx.Response:
        host = host_of(url)
        if self.guard.stopped:
            raise Unreadable(PAUSED)
        if host in self.refused[site] or self.stopped(site):
            raise Unreadable(BLOCKED)
        try:
            response = self.client.request(method, url, **options)
        except HostPausedSkip:
            raise Unreadable(PAUSED) from None
        except RetrievalPolicySkip:
            raise Unreadable(BLOCKED) from None
        except (httpx.HTTPError, httpx.InvalidURL):
            raise Unreadable(FAILED) from None
        status = response.status_code
        if status in (401, 403):
            self.refused[site].add(host)
            raise Unreadable(BLOCKED)
        if status == 429:
            raise Unreadable(PAUSED)
        if status in (404, 410):
            raise Unreadable(MISSING)
        if status >= 400:
            raise Unreadable(FAILED)
        return response

    def json(self, site: str, url: str, *, body=None):
        options = {"headers": {"Accept": "application/json"}}
        response = (self.send(site, "GET", url, **options) if body is None
                    else self.send(site, "POST", url, json=body, **options))
        try:
            return response.json()
        except ValueError:
            raise Unreadable(FAILED) from None

    def text(self, site: str, url: str) -> str:
        return self.send(site, "GET", url).text

    def page(self, site: str, url: str):
        """(what the posting's own page says, its HTML)."""
        response = self.send(site, "GET", url)
        result = extract_job_description_from_html(url, str(response.url), response.status_code, response.text)
        if result.status == "blocked":
            self.refused[site].add(host_of(url))
            raise Unreadable(BLOCKED)
        return result, response.text
