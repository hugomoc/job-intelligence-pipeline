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

# R-01: membership, subscription, registration and paywall pages of ANY alert
# source, recognized by the shape of the URL, never by the provider's name.
# Explicit gate routes match anywhere in the path; ordinary words match only as
# the last segment, because "/membership/jobs/123" is a posting. Known ATS hosts
# are exempt: there such a word is an employer's tenant ("jobs.lever.co/upgrade").
# "/join" is not listed: employers use it for their own careers page.
MEMBERSHIP = "membership"
_MEMBERSHIP_GATE_PATH = re.compile(
    r"(?:^|/)(?:upgrade-?(?:membership|account|plan|subscription)|(?:membership|subscription|account|plan)s?-?upgrade|"
    r"become-?a?-?(?:member|subscriber)|(?:membership|subscription|login|registration)-?required|"
    r"(?:membership|subscription)s?/upgrade|premium-?membership|paywall)(?:/|$)")
_MEMBERSHIP_LAST_SEGMENT = frozenset({
    "upgrade", "membership", "memberships", "subscribe", "subscription", "subscriptions", "pricing",
    "checkout", "register", "registration", "signup", "sign-up", "sign_up", "create-account",
    "createaccount",
})


def _membership_destination(host, path):
    if not (_MEMBERSHIP_GATE_PATH.search(path) or path.rsplit("/", 1)[-1] in _MEMBERSHIP_LAST_SEGMENT):
        return None
    from src.enrichment.official_job_resolver import ats_type_for_url
    destination = f"https://{host}{path}"
    return None if ats_type_for_url(destination) else destination


# A page served at an ordinary URL that is itself a gate: judged on its title and
# main heading only, since real postings often carry a "sign in to apply" banner.
_AUTHENTICATION_HEADING = re.compile(
    r"\b(?:sign|log)[ -]?in to (?:view|see|read|continue|access|unlock|apply)\b"
    r"|^\s*(?:please )?(?:sign|log)[ -]?in(?: required| to your account)?\s*(?:[|\u2013-].*)?$", re.IGNORECASE)
_MEMBERSHIP_HEADING = re.compile(
    r"\bupgrade (?:your|to (?:a |an )?(?:premium|paid|pro|full)) ?(?:membership|account|plan|subscription)?\b"
    r"|\bbecome a (?:premium |paid |full )?(?:member|subscriber)\b|\bsubscribe to (?:view|see|read|continue|unlock|access|apply)\b"
    r"|\b(?:premium |paid )?(?:members?|subscribers?) only\b|\b(?:membership|subscription) required\b"
    r"|\bcreate (?:a |an |your )?(?:free )?account to (?:view|see|read|continue|unlock|access|apply)\b", re.IGNORECASE)


def gate_page_kind(headings):
    """AUTHENTICATION or MEMBERSHIP when a fetched page's own title/heading is a gate."""
    for heading in headings:
        text = " ".join(str(heading or "").split())
        if _MEMBERSHIP_HEADING.search(text):
            return MEMBERSHIP
        if _AUTHENTICATION_HEADING.search(text):
            return AUTHENTICATION
    return None


# Opaque click trackers of the common email-delivery services. The path carries
# only a token, so the real destination is unknown until it is followed. A
# permitted tracker may be followed as the last retrieval stage (every hop is
# checked), but it is never offered to a person as an application link.
_EMAIL_TRACKER_PATH = re.compile(
    r"^/(?:(?:f/a|ls/click|uni/ls/click|ss/c|wf/click|cl0|track/click|e/c)(?:/|$)|c/ej[\w-]{20,})", re.IGNORECASE)


def opaque_email_tracker(value):
    host, path, _ = _url_parts(value)
    return bool(host and (protected_alert_url(value) or _EMAIL_TRACKER_PATH.match(path)))


def unsafe_link_destination(value):
    """Why a stored URL must not be offered as an application link, else None.

    ``protected_alert``: an opaque or action-taking email link; otherwise the
    protection kind (application form, sign-in, membership). Applies to every
    source. A posting that is only excluded from automated retrieval (kind None,
    e.g. a public listing page) is still a page a person can open.
    """
    if opaque_email_tracker(value):
        return "protected_alert"
    found = classify_blocked_destination(value)
    return found[1] if found else None


# R-01: an ordinary alert URL that was observed opening a protected page. The
# attempt's error text already records it, so no schema is needed. The note is
# about the alert URL itself and is kept by later runs that do not read it.
_ALERT_GATE_NOTE = "Original alert leads to a protected page"
_ALERT_GATE = re.compile(re.escape(_ALERT_GATE_NOTE) + r" \(([a-z ]+)\)")
_STORED_POLICY_SKIP = re.compile(
    r"^(?:Automated retrieval not permitted \((?P<kind>[a-z ]+)\)|Retrieval skipped by policy): (?P<url>\S+)")
ALERT_TRACKER = "protected_alert"


def _gate_kind(kind, destination):
    """The protection an observed destination carries; None for a public listing
    that is only excluded from automated retrieval."""
    return kind.replace(" ", "_") if kind else (ALERT_TRACKER if opaque_email_tracker(destination) else None)


def protected_alert_gate(alert_url, result):
    """The protection kind when reading an ordinary alert URL ended at a protected page."""
    if getattr(result, "status", None) != POLICY_SKIPPED or unsafe_link_destination(alert_url):
        return None   # a protected URL shape needs no observation: it is never requested or offered
    found = _STORED_POLICY_SKIP.match(str(result.error_message or ""))
    return _gate_kind(found["kind"], found["url"]) if found else None


def with_alert_gate(message, kind):
    note = f"{_ALERT_GATE_NOTE} ({kind.replace('_', ' ')})."
    message = str(message or "")
    return message if _ALERT_GATE.search(message) else f"{message} {note}".strip()


def observed_alert_gate(job):
    """The protection kind this record's own attempt observed behind its alert URL, else None.

    Accepts loader and dashboard field names. A row written before the note
    existed is read from its policy message, unless that attempt read a stored
    employer posting instead of the alert.
    """
    message = str(job.get("enrichment_error_message") or job.get("previous_error_message") or "")
    if noted := _ALERT_GATE.search(message):
        return noted[1].replace(" ", "_")
    status = job.get("enrichment_status") or job.get("previous_status")
    if status != POLICY_SKIPPED or job.get("official_url_status") == "FOUND_VERIFIED" or (
            unsafe_link_destination(job.get("apply_url"))):
        return None
    found = _STORED_POLICY_SKIP.match(message)
    return _gate_kind(found["kind"], found["url"]) if found else None


def gated_url_key(value):
    """The page a card would open, under the repository's existing URL normalization.

    A malformed URL is compared as written.
    """
    from src.ui.job_links import public_job_navigation_url
    from src.verified_posting_identity import normalize_official_url
    try:
        return normalize_official_url(public_job_navigation_url(value))
    except ValueError:
        return str(value).strip()


def unsafe_alert_link(job):
    """Why this job's alert URL must not be offered: its shape, or what it was seen to open.

    ``alert_url_gate`` is the dashboard loader's evidence for this URL from any
    record; without it the record's own attempt decides.
    """
    return unsafe_link_destination(job.get("apply_url")) or (
        job["alert_url_gate"] if "alert_url_gate" in job else observed_alert_gate(job))


def unsafe_recovered_link(job, field):
    """Why a stored recovered link must not be offered: its shape, or it is a gated alert URL.

    ``recovered_link_gates`` is the loader's evidence by field, from any record.
    """
    url = job.get(field)
    if not url:
        return None
    if reason := unsafe_link_destination(url) or (job.get("recovered_link_gates") or {}).get(field):
        return reason
    gate = unsafe_alert_link(job)
    return gate if gate and gated_url_key(url) == gated_url_key(job.get("apply_url")) else None


def protected_application_destination(value):
    """(kind, destination) for an application form, sign-in or membership page, else None.

    The destination is host and normalized path only (no query or tokens).
    It is neither retrieved automatically nor offered as an application link
    (R-01, ``unsafe_link_destination``). Percent-encoding is decoded before matching.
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
    membership = _membership_destination(host, path)
    return (MEMBERSHIP, membership) if membership else None


def classify_blocked_destination(value):
    """(redacted destination, protection kind) for a URL that automated
    retrieval must not request, else None.

    The kind is decided from the ORIGINAL URL, including query evidence such
    as ``mode=apply``, and travels separately: the redacted destination
    deliberately drops the query, so it must never be re-classified.
    ``kind`` is APPLICATION_FORM, AUTHENTICATION, MEMBERSHIP or None (other policy skips).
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
        self.kind = kind   # APPLICATION_FORM / AUTHENTICATION / MEMBERSHIP / None, from the original URL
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
