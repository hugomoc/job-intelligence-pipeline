"""Run-scoped LinkedIn rate-limit cooldown for enrichment retrieval.

After LinkedIn answers HTTP 429, further LinkedIn requests on the same HTTP
client (one enrichment run) are refused before they are sent, whatever the
posting ID, until the cooldown ends. Only an actual 429 sets the cooldown; a
skipped request never extends it. Nothing sleeps: the run continues with its
other work (employer, ATS and unrelated sources are unaffected).

Cooldown length: a valid Retry-After (delta-seconds or HTTP-date in the
future), otherwise the conservative fallback ``DEFAULT_FALLBACK_SECONDS``
(override: ``ENRICHMENT_LINKEDIN_COOLDOWN_SECONDS``). Zero, negative, past or
malformed Retry-After values use the fallback, because a 429 was received.
"""
from __future__ import annotations

import math
import os
import re
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

import httpx

RATE_LIMIT_DEFERRED = "rate_limit_deferred"
COOLDOWN_SIGNAL = "cooldown:linkedin"
DEFAULT_FALLBACK_SECONDS = 30 * 60
FALLBACK_ENVIRONMENT = "ENRICHMENT_LINKEDIN_COOLDOWN_SECONDS"


def fallback_seconds() -> float:
    raw = os.getenv(FALLBACK_ENVIRONMENT, "").strip()
    try:
        value = float(raw) if raw else DEFAULT_FALLBACK_SECONDS
    except ValueError:
        return DEFAULT_FALLBACK_SECONDS
    return value if math.isfinite(value) and value > 0 else DEFAULT_FALLBACK_SECONDS


def is_linkedin_url(url) -> bool:
    try:
        host = (urlsplit(str(url)).hostname or "").rstrip(".").casefold()
    except ValueError:
        return False
    return host == "linkedin.com" or host.endswith(".linkedin.com")


def retry_after_seconds(value, now: float) -> float | None:
    """Positive seconds from a Retry-After value; None when missing or unusable."""
    text = str(value or "").strip()
    if not text:
        return None
    if re.fullmatch(r"\d+", text):
        seconds = int(text)
        return float(seconds) if seconds > 0 else None
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    seconds = when.timestamp() - now
    return seconds if seconds > 0 else None


class LinkedInCooldownSkip(httpx.RequestError):
    """Raised by the request hook: the LinkedIn request was not sent."""

    def __init__(self, url, until: float):
        self.url = str(url)
        self.until = until
        super().__init__("LinkedIn request not sent: rate-limit cooldown active")


class LinkedInCooldown:
    """``clock`` returns POSIX seconds (injectable for tests)."""

    def __init__(self, clock=time.time, fallback: float | None = None):
        self.clock = clock
        self.fallback = fallback
        self.until: float | None = None
        self.basis: str | None = None      # "retry_after" or "fallback"
        self.rate_limited = 0              # actual HTTP 429 responses from LinkedIn
        self.skipped = 0                   # LinkedIn requests not sent during cooldown

    def active(self) -> bool:
        return self.until is not None and self.clock() < self.until

    def until_iso(self) -> str | None:
        if self.until is None:
            return None
        return datetime.fromtimestamp(self.until, tz=timezone.utc).isoformat(timespec="seconds")

    def check(self, url) -> None:
        if is_linkedin_url(url) and self.active():
            self.skipped += 1
            raise LinkedInCooldownSkip(url, self.until)

    def observe(self, response) -> None:
        request = getattr(response, "request", None)
        if response.status_code != 429 or request is None or not is_linkedin_url(request.url):
            return
        now = self.clock()
        self.rate_limited += 1
        seconds = retry_after_seconds(response.headers.get("retry-after"), now)
        self.basis = "retry_after" if seconds else "fallback"
        until = now + (seconds or self.fallback or fallback_seconds())
        self.until = until if self.until is None or self.until < now else max(self.until, until)

    # HTTPX event hooks (installed once per client by protect_http_client).
    def request_hook(self, request) -> None:
        self.check(request.url)

    def response_hook(self, response) -> None:
        self.observe(response)

    def summary(self) -> str:
        return (f"LinkedIn rate-limit cooldown: {self.rate_limited} HTTP 429 response(s); "
                f"{self.skipped} LinkedIn request(s) not sent during cooldown"
                + (f"; cooldown basis {self.basis}, until {self.until_iso()}" if self.until else ""))


def install(client):
    """Attach one cooldown to ``client`` (reusing an existing one) and its hooks."""
    hooks = getattr(client, "event_hooks", None)
    if not isinstance(hooks, dict):
        return None
    cooldown = getattr(client, "linkedin_cooldown", None)
    if not isinstance(cooldown, LinkedInCooldown):
        cooldown = LinkedInCooldown()
        try:
            client.linkedin_cooldown = cooldown
        except AttributeError:
            return None
    requests, responses = hooks.setdefault("request", []), hooks.setdefault("response", [])
    if cooldown.request_hook not in requests:
        requests.append(cooldown.request_hook)
    if cooldown.response_hook not in responses:
        responses.append(cooldown.response_hook)
    return cooldown


def deferred_result(url, skip: LinkedInCooldownSkip):
    from src.enrichment.job_description import JobDescriptionResult
    until = datetime.fromtimestamp(skip.until, tz=timezone.utc).isoformat(timespec="seconds")
    return JobDescriptionResult(
        requested_url=url, final_url=None, status=RATE_LIMIT_DEFERRED, http_status=None,
        extraction_method=None, description="", word_count=0,
        # No status code in the text: callers that scan errors for rate-limit
        # codes must not count an unsent request as a rate-limit response.
        error_message=f"LinkedIn rate-limit cooldown active until {until}; request not sent.",
        access_signal=COOLDOWN_SIGNAL, retry_after=until,
    )
