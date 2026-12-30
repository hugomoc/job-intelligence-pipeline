"""Parser for Dice job-alert digest emails.

Evidenced layout (authentic sanitized fixtures in tests/fixtures/dice/):

* Plain-text alternative (primary source). Each job card is a self-contained block::

      <https://www.dice.com/company/<company page>>
      <title, possibly wrapped over several lines>
      <https://www.dice.com/job-detail/<posting UUID>>
      <advertised company>
      <location>
      Posted: MM-DD-YYYY          (or "Posted MM-DD-YYYY")

  The UUID in the direct job-detail URL is the Dice posting ID (``source_job_id``) and the
  canonical URL without query or fragment is ``apply_url``. It is a Dice posting ID, not an
  employer requisition ID.

* HTML alternative (independent consistency check only). Each card is the table holding one
  ``Posted:`` line, one title link through an opaque click tracker
  ``https://elinks.dice.com/a/sc/<token>``, the advertised company in ``<strong>`` and the
  location. Header, alert, "View All Jobs" and footer links lie outside card tables.

Jobs come only from plain-text card blocks: every job has a validated native posting ID and
the canonical direct posting URL; no tracker is ever emitted. When an HTML alternative is
present, its (title, company, location, posted) tuples must agree with the plain-text cards as
multisets (occurrence counts kept); native IDs are never assigned to HTML cards. Messages
without plain-text card blocks (HTML-only messages, connector text derived from the HTML, or
any other plain text) are unsupported and yield ``[]``.

Any malformed or contradictory card, posting reference or alternative returns ``[]`` for the
whole email, so it stays unmarked and retryable. No network request is ever made.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
from bs4.element import NavigableString

CANONICAL_POSTING = "https://www.dice.com/job-detail/"
POSTING_HOST = "www.dice.com"
POSTING_PATH = re.compile(r"/job-detail/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
COMPANY_PATH = re.compile(r"/company/[^/?#\s]+")
TRACKER_HOST = "elinks.dice.com"
TRACKER_PATH = re.compile(r"/a/sc/[A-Za-z0-9._~%=+-][A-Za-z0-9._~%=+/-]*")
POSTED = re.compile(r"Posted:? \d{2}-\d{2}-\d{4}")
URL = re.compile(r"https?://[^\s<>\"]+", re.IGNORECASE)
WHOLE_LINE_URL = re.compile(r"<?(https?://[^\s<>\"]+)>?", re.IGNORECASE)
APPLY_TEXT = re.compile(r"(?:easy )?apply(?: now)?", re.IGNORECASE)
INVISIBLE = dict.fromkeys(map(ord, "​‌‍⁠﻿\xa0"), " ")


@dataclass(frozen=True)
class Card:
    title: str
    company: str
    location: str | None
    posted: str
    posting_id: str | None = None        # plain-text cards only
    primary_link: str | None = None      # HTML cards only: the title link's tracker (checked, never emitted)
    links: frozenset[str] = frozenset()  # HTML cards only: every tracker in the card

    @property
    def fields(self) -> tuple[str, str, str | None, str]:
        return self.title, self.company, self.location, self.posted


def clean(value: str) -> str:
    return " ".join(str(value).translate(INVISIBLE).split())


def _plain_https(url: str, host: str):
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc != host or parts.username or parts.password or port is not None:
        return None
    return parts


def native_posting_id(url: str) -> str | None:
    """Dice posting UUID of a direct https://www.dice.com/job-detail/<uuid> URL (query/fragment ignored)."""
    parts = _plain_https(url.strip(), POSTING_HOST)
    match = POSTING_PATH.fullmatch(parts.path) if parts else None
    return match.group(1) if match else None


def is_company_link(url: str) -> bool:
    parts = _plain_https(url.strip(), POSTING_HOST)
    return bool(parts and COMPANY_PATH.fullmatch(parts.path))


def is_tracker(url: str) -> bool:
    """A supported opaque Dice click tracker: https://elinks.dice.com/a/sc/<token>, nothing else."""
    parts = _plain_https(url.strip(), TRACKER_HOST)
    return bool(parts and not parts.query and not parts.fragment and TRACKER_PATH.fullmatch(parts.path))


# ------------------------------------------------------------------ plain-text alternative
def _line_kind(line: str) -> str:
    if not line:
        return "blank"
    whole = WHOLE_LINE_URL.fullmatch(line)
    if whole and native_posting_id(whole.group(1)):
        return "posting"
    if "job-detail" in line.casefold():
        return "malformed posting"
    if whole and is_company_link(whole.group(1)):
        return "company link"
    if POSTED.fullmatch(line):
        return "posted"
    if line.startswith("Posted:") or URL.search(line):
        return "other"
    return "text"


def plain_text_cards(text: str) -> list[Card] | None:
    """Cards of the plain-text alternative; [] without card structure; None if malformed."""
    lines = [clean(line) for line in (text or "").splitlines()]
    kinds = [_line_kind(line) for line in lines]
    if "malformed posting" in kinds:
        return None
    postings = [index for index, kind in enumerate(kinds) if kind == "posting"]
    if not postings:
        # Company-page links without posting lines: an unrecognized plain-text card layout.
        return None if "company link" in kinds else []
    cards, spans = [], []
    for index in postings:
        cursor, title = index - 1, []
        while cursor >= 0 and kinds[cursor] == "text":
            title.insert(0, lines[cursor])
            cursor -= 1
        while cursor >= 0 and kinds[cursor] == "blank":
            cursor -= 1
        if not title or cursor < 0 or kinds[cursor] != "company link":
            return None
        start, values, cursor = cursor, [], index + 1
        for expected in ("text", "text", "posted"):
            while cursor < len(lines) and kinds[cursor] == "blank":
                cursor += 1
            if cursor >= len(lines) or kinds[cursor] != expected:
                return None
            values.append(lines[cursor])
            cursor += 1
        url = WHOLE_LINE_URL.fullmatch(lines[index]).group(1)
        spans.append((start, cursor - 1))
        cards.append(Card(title=" ".join(title), company=values[0], location=values[1], posted=values[2],
                          posting_id=native_posting_id(url)))
    # Every company link opens a card, every posted date closes one, and cards are separated by blank lines.
    if {s for s, _ in spans} != {i for i, k in enumerate(kinds) if k == "company link"}:
        return None
    if {e for _, e in spans} != {i for i, k in enumerate(kinds) if k == "posted"}:
        return None
    for (_, end), (start, _) in zip(spans, spans[1:]):
        if start <= end or any(kinds[i] != "blank" for i in range(end + 1, start)):
            return None
    return cards


# ------------------------------------------------------------------ HTML alternative
def _visible_strings(tag) -> list[NavigableString]:
    return [node for node in tag.find_all(string=True)
            if type(node) is NavigableString and node.parent.name not in ("style", "script", "title")
            and clean(node)]


def _inside(tag, ancestor) -> bool:
    return any(parent is ancestor for parent in tag.parents)


def html_cards(html: str) -> list[Card] | None:
    """Cards of the HTML alternative; [] without cards; None if any card or reference is malformed."""
    soup = BeautifulSoup(html or "", "html.parser")
    strings = _visible_strings(soup)
    if any(clean(node).startswith("Posted:") and not POSTED.fullmatch(clean(node)) for node in strings):
        return None
    # A card is the nearest table of a posted date. Each card table must hold exactly one posted
    # date (checked below), which also excludes nested or shared card tables.
    tables = []
    for node in strings:
        if POSTED.fullmatch(clean(node)):
            table = node.find_parent("table")
            if table is None:
                return None
            tables.append(table)
    anchors = soup.find_all("a")
    if any("job-detail" in (anchor.get("href") or "").casefold() for anchor in anchors):
        return None          # direct posting links in HTML are not part of the evidenced layout
    cards, card_anchors = [], set()
    for table in tables:
        titles, links = [], []
        for anchor in table.find_all("a"):
            card_anchors.add(id(anchor))
            href, text = (anchor.get("href") or "").strip(), clean(anchor.get_text(" "))
            if is_tracker(href):
                links.append(href)
            if not text:
                continue                         # logo or image link
            if not is_tracker(href):
                return None
            if not APPLY_TEXT.fullmatch(text):
                titles.append((anchor, text, href))
        if len(titles) != 1 or titles[0][0].find_parent("table") is not table:
            return None
        values = [node for node in _visible_strings(table) if node.find_parent("a") is None]
        posted = [node for node in values if POSTED.fullmatch(clean(node))]
        strong = [node for node in values if not POSTED.fullmatch(clean(node))
                  and node.find_parent("strong") is not None and _inside(node.find_parent("strong"), table)]
        classified = {id(node) for node in posted + strong}
        other = [node for node in values if id(node) not in classified]
        if len(posted) != 1 or len(strong) > 1 or len(other) > 1:
            return None
        cards.append(Card(title=titles[0][1], company=clean(strong[0]) if strong else "",
                          location=clean(other[0]) if other else None, posted=clean(posted[0]),
                          primary_link=titles[0][2], links=frozenset(links)))
    # Cards sharing a tracker must agree on every comparable field (they stay separate occurrences).
    fields_by_link: dict[str, set] = {}
    for card in cards:
        for link in card.links:
            fields_by_link.setdefault(link, set()).add(card.fields)
    if any(len(fields) > 1 for fields in fields_by_link.values()):
        return None
    # A link outside every card that repeats a card title must use a tracker of a card with that title.
    for anchor in anchors:
        title = clean(anchor.get_text(" ")).casefold()
        if id(anchor) in card_anchors or not any(card.title.casefold() == title for card in cards):
            continue
        href = (anchor.get("href") or "").strip()
        if not any(card.title.casefold() == title and href in card.links for card in cards):
            return None
    return cards


# ------------------------------------------------------------------ email
def _job(card: Card, posting_id: str, apply_url: str) -> dict[str, Any]:
    return {
        "source": "dice",
        "source_job_id": posting_id,
        "title": card.title,
        "company_name": card.company,
        "location": card.location,
        "salary_text": None,
        "description": None,
        "apply_url": apply_url,
        "posted_age_text": card.posted.replace("Posted ", "Posted: "),
    }


def _grouped(cards: list[Card], same) -> list[list[Card]] | None:
    """Cards grouped (transitively) by shared identity, in order of first appearance;
    None if any group's cards disagree on a comparable field (never merged or completed)."""
    parent = list(range(len(cards)))

    def root(index: int) -> int:
        while parent[index] != index:
            index = parent[index]
        return index
    for i in range(len(cards)):
        for j in range(i):
            if same(cards[i], cards[j]):
                parent[root(i)] = root(j)
    groups: dict[int, list[int]] = {}
    for index in range(len(cards)):
        groups.setdefault(root(index), []).append(index)
    ordered = sorted(groups.values(), key=lambda members: members[0])
    if any(len({cards[i].fields for i in members}) != 1 for members in ordered):
        return None
    return [[cards[i] for i in members] for members in ordered]


def parse_dice_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Parse a Dice job-alert digest; [] for non-job, unsupported or inconsistent emails."""
    text_cards = plain_text_cards(text or "")
    if not text_cards:
        return []        # no plain-text card blocks: unsupported (HTML is never a job source)
    markup_cards = html_cards(html) if html else []
    if markup_cards is None:
        return []
    referenced = set()
    for link in links or []:
        if "job-detail" in link.casefold():
            posting_id = native_posting_id(link)
            if posting_id is None:
                return []
            referenced.add(posting_id)
    if not referenced <= {card.posting_id for card in text_cards}:
        return []
    if html and Counter(c.fields for c in text_cards) != Counter(c.fields for c in markup_cards):
        return []
    groups = _grouped(text_cards, lambda a, b: a.posting_id == b.posting_id)
    if groups is None:
        return []
    return [_job(group[0], group[0].posting_id, CANONICAL_POSTING + group[0].posting_id) for group in groups]
