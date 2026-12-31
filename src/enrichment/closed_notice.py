"""Does an opened job page say that this job is closed?

One phrase list and one function for every site. ``page_state`` reads only what a visitor
sees, and a notice counts only where it speaks about the page's own job: near its title, in
a banner, in place of Apply, or as the page's main message.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from urllib.parse import parse_qsl, urljoin, urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag

OPEN = "OPEN"
CLOSED = "CLOSED"
POSSIBLY_CLOSED = "POSSIBLY_CLOSED"     # sent to a home, search or other job page without a notice
UNKNOWN = "UNKNOWN"                     # blocked, sign-in, timeout, error page or nothing conclusive


@dataclass(frozen=True)
class PageState:
    state: str
    notice: str = ""
    where: str = ""


_UNKNOWN = PageState(UNKNOWN)
GONE = "HTTP 410"                       # ``where`` of a posting that its own site calls gone (J-31)

_JOB = r"(?:job|position|role|posting|listing|vacancy|opening|requisition|opportunity|advert|advertisement)"
_ENDED = r"(?:closed|expired|filled|removed|deleted|deactivated|unpublished|withdrawn|taken down|taken offline|archived)"
CLOSED_PHRASES = tuple(re.compile(pattern, re.IGNORECASE) for pattern in (
    # Not a limit on who may apply: "not accepting candidates residing in ..." says nothing about closing.
    r"\b(?:no longer|not(?: currently)?|stopped|has ceased) (?:accepting|taking|receiving|considering)"
    r"(?: any)?(?: new| more| further| additional)? (?:applications|applicants|candidates|submissions)\b"
    r"(?=\W*$|[.!,;:]|\s+(?:for (?:this|the)\b|at this time|at the moment|right now|anymore|any more|on\b))",
    rf"\b{_JOB}\b(?![^.!?]*\b(?:to|for|with) {_ENDED})[^.!?]{{0,60}}\b(?:is|was|has|has been|have been|been|now|already)"
    rf"(?: \w+)? {_ENDED}\b(?! (?:to|with|from (?!our|this|public|the (?:web)?site|the job board)))",
    rf"\b{_JOB}\b[^.!?]{{0,60}}\bno longer (?:available|active|open|exists?|posted|live|online|advertised|valid|being \w+)\b",
    rf"\b{_JOB}\b[^.!?]{{0,40}}\b(?:is|are) (?:inactive|unavailable|not (?:available|active) any ?more)\b",
    r"\bapplications? (?:for this \w+ )?(?:is|are|have|has)(?: now| been)* closed\b",
    r"\bapplications? closed\b",
))
# A whole short label, such as a badge or a page heading.
CLOSED_LABEL = re.compile(
    rf"^\W*(?:this |sorry,? (?:this |the )?)?(?:{_JOB} {_ENDED}|{_ENDED} {_JOB}|{_JOB} not found"
    rf"|{_JOB} no longer available|no longer available)\W*$", re.IGNORECASE)
# A button that used to be Apply.
CLOSED_BUTTON = re.compile(r"^\W*(?:closed|expired|filled|(?:position|job) (?:closed|filled))\W*$", re.IGNORECASE)
# The sentence describes a case or the future, not what happened to this job.
_CONDITIONAL = re.compile(
    r"\b(?:if|when|whenever|once|unless|until|till|after|before|should|may|might|could|can|will|would|in case|in the event"
    r"|as soon as|whether|sometimes|or until)\b", re.IGNORECASE)
_PLURAL = re.compile(r"\b(?:jobs|positions|roles|postings|listings|vacancies|openings|opportunities)\b", re.IGNORECASE)

_HIDDEN_CLASS = {"hidden", "d-none", "is-hidden", "visually-hidden", "sr-only", "hide", "invisible", "screen-reader-only"}
_HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden", re.IGNORECASE)
_OTHER_JOBS_NAME = re.compile(
    r"(?:similar|related|recommended|suggested|more|other|browse|recent|also)[-_ ]?(?:viewed|jobs?|positions?|roles?|openings?|postings?)"
    r"|(?:jobs?|people)[-_ ]?(?:recommendations?|also[-_ ]?viewed)|similarjobs|breadcrumb|site-?footer", re.IGNORECASE)
_OTHER_JOBS_HEADING = re.compile(
    r"^\W*(?:(?:similar|related|recommended|suggested|more|other|recently viewed|recent|browse)\b.{0,40}\b(?:jobs|positions|roles"
    r"|openings|opportunities|postings)|people also viewed|jobs you (?:may|might) .{0,20}|you (?:may|might) also (?:like|be interested).{0,20})",
    re.IGNORECASE)
_BANNER = re.compile(r"banner|alert|notice|notification|callout|closed|expired|inactive|unavailable|status|flash|warning|"
                     r"error|not-?found|empty-?state", re.IGNORECASE)
_APPLY_NAME = re.compile(r"apply|application", re.IGNORECASE)
_BLOCKS = {"p", "div", "li", "section", "article", "main", "header", "h1", "h2", "h3", "h4", "h5", "h6", "td", "tr", "button",
           "figcaption", "figure", "blockquote", "dd", "dt", "aside", "body", "form", "label", "title", "span", "strong", "a"}
_NEAR_TITLE = 400        # visible characters between the title and the notice
_SHORT_PAGE = 700        # a page this short has nothing but its message


# --- Reading what a visitor sees -------------------------------------------------------

def _names(tag: Tag) -> str:
    return " ".join([str(tag.get("id") or ""), *(tag.get("class") or []), str(tag.get("data-testid") or "")])


def _is_hidden(tag: Tag) -> bool:
    return (tag.has_attr("hidden") or str(tag.get("aria-hidden")).casefold() == "true"
            or bool(_HIDDEN_CLASS & {name.casefold() for name in tag.get("class") or ()})
            or bool(_HIDDEN_STYLE.search(str(tag.get("style") or "")))
            or (tag.name == "input" and tag.get("type") == "hidden"))


def _visible(html: str) -> BeautifulSoup:
    """The page without scripts, hidden text, navigation, footers and lists of other jobs."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "template", "nav", "footer", "iframe", "svg", "option"]):
        tag.decompose()
    title = soup.find("h1")
    for tag in soup.find_all(True):
        if tag.decomposed or tag.name in ("html", "body"):
            continue
        holds_title = title is not None and not title.decomposed and (tag is title or title in tag.descendants)
        if _is_hidden(tag) or str(tag.get("role") or "") in ("navigation", "contentinfo") or (
                not holds_title and _OTHER_JOBS_NAME.search(_names(tag))):
            tag.decompose()
    for heading in soup.find_all(["h2", "h3", "h4", "h5"]):
        if heading.decomposed or not _OTHER_JOBS_HEADING.search(heading.get_text(" ", strip=True)):
            continue
        # The heading's own section: its following siblings, up to a heading of the same level.
        for sibling in list(heading.next_siblings):
            if isinstance(sibling, Tag) and sibling.name in ("h1", "h2") and sibling.name <= heading.name:
                break
            sibling.extract()
        heading.extract()
    return soup


def _pieces(soup: BeautifulSoup):
    """(block element, its own visible text, characters before it) in reading order."""
    position, pieces = 0, []
    for text in soup.find_all(string=True):
        if type(text) is not NavigableString:
            continue                                    # comments, doctype
        value = " ".join(text.split())
        if not value:
            continue
        block = next((parent for parent in text.parents if parent.name in _BLOCKS and parent.name not in ("span", "strong", "a")),
                     text.parent)
        if pieces and pieces[-1][0] is block:
            pieces[-1][1].append(value)
        else:
            pieces.append((block, [value], position))
        position += len(value) + 1
    return [(block, " ".join(values), start) for block, values, start in pieces], position


def closed_sentence(text: str) -> str:
    """The sentence of ``text`` that says a job is closed, or ''."""
    for sentence in re.split(r"(?<=[.!?])\s+|\s[|\u2022\u00b7]\s", text):
        if len(sentence) > 400 or sentence.rstrip().endswith("?"):
            continue
        if CLOSED_LABEL.match(sentence):
            return sentence.strip()
        for phrase in CLOSED_PHRASES:
            if (match := phrase.search(sentence)) and not _CONDITIONAL.search(sentence[:match.end()]) and not (
                    _PLURAL.search(match[0])):
                return sentence.strip()
    return ""


def saved_text_state(text: str | None) -> PageState:
    """CLOSED, POSSIBLY_CLOSED or UNKNOWN for a job description saved earlier, as plain text.

    The same phrase list as an opened page. Text keeps no layout, so a notice is about this job
    near the start or alone on its own line, and only possibly inside a longer paragraph. A list
    of other jobs, and everything after its heading, is ignored.
    """
    position, possibly = 0, _UNKNOWN
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if _OTHER_JOBS_HEADING.search(line):
            break
        if sentence := closed_sentence(line):
            if position + line.find(sentence) <= _NEAR_TITLE:
                return PageState(CLOSED, sentence[:300], "near the start")
            if sentence == line:
                return PageState(CLOSED, sentence[:300], "own line")
            if possibly is _UNKNOWN:
                possibly = PageState(POSSIBLY_CLOSED, sentence[:300], "inside the text")
        position += len(line) + 1
    return possibly


def _in_other_card(block: Tag, title: Tag | None) -> bool:
    """The text sits in a list entry or card that links to a job of its own."""
    for parent in [block, *block.parents]:
        if title is not None and (parent is title or title in parent.descendants):
            return False
        if parent.name in ("li", "tr", "article") or re.search(r"\bcard|result", _names(parent), re.IGNORECASE):
            if any(len(link.get_text(strip=True)) > 3 and not str(link["href"]).startswith("#")
                   for link in parent.find_all("a", href=True)):
                return True
    return False


def _where(block: Tag, text: str, start: int, title: Tag | None, title_span, length: int) -> str:
    """Why the text at this place is about the page's own job, or ''."""
    if block.name in ("h1", "title"):
        return "main message"
    if length < _SHORT_PAGE:
        return "main message"
    parents = [block, *list(block.parents)[:4]]
    parents = [tag for tag in parents if tag.name not in ("body", "html", "[document]")
               and len(tag.get_text(" ", strip=True)) < max(400, 2 * len(text))]
    if any(str(tag.get("role") or "") in ("alert", "status") or _BANNER.search(_names(tag)) for tag in parents):
        return "banner"
    if any(tag.name == "button" or _APPLY_NAME.search(_names(tag)) for tag in parents):
        return "in place of Apply"
    if title_span is not None and (title_span[0] - _NEAR_TITLE <= start <= title_span[1] + _NEAR_TITLE):
        return "near the title"
    return ""


def _notice(soup: BeautifulSoup, job_title: str | None):
    """(sentence, where, characters before it, the title's place) of the first notice about this job."""
    pieces, length = _pieces(soup)
    title = next((tag for tag in soup.find_all(["h1", "h2"]) if job_title and _same_text(tag.get_text(" "), job_title)),
                 None) or soup.find("h1")
    title_span = next(((start, start + len(text)) for block, text, start in pieces
                       if title is not None and (block is title or title in block.parents)), None)
    for block, text, start in pieces:
        sentence = closed_sentence(text)
        if not sentence and (block.name == "button" or _APPLY_NAME.search(_names(block))) and CLOSED_BUTTON.match(text):
            return text, "in place of Apply", start, title_span
        if sentence and not _in_other_card(block, title) and (
                where := _where(block, text, start, title, title_span, length)):
            return sentence, where, start, title_span
    return None


def _same_text(left: str, right: str) -> bool:
    return re.sub(r"\W+", "", left).casefold() == re.sub(r"\W+", "", right).casefold()


# --- Where the request ended ----------------------------------------------------------

_HOME_PATH = re.compile(r"^(?:/(?:[a-z]{2}(?:[-_][a-z]{2})?|index\.\w+|home|careers?|jobs?|en|us))*/?$", re.IGNORECASE)
_SEARCH_PATH = re.compile(
    r"/(?:job-?search|search(?:-?(?:results?|jobs?))?|jobs/(?:search|collections|browse)|browse-jobs|all-jobs|openings|vacancies"
    r"|[\w-]+-jobs(?:-in-[\w-]+)?)(?:/|\.\w+)?$", re.IGNORECASE)
_SEARCH_QUERY = frozenset({"q", "query", "keywords", "keyword", "search", "l", "where"})


def _posting_ids(url: str) -> set[str]:
    from src.enrichment.job_description import linkedin_posting_id
    from src.verified_posting_identity import url_requisition_ids, verified_posting_key_from_url
    ids = set()
    for read in (linkedin_posting_id, verified_posting_key_from_url, url_requisition_ids):
        try:
            found = read(url)
        except (TypeError, ValueError):
            continue
        ids |= set(found) if isinstance(found, (set, frozenset)) else {found} if found else set()
    # A key made from the URL itself names the page, not a posting number.
    return {str(value).casefold() for value in ids if not str(value).startswith("official-url:")}


def _parts(url):
    try:
        parts = urlsplit(str(url or ""))
        return (parts.hostname or "").casefold().removeprefix("www."), parts.path.rstrip("/").casefold() or "/", parts.query
    except ValueError:
        return "", "/", ""


def redirected_away(requested_url: str | None, final_url: str | None) -> str:
    """'home', 'search' or 'another job' when the request did not end at its own job, else ''.

    An alert or tracking link that ends at a job page is an ordinary redirect.
    """
    requested, final = _parts(requested_url), _parts(final_url)
    if not final[0] or requested[:2] == final[:2] and "expired_jd_redirect" not in final[2]:
        return ""
    ids = _posting_ids(str(final_url))
    if "expired_jd_redirect" in final[2]:
        return "search"
    if not ids:
        if _HOME_PATH.match(final[1]):
            return "home"
        if _SEARCH_PATH.search(final[1]) or _SEARCH_QUERY & {name.casefold() for name, _ in parse_qsl(final[2])}:
            return "search"
    own = _posting_ids(str(requested_url))
    return "another job" if own and ids and requested[0] == final[0] and not own & ids else ""


def one_posting_address(url: str | None) -> bool:
    """The address names one exact posting by its own number: never a list, a home page or a title alone."""
    from src.enrichment.company_pages import _LIST_PARAMETERS, _LIST_PATHS, _LIST_WORDS
    from src.enrichment.employer_careers import is_other_kind_of_page
    from src.enrichment.named_website import _POSTING_NUMBER
    from src.verified_posting_identity import is_specific_job_posting_url
    url = str(url or "")
    try:
        if _posting_ids(url):
            return True
        folders = [part.casefold() for part in urlsplit(url).path.split("/") if part]
        names = {name.casefold() for name, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)}
        if (not folders or not _LIST_PATHS.isdisjoint(folders) or not _LIST_PARAMETERS.isdisjoint(names)
                or _LIST_WORDS.search(folders[-1]) or re.fullmatch(r"(?:19|20)\d\d", folders[-1]) or is_other_kind_of_page(url)):
            return False
        return is_specific_job_posting_url(url) or any(map(_POSTING_NUMBER.fullmatch, folders))
    except ValueError:
        return False


# --- The posting's own end date --------------------------------------------------------

def _own_postings(soup: BeautifulSoup, page_url: str) -> list[dict]:
    """This page's own JobPosting data."""
    from src.enrichment.job_description import is_job_posting_type, walk_json
    nodes = []
    for script in soup.find_all("script", type="application/ld+json"):
        try:
            nodes += [node for node in walk_json(json.loads(script.get_text())) if is_job_posting_type(node.get("@type"))]
        except (TypeError, ValueError):
            continue
    if len(nodes) != 1:                                 # other JobPosting nodes are other jobs
        nodes = [node for node in nodes
                 if node.get("url") and _parts(urljoin(page_url, str(node["url"])))[:2] == _parts(page_url)[:2]]
    return nodes


def _end(value: str) -> datetime | None:
    """When a posting with this validThrough ends, or None when it is not a date."""
    try:
        end = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if re.fullmatch(r"\d{4}-?\d{2}-?\d{2}", value):     # a date alone lasts until that day ends everywhere in the US
        end = datetime.combine(end.date() + timedelta(days=1), time(12), timezone.utc)
    elif end.tzinfo is None:
        end = end.replace(tzinfo=timezone.utc)
    return end


def _expired_on(soup: BeautifulSoup, page_url: str, now: datetime) -> str:
    """A past validThrough of this page's own JobPosting, or ''."""
    values = {str(node["validThrough"]).strip() for node in _own_postings(soup, page_url) if node.get("validThrough")}
    if len(values) != 1:
        return ""
    value = values.pop()
    end = _end(value)
    return value if end is not None and end < now else ""


# --- The one check ---------------------------------------------------------------------

def _offers_application(soup: BeautifulSoup) -> bool:
    return any(re.search(r"\bapply\b|\bapplication\b", " ".join([tag.get_text(" ", strip=True), str(tag.get("value") or "")]),
                         re.IGNORECASE) and not tag.has_attr("disabled") and tag.get("aria-disabled") != "true"
               for tag in soup.find_all(["a", "button", "input"]))


def _script_draws_apply(original: BeautifulSoup, heading: str, page_url: str, now: datetime) -> bool:
    """The page's own data shows this job open, and its script draws an Apply link for it (Built In, J-24).

    Such a link sits in a ``<template>``, which a visitor's browser fills in, so it counts only with the
    page's own JobPosting data: the heading's title, a company and no past or unreadable end date. The
    link must lead to this page's own address, or name it as the ``destination`` after a sign-in ("Log in
    to easy apply"). A plain sign-in link, or an Apply link for another page, is no proof.
    """
    from src.enrichment.job_description import organization_name
    nodes = _own_postings(original, page_url)
    if len(nodes) != 1 or not _same_text(str(nodes[0].get("title") or ""), heading) or not organization_name(
            nodes[0].get("hiringOrganization")):
        return False
    if until := str(nodes[0].get("validThrough") or "").strip():
        end = _end(until)
        if end is None or end < now:
            return False

    def leads_here(address):
        host, path, query = _parts(urljoin(page_url, address))
        return (host, path) == here or host == here[0] and any(
            name == "destination" and _parts(urljoin(page_url, value))[:2] == here for name, value in parse_qsl(query))
    here = _parts(page_url)[:2]
    return any(re.search(r"\bapply\b", f"{link.get_text(' ', strip=True)} {link.get('aria-label') or ''}", re.IGNORECASE)
               and leads_here(str(link["href"]))
               for template in original.find_all("template") for link in template.find_all("a", href=True))


def page_state(html: str | None, *, requested_url: str | None, final_url: str | None = None, http_status: int | None = 200,
               job_title: str | None = None, now: datetime | None = None) -> PageState:
    """OPEN, CLOSED, POSSIBLY_CLOSED or UNKNOWN for one opened page.

    A refusal, a sign-in page, an error page without a notice and a page that proves nothing
    are all UNKNOWN. A redirect away from the job is only POSSIBLY_CLOSED without a notice.
    HTTP 410 at one exact posting address is CLOSED for that link, also with an empty page; HTTP 404 is not.
    """
    from src.enrichment.job_description import appears_to_be_block_page
    from src.enrichment.retrieval_policy import classify_blocked_destination, gate_page_kind

    status = http_status or 200
    page_url = str(final_url or requested_url or "")
    if status in (401, 403, 429) or status >= 500 or classify_blocked_destination(page_url):
        return _UNKNOWN
    # The site says that this address is gone for good. A 404 can also be an error, so it alone says nothing.
    gone = PageState(CLOSED, "HTTP 410: the site says that this posting is gone", GONE) if (
        status == 410 and one_posting_address(page_url) and not redirected_away(requested_url, page_url)) else _UNKNOWN
    if not html:
        return gone
    original = BeautifulSoup(html, "html.parser")
    if appears_to_be_block_page(original):
        return _UNKNOWN
    headings = [tag.get_text(" ", strip=True) for tag in (original.title, original.find("h1")) if tag is not None]
    if gate_page_kind(headings):
        return _UNKNOWN
    soup = _visible(html)
    away = redirected_away(requested_url, page_url)
    found = _notice(soup, None if away else job_title)
    if found:
        sentence, where, start, title_span = found
        # On another job's page only a notice above its title can speak about the job that was asked for.
        if away != "another job" or where in ("banner", "main message") or (title_span and start < title_span[0]):
            return PageState(CLOSED, sentence[:300], where)
    if away:
        return PageState(POSSIBLY_CLOSED, f"The link now opens {'a ' if away != 'another job' else ''}{away}"
                         f"{' page' if away != 'another job' else ''}", "redirect")
    if status >= 400:
        return gone
    now = now or datetime.now(timezone.utc)
    if expired := _expired_on(original, page_url, now):
        return PageState(CLOSED, f"The posting's own end date has passed: {expired}", "end date")
    title = soup.find("h1")
    if title is not None and (_offers_application(soup) or _script_draws_apply(
            original, title.get_text(" ", strip=True), page_url, now)):
        return PageState(OPEN)
    return _UNKNOWN
