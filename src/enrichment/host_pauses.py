"""Pause a host that answers HTTP 429; the run continues with every other host.

One ``RateLimitGuard`` belongs to one run and sits on its HTTP client, so page fetches,
ATS board lookups and redirect hops are all covered. A paused host is not contacted before
its Retry-After has passed; without a usable Retry-After it stays paused for the rest of
the run. A job that needed a paused host and could not be completed without it is deferred:
no failed attempt is counted and it stays eligible.

The whole run stops only when ``STOP_HOSTS`` different hosts answer 429 within
``STOP_WINDOW_SECONDS``: then the limit is probably on this computer, not on one site.

LinkedIn keeps its own cooldown (``rate_limit_cooldown``) and public search its own
circuit: neither is paused here.
"""
from __future__ import annotations

import math
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from src.enrichment.rate_limit_cooldown import RATE_LIMIT_DEFERRED, is_linkedin_url, retry_after_seconds

STOP_HOSTS = 5
STOP_WINDOW_SECONDS = 60
SEARCH_HOSTS = {"google.serper.dev", "api.tavily.com"}


def host_of(url) -> str:
    try:
        return (urlsplit(str(url)).hostname or "").rstrip(".").casefold()
    except ValueError:
        return ""


def _is_search_provider(host: str) -> bool:
    return host in SEARCH_HOSTS or host == "duckduckgo.com" or host.endswith(".duckduckgo.com")


class HostPausedSkip(httpx.RequestError):
    """Raised by the request hook: the request was not sent."""

    def __init__(self, host: str, until: float):
        self.host, self.until = host, until
        super().__init__(f"Request not sent: {host} is rate-limited and paused {until_text(until)}")


def until_text(until: float) -> str:
    if math.isinf(until):
        return "for the rest of the run (no usable Retry-After)"
    return "until " + datetime.fromtimestamp(until, tz=timezone.utc).isoformat(timespec="seconds") + " (Retry-After)"


class RateLimitGuard:
    """``clock`` returns POSIX seconds (injectable for tests)."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.total = 0                                  # HTTP 429 responses, search providers excluded
        self.stopped = False
        self.responses: dict[str, int] = {}             # per host
        self.not_sent: dict[str, int] = {}
        self.deferred: dict[str, set[str]] = {}         # host -> records deferred because of it
        self._until: dict[str, float] = {}
        self._latest: dict[str, float] = {}
        self._needed: set[str] = set()
        self._optional: set[str] = set()

    # HTTPX event hooks.
    def install(self, client):
        """Attach this guard to ``client`` once. It must precede hooks that count sent requests."""
        hooks = getattr(client, "event_hooks", None)
        if not isinstance(hooks, dict):
            return self
        client.rate_limit_guard = self
        for kind, hook in (("request", self.check), ("response", self.observe)):
            registered = list(hooks.get(kind, ()))
            if hook not in registered:
                registered.append(hook)
            hooks[kind] = registered
        return self

    def check(self, request) -> None:
        host = host_of(request.url)
        until = self._until.get(host)
        if until is None or self.clock() >= until:
            return
        self.not_sent[host] = self.not_sent.get(host, 0) + 1
        self._needed.add(host)
        raise HostPausedSkip(host, until)

    def observe(self, response) -> None:
        request = getattr(response, "request", None)
        host = host_of(request.url) if request is not None else ""
        if response.status_code != 429 or _is_search_provider(host):
            return
        self.total += 1
        if not host:
            return
        now = self.clock()
        self.responses[host] = self.responses.get(host, 0) + 1
        self._latest[host] = now
        if not is_linkedin_url(request.url):
            seconds = retry_after_seconds(response.headers.get("retry-after"), now)
            self._until[host] = max(self._until.get(host, 0), now + seconds if seconds else math.inf)
            self._needed.add(host)
        if sum(now - seen <= STOP_WINDOW_SECONDS for seen in self._latest.values()) >= STOP_HOSTS:
            self.stopped = True

    # One job at a time.
    def begin_job(self) -> None:
        self._needed, self._optional = set(), set()

    def optional(self, hosts) -> None:
        """Hosts this job can do without: a pause there does not leave its search unfinished."""
        self._optional |= set(hosts)

    def needed(self) -> tuple[str, ...]:
        """Paused hosts the current job asked for, the one that just answered 429 included."""
        return tuple(sorted(self._needed - self._optional))

    def defer(self, record_key, hosts) -> None:
        for host in hosts:
            self.deferred.setdefault(host, set()).add(str(record_key))

    # Reporting.
    def report(self) -> list[dict]:
        from src.enrichment.official_job_resolver import ats_type_for_url
        rows = []
        for host in sorted(self.responses):
            platform = ats_type_for_url(f"https://{host}/")
            pause = ("LinkedIn cooldown" if is_linkedin_url(f"https://{host}/") else
                     "paused " + until_text(self._until[host]))
            rows.append(dict(host=host, platform=platform or "website", responses=self.responses[host],
                             requests_not_sent=self.not_sent.get(host, 0),
                             jobs_deferred=len(self.deferred.get(host, ())), pause=pause))
        return rows

    def lines(self) -> list[str]:
        """One line per paused host. LinkedIn's cooldown writes its own line."""
        return [f"Rate-limited host {row['host']}"
                + (f" ({row['platform']} job board)" if row["platform"] != "website" else "")
                + f": HTTP 429 responses: {row['responses']}; requests not sent while paused: {row['requests_not_sent']}; "
                f"jobs deferred: {row['jobs_deferred']}; {row['pause']}"
                for row in self.report() if row["pause"] != "LinkedIn cooldown"]


def guard_of(client) -> RateLimitGuard | None:
    guard = getattr(client, "rate_limit_guard", None)
    return guard if isinstance(guard, RateLimitGuard) else None


def paused_result(url, skip: HostPausedSkip):
    from src.enrichment.job_description import JobDescriptionResult
    return JobDescriptionResult(
        requested_url=url, final_url=None, status=RATE_LIMIT_DEFERRED, http_status=None,
        extraction_method=None, description="", word_count=0, error_message=str(skip),
        access_signal="paused:" + skip.host,
        retry_after=None if math.isinf(skip.until) else
        datetime.fromtimestamp(skip.until, tz=timezone.utc).isoformat(timespec="seconds"))
