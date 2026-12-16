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


# Application forms and sign-in pages are for a person, never for automated
# retrieval (checked on every redirect hop by the request hook). Narrow on
# purpose: a bare "apply" or "application" segment followed by more path is a
# public job page on some ATSs (JazzHR /apply/<id>/<title>, its /apply
# listing), so only explicit form routes are matched. The application-form
# rule is the one reviewed after the CareerPlug /jobs/<id>/apps/new redirect.
_APPLICATION_FORM_PATH = re.compile(
    r"(?:^|/)(?:apps?|applications?|applicants?|candidates?|job[-_]?applications?)/(?:new|create|start|form)(?:/|$)"
    r"|(?:^|/)(?:easy-?apply|quick-?apply|apply[-_]?now|applynow|job[-_]?apply|jobapply|"
    r"application[-_]?form|applicationform|apply[-_]?manually|applymanually|autofill-?with-?resume|"
    r"autofillwithresume|use-?my-?last-?application|usemylastapplication)(?:/|$)")
# Supported ATSs whose application form is a fixed route under the posting
# (host-scoped: a trailing "apply" elsewhere is not assumed to be a form).
_ATS_FORM_ROUTES = (
    ("lever.co", re.compile(r"^/[^/]+/[0-9a-f-]{36}/apply$")),
    ("ashbyhq.com", re.compile(r"^/[^/]+/[0-9a-f-]{36}/application$")),
)
_AUTHENTICATION_PATH = re.compile(
    r"(?:^|/)(?:login|log-in|logon|signin|sign-in|sign_in|signon|sign-on|authenticate|authorize|"
    r"oauth2?|sso|saml)(?:/|$)")
_AUTHENTICATION_HOST_LABELS = frozenset({"login", "auth", "sso", "signin", "idp"})
_APPLICATION_QUERY_KEYS = frozenset({"mode", "step"})
APPLICATION_FORM = "application_form"
AUTHENTICATION = "authentication"


def protected_application_destination(value):
    """(kind, destination) for an application form or sign-in page, else None.

    The destination is host and normalized path only (no query or tokens).
    A user may still open such a link manually; only automated retrieval is
    refused. Percent-encoding is decoded before matching.
    """
    host, path, query = _url_parts(value)
    if not host:
        return None
    path = posixpath.normpath("/" + unquote(path).lstrip("/")).casefold()
    destination = f"https://{host}{path}"
    if host.split(".")[0] in _AUTHENTICATION_HOST_LABELS or _AUTHENTICATION_PATH.search(path):
        return AUTHENTICATION, destination
    ats_form = any((host == domain or host.endswith("." + domain)) and route.match(path)
                   for domain, route in _ATS_FORM_ROUTES)
    if ats_form or _APPLICATION_FORM_PATH.search(path) or any(
            key.casefold() in _APPLICATION_QUERY_KEYS and "apply" in item.casefold() for key, item in query):
        return APPLICATION_FORM, destination
    return None


def classify_blocked_destination(value):
    """(redacted destination, protection kind) for a URL that automated
    retrieval must not request, else None.

    The kind is decided from the ORIGINAL URL, including query evidence such
    as ``mode=apply``, and travels separately: the redacted destination
    deliberately drops the query, so it must never be re-classified.
    ``kind`` is APPLICATION_FORM, AUTHENTICATION or None (other policy skips).
    """
    protected = protected_alert_url(value)
    if protected:
        return protected, None
    application = protected_application_destination(value)
    if application:
        return application[1], application[0]
    if os.getenv("ENRICHMENT_SKIP_LEVELS_DIRECT", "1").strip().casefold() in {"0", "false", "no", "off"}:
        return None
    host, path, query = _url_parts(value)
    if (host in {"levels.fyi", "www.levels.fyi"} and path == "/jobs"
            and any(k.casefold() == "jobid" and v for k, v in query)):
        return f"https://{host}/jobs", None
    return None


def blocked_destination(value):
    found = classify_blocked_destination(value)
    return found[0] if found else None


class RetrievalPolicySkip(httpx.RequestError):
    def __init__(self, destination, kind=None):
        self.destination = destination
        self.kind = kind   # APPLICATION_FORM / AUTHENTICATION / None, from the original URL
        super().__init__(f"Retrieval skipped by policy: {destination}")


def check_retrieval_url(url):
    if found := classify_blocked_destination(url):
        raise RetrievalPolicySkip(*found)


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
