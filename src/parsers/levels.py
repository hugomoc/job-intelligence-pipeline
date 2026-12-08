"""Parser for Levels.fyi job-alert emails (native digest layout), with the legacy Built In fallback.

Evidenced layout (authentic sanitized fixtures in tests/fixtures/levels/): one section per job
alert; each job card is a ``salary-row`` table wrapped by its posting link, holding the advertised
company (``company-name``), location (``location-subtext``), title (``truncatedTitle``) and an
optional salary (``salary-column-header``). A posting matching several alerts is shown as a
separate, identical card in each section.

Posting identity: the native ``jobId`` of ``https://(www.)levels.fyi/jobs?jobId=<id>``, either
direct or inside the ``etk.levels.fyi/CL0/<percent-encoded destination>/...`` click-tracking
wrapper. The wrapper is decoded locally (a bounded number of percent-decoding rounds); no redirect
is ever followed. The stored URL is canonical and keeps only the ``jobId``.

Binding is per card: fields come only from the posting's own card, never from neighbouring or
enclosing containers. Every job card must be attributed to exactly one validated posting and
must bind (one title; at most one company, location and salary). All cards of a posting must
agree on title, company, location and salary; one job is produced per posting. The email yields
nothing (and so stays unmarked) when any card fails these rules, when repeated cards disagree, or
when a validated posting referenced anywhere in the message (HTML links, plain-text part or
supplied links) has no bound HTML card. A link outside any card is permitted when its posting
binds elsewhere.

Messages linking to Levels.fyi are handled natively and never fall back to Built In; non-job
Levels messages (product, salary, sign-in) yield nothing. Other messages in the Levels folder keep
the original Built In behaviour.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

from bs4 import BeautifulSoup

from src.parsers.builtin import parse_builtin_email

LEVELS_HOSTS = {"levels.fyi", "www.levels.fyi"}
WRAPPER_HOST = "etk.levels.fyi"
WRAPPER_PREFIX = "CL0"            # /CL0/<encoded destination>/<version>/<message id>/<signature>
MAX_DECODE_ROUNDS = 2
JOB_ID = re.compile(r"[a-z0-9]{8,32}")       # evidenced: 13 lowercase alphanumerics
CANONICAL_URL = "https://www.levels.fyi/jobs?jobId="
CARD = "salary-row"
FIELDS = {"title": "truncatedTitle", "company": "company-name", "location": "location-subtext",
          "salary": "salary-column-header"}
URL_IN_TEXT = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)


def clean(value: str) -> str:
    return " ".join(value.replace("\xa0", " ").split())


def plain_web_url(parts) -> bool:
    """http(s) scheme, no credentials and no explicit port (parts.port may raise ValueError)."""
    return (parts.scheme.casefold() in ("http", "https") and parts.username is None and parts.password is None
            and parts.port is None)


def unwrap(href: str) -> str | None:
    """Destination of a supported etk.levels.fyi wrapper, the href itself when it is not a
    wrapper, or None for a wrapper of unsupported shape. Decoding is local and bounded."""
    parts = urlsplit(href)
    if (parts.hostname or "").casefold() != WRAPPER_HOST:
        return href
    if not plain_web_url(parts):
        return None           # the wrapper itself must be http(s), without credentials or port
    segments = parts.path.split("/")
    if len(segments) < 3 or segments[1] != WRAPPER_PREFIX:
        return None
    # The destination is one path segment: "/", "?" and "&" are percent-encoded; "=" may stay literal.
    value = segments[2]
    for _ in range(MAX_DECODE_ROUNDS):
        value = unquote(value)
        if re.match(r"https?://", value, re.IGNORECASE):
            return value
    return None


def canonical_posting(href: str) -> tuple[str, str] | None:
    """(canonical posting URL, native jobId) for a direct or supported-wrapped Levels posting link.

    Requires an http(s) levels.fyi / www.levels.fyi host without port or credentials, path /jobs
    and exactly one distinct, well-formed jobId. Lookalike hosts, nested or unsupported wrappers,
    malformed IDs and conflicting jobId values are rejected."""
    try:
        destination = unwrap(href.strip())
        if destination is None:
            return None
        parts = urlsplit(destination)
        if not plain_web_url(parts) or (parts.hostname or "").casefold() not in LEVELS_HOSTS:
            return None
    except ValueError:
        return None
    if parts.path.rstrip("/") != "/jobs":
        return None
    values = {value for key, value in parse_qsl(parts.query, keep_blank_values=True) if key == "jobId"}
    if len(values) != 1:
        return None
    job_id = values.pop()
    if not JOB_ID.fullmatch(job_id):
        return None
    return CANONICAL_URL + job_id, job_id


def is_levels_message(text: str, html: str | None, links: list[str] | None) -> bool:
    """A message that links to any Levels.fyi host is handled natively (no Built In fallback)."""
    urls = list(links or []) + URL_IN_TEXT.findall(text or "")
    if html:
        urls += [anchor["href"] for anchor in BeautifulSoup(html, "html.parser").find_all("a", href=True)]
    for url in urls:
        try:
            host = (urlsplit(url.strip()).hostname or "").casefold()
        except ValueError:
            continue
        if host == "levels.fyi" or host.endswith(".levels.fyi"):
            return True
    return False


def card_container(anchor, job_id: str):
    """The posting's own card: the single card inside its link, else the card enclosing the link.

    The card must not nest or sit inside another card, and every link that holds or wraps it must
    resolve to this same posting. Nothing outside the card is ever considered."""
    inside = anchor.find_all(class_=CARD)
    if len(inside) > 1:
        return None
    card = inside[0] if inside else anchor.find_parent(class_=CARD)
    if card is None or card.find(class_=CARD) is not None or card.find_parent(class_=CARD) is not None:
        return None
    links = card.find_all("a", href=True)
    wrapper = card.find_parent("a", href=True)
    if wrapper is not None:
        links.append(wrapper)
    referenced = {posting[1] if (posting := canonical_posting(link["href"])) else None for link in links}
    return card if referenced == {job_id} else None


def card_fields(card) -> dict[str, str | None] | None:
    """Title (required) and optional company, location and salary from the card's own field slots."""
    found = {name: [value for element in card.find_all(class_=css) if (value := clean(element.get_text(" ")))]
             for name, css in FIELDS.items()}
    if len(found["title"]) != 1 or any(len(values) > 1 for values in found.values()):
        return None
    return {name: (values[0] if values else None) for name, values in found.items()}


def referenced_postings(text: str, links: list[str] | None) -> set[str]:
    """Validated jobIds referenced by the plain-text part or the supplied links (never parsed into jobs)."""
    return {posting[1] for url in list(links or []) + URL_IN_TEXT.findall(text or "")
            if (posting := canonical_posting(url))}


def parse_native(html: str | None, text: str = "", links: list[str] | None = None) -> list[dict[str, Any]]:
    if not html:
        return []      # the plain-text alternative is not used to create jobs
    soup = BeautifulSoup(html, "html.parser")
    bound: dict[str, dict[int, dict]] = {}     # jobId -> {card: fields}, in first-link order
    attributed: set[int] = set()
    for anchor in soup.find_all("a", href=True):
        posting = canonical_posting(anchor["href"])
        if posting is None:
            continue
        job_id = posting[1]
        cards = bound.setdefault(job_id, {})
        card = card_container(anchor, job_id)
        if card is None:
            continue          # an outside link; the posting still needs a bound card elsewhere
        attributed.add(id(card))
        fields = card_fields(card)
        if fields is None:
            return []         # a job card with missing or ambiguous fields: never skipped
        cards[id(card)] = fields
    # A job card that no validated posting can claim is not understood: reject the email.
    if any(id(card) not in attributed for card in soup.find_all(class_=CARD)):
        return []
    # Every validated posting the message references elsewhere must also have a bound HTML card.
    if referenced_postings(text, links) - set(bound):
        return []
    jobs = []
    for job_id, cards in bound.items():
        if not cards:
            return []         # a validated posting without any defensibly bound card
        variants = {tuple((value or "").casefold() for value in fields.values()) for fields in cards.values()}
        if len(variants) != 1:
            return []         # repeated cards disagree: ambiguous, never guessed or combined
        fields = next(iter(cards.values()))
        jobs.append({
            "source": "levels",
            "source_job_id": job_id,
            "title": fields["title"],
            "company_name": fields["company"] or "",
            "location": fields["location"],
            "salary_text": fields["salary"],
            "description": None,
            "apply_url": CANONICAL_URL + job_id,
            "posted_age_text": None,
        })
    return jobs


def parse_levels_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    if is_levels_message(text, html, links):
        return parse_native(html, text, links)
    # Legacy: the Levels folder previously received Built In alerts; keep that behaviour unchanged.
    return parse_builtin_email(
        text=text,
        html=html,
        links=links,
    )
