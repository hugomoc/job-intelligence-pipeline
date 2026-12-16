"""URL rules for enrichment retrieval, independent of an alert's source label."""

import os
import posixpath
import re
from urllib.parse import parse_qsl, unquote, urlsplit

import httpx


POLICY_SKIPPED = "policy_skipped"
_LENSA_PATHS = (
    "/ls/click", "/cgw", "/tp-jobstop", "/ls/unsubscribe", "/unsubscribe", "/profile-settings",
    "/job-preferences", "/talent/job-opportunities", "/login", "/sign-in",
    "/signin", "/log-in", "/account-settings", "/account", "/profile",
)
_URL_IN_TEXT = re.compile(r"""https?(?::|\[:\])//[^\s<>"']+""", re.IGNORECASE)


def _url_parts(value):
    try:
        parts = urlsplit(str(value or ""))
    except ValueError:
        return "", "", ()
    path = posixpath.normpath("/" + unquote(parts.path).lstrip("/")).casefold()
    host = (parts.hostname or "").rstrip(".").casefold()
    return host, path, parse_qsl(parts.query, keep_blank_values=True)


# Lensa email click hosts: every path on them is an opaque tracker.
_LENSA_EMAIL_TRACKER_HOSTS = {
    "email.lensa.com": "/f/a", "email.mg2.lensa.com": "/c", "email.mg3.lensa.com": "/c",
}


def protected_lensa_url(value):
    """Return only the normalized host and fixed path category, never a token."""
    host, path, _ = _url_parts(value)
    if host != "lensa.com" and not host.endswith(".lensa.com"):
        return None
    if host in _LENSA_EMAIL_TRACKER_HOSTS:
        return f"https://{host}{_LENSA_EMAIL_TRACKER_HOSTS[host]}"
    for category in _LENSA_PATHS:
        if path == category or path.startswith(category + "/"):
            return f"https://{host}{category}"
    # Campaign landing URLs carry the site slug before this path segment.
    if "tp-jobstop" in path.split("/"):
        return f"https://{host}/tp-jobstop"
    return None


def protected_ziprecruiter_url(value):
    """Alert trackers and unverified v2 paths may perform application actions."""
    host, path, _ = _url_parts(value)
    if host != "ziprecruiter.com" and not host.endswith(".ziprecruiter.com"):
        return None
    for _ in range(2):
        path = posixpath.normpath("/" + unquote(path).replace("\\", "/").lstrip("/")).casefold()
    for category in ("/km", "/ekm", "/jobs/v2"):
        if path == category or path.startswith(category + "/"):
            return f"https://{host}{category}"
    return None


def protected_indeed_url(value):
    """Indeed email click trackers hide their destination ("View job" and "Apply now")."""
    host, _, _ = _url_parts(value)
    return "https://cts.indeed.com" if host == "cts.indeed.com" else None


def protected_alert_url(value):
    return protected_lensa_url(value) or protected_ziprecruiter_url(value) or protected_indeed_url(value)


# Account, settings, sign-in, unsubscribe, talent-portal and campaign pages are
# terminal Lensa pages, not postings. A tracker hides its destination.
_NON_POSTING_LENSA_PATHS = frozenset(_LENSA_PATHS) - {"/ls/click"}


def skipped_destination_may_be_posting(destination):
    """Whether an unretrieved destination could still be a competing posting.

    Lensa trackers, direct Levels job pages and anything unrecognized count as
    possible postings; only known non-posting Lensa pages do not.
    """
    protected = protected_lensa_url(destination)
    return not protected or urlsplit(protected).path not in _NON_POSTING_LENSA_PATHS


def redact_protected_url(value):
    return protected_alert_url(value) or value


def redact_protected_urls_in_text(text):
    if not text:
        return text
    return _URL_IN_TEXT.sub(
        lambda match: protected_alert_url(match[0].replace("[:]//", "://")) or match[0], text,
    )


def blocked_destination(value):
    protected = protected_alert_url(value)
    if protected:
        return protected
    if os.getenv("ENRICHMENT_SKIP_LEVELS_DIRECT", "1").strip().casefold() in {"0", "false", "no", "off"}:
        return None
    host, path, query = _url_parts(value)
    if (host in {"levels.fyi", "www.levels.fyi"} and path == "/jobs"
            and any(k.casefold() == "jobid" and v for k, v in query)):
        return f"https://{host}/jobs"
    return None


class RetrievalPolicySkip(httpx.RequestError):
    def __init__(self, destination):
        self.destination = destination
        super().__init__(f"Retrieval skipped by policy: {destination}")


def check_retrieval_url(url):
    if destination := blocked_destination(url):
        raise RetrievalPolicySkip(destination)


def _check_request(request):
    check_retrieval_url(request.url)


def protect_http_client(client):
    """HTTPX invokes this request hook before every hop, including redirects.

    The same client also carries the run's LinkedIn rate-limit cooldown
    (``rate_limit_cooldown``): its request hook refuses LinkedIn hops while a
    cooldown set by an actual HTTP 429 is active.
    """
    hooks = getattr(client, "event_hooks", None)
    if isinstance(hooks, dict) and _check_request not in hooks.setdefault("request", []):
        hooks["request"].insert(0, _check_request)
    from src.enrichment import rate_limit_cooldown
    rate_limit_cooldown.install(client)
    return client
