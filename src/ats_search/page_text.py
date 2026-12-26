"""A posting's text as Tavily sends it with a search result, used instead of opening the posting's page.

The text is a copy (user decision, December 25, 2026). It is used only for sites whose postings have
no public JSON, and only under the rules of the other copied descriptions (``readable_copies``): the
title, company and place that the company's own list states, a full description, and no sign that the
job is closed. It never proves the link or that the job is open: both come from the company's list.
"""
from __future__ import annotations

import html
import re

from src.ats_search.boards import FROM_PAGE, Listing

SOURCE = "copy_tavily"
NOTE = "Description from Tavily, not verified"

_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*\s*$")
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)\s]*(?:\s[^)]*)?\)")
_LINK = re.compile(r"\[([^\[\]]*)\]\((?:[^()]|\([^()]*\))*\)")
_ESCAPED = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|>&~])")
_LOCATION_LABEL = re.compile(r"^(?:job\s+)?location\s*(?::\s*(.*))?$", re.I)


def _words(line) -> str:
    """One line of markdown as plain words."""
    line = re.sub(r"\*\*|__|`", "", _LINK.sub(r"\1", _IMAGE.sub("", line)))
    line = re.sub(r"(?<!\w)\*(?=\S)|(?<=\S)\*(?!\w)", "", line)
    return " ".join(html.unescape(_ESCAPED.sub(r"\1", line)).split())


def plain(markdown) -> tuple[list[str], list[str]]:
    """(lines of plain text, headings)."""
    lines, headings = [], []
    for line in str(markdown or "").splitlines():
        heading = _HEADING.match(line)
        words = _words(heading[1] if heading else line)
        lines.append(words)
        if heading and words:
            headings.append(words)
    return lines, headings


def _stated_place(lines, place) -> str:
    """The place the page states: after a "Location" label, or the listed place on a line of its own."""
    lines = [re.sub(r"^[-•*+]\s+", "", line) for line in lines if line]
    for index, line in enumerate(lines):
        if label := _LOCATION_LABEL.match(line):
            if stated := (label[1] or "").strip() or next(iter(lines[index + 1:index + 2]), ""):
                return stated
    return next((line for line in lines if place and line.casefold() == place.casefold()), "")


def read(row, company, page_title, markdown) -> Listing | None:
    """The posting with this text, or None when any check fails. ``row``: what the company's list says."""
    from src.enrichment.closed_notice import UNKNOWN, saved_text_state
    from src.enrichment.company_pages import _location_problem
    from src.enrichment.job_description import JobDescriptionResult, count_words
    from src.enrichment.job_identity import same_title_main_words
    from src.enrichment.official_job_resolver import incomplete_description
    from src.enrichment.other_copies import _names_company, _titles
    if row["site"] not in FROM_PAGE or row["closed"] or not (row["title"] and company and row["location"]):
        return None
    job = dict(title=row["title"], company_name=company, location=row["location"])
    lines, headings = plain(markdown)

    def same_title(text):
        return same_title_main_words(row["title"], text, (row["location"],))
    # What stands above the title is the site's menu.
    start = next((index for index, line in enumerate(lines) if line and same_title(line)), 0)
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines[start:])).strip()
    place = _stated_place(lines[start:], row["location"])
    result = JobDescriptionResult(
        requested_url=row["url"], final_url=row["url"], status="enriched", http_status=None, extraction_method=SOURCE,
        description=text, word_count=count_words(text), error_message=None, resolved_location=place or None,
        resolved_location_source="jobposting_json_ld" if place else None,
        page_headings=(*headings, *([_words(page_title)] if page_title else [])))
    if (incomplete_description(result) or text.endswith(("...", "…")) or saved_text_state("\n".join(lines)).state != UNKNOWN
            or not _names_company(job, result)):
        return None
    title = next((title for title in _titles(job, result) if same_title(title)), None)
    if title is None or _location_problem(job, result, title):
        return None
    return Listing(row["site"], row["tenant"], row["posting_id"], row["url"], row["title"], company, row["location"],
                   text, row["posted"], text_from=SOURCE)
