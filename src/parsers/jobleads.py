"""Parser for JobLeads job-alert emails (multi-job digest and single-job layouts).

Evidenced layout (authentic sanitized fixtures in tests/fixtures/jobleads/):
each job card is its own table holding header strings (title, then the
advertised company), "•" detail rows ("location | work arrangement",
"salary | employment type", benefits) and one "View job" link to a
source-specific posting ``https://www.jobleads.com/<cc>/job/<slug>--<hex id>``.

Fields are bound per card: a card is the nearest table enclosing its posting
link, which must hold header text before its "•" rows and no other posting.
If any validated posting in the email cannot be bound, the email yields
nothing and stays unmarked. Missing values stay unknown (empty company,
``None`` location). Résumé-review, profile and marketing emails have no
posting links and yield nothing.

The single-job email ("Fresh match", "Today's top job match", "Top pick today")
has one posting, and its link encloses the whole card: title, "• company",
"• place | work arrangement", "• employment type | salary" and the button. It is
read only in that exact form, and only when the link's address names the title.
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from bs4 import BeautifulSoup, Comment, Tag

# /<country>/job/<role>--<place>--<hex native id>; the ID is the final "--" segment.
POSTING_PATH = re.compile(r"/[a-z]{2}/job/[a-z0-9-]+--([0-9a-f]{8,})/?", re.IGNORECASE)
BULLET = "•"
SINGLE_JOB_ACTION = "view full details and apply"
CALL_TO_ACTION = "view job"   # the only link text inside an evidenced digest card
WORK_ARRANGEMENT = re.compile(r"(remote|hybrid|on-?site|in[- ]office)", re.IGNORECASE)
SALARY = re.compile(r"(?:[A-Z]{3}|[$€£])\s?[\d.,]+(?:\s*[kK])?(?:\s*-\s*[\d.,]+(?:\s*[kK])?)?.*")
EMPLOYMENT_TYPE = re.compile(r"(full|part)[- ]time|contract|temporary|internship|freelance|permanent",
                             re.IGNORECASE)
# A company block that only names a job category ("Jobs", "Remote Jobs") is not an employer.
GENERIC_COMPANY = re.compile(r"(?:(?:remote|hybrid|on-?site)\s+)?jobs?", re.IGNORECASE)


def canonical_posting(href: str) -> tuple[str, str] | None:
    """(canonical URL without query/fragment, native ID) for a validated posting link."""
    try:
        parts = urlsplit(href.strip())
    except ValueError:
        return None
    host = (parts.hostname or "").casefold()
    if parts.scheme not in ("http", "https") or not (host == "jobleads.com" or host.endswith(".jobleads.com")):
        return None
    match = POSTING_PATH.fullmatch(parts.path or "")
    if not match:
        return None
    path = parts.path.rstrip("/")
    return urlunsplit(("https", host, path, "", "")), match.group(1).casefold()


def clean(value: str) -> str:
    return " ".join(value.replace("\xa0", " ").split())


def card_strings(container) -> list[str]:
    """Visible strings of a card, excluding link texts ("View job")."""
    values = []
    for string in container.find_all(string=True):
        if (isinstance(string, Comment) or string.find_parent("a") is not None
                or string.parent.name in ("style", "script")):
            continue
        text = clean(str(string))
        if text:
            values.append(text)
    return values


def marked_header(container) -> tuple[str, str] | None:
    """Use the current template's row markers without treating them as field text."""
    fields: dict[str, str] = {}
    for node in container.find_all(string=lambda value: isinstance(value, Comment)):
        label = clean(str(node)).casefold()
        if label not in {"job title", "company name"}:
            continue
        if label in fields:
            return "", ""
        fields[label] = ""
        for sibling in node.next_siblings:
            if isinstance(sibling, Comment):
                break
            if isinstance(sibling, Tag):
                if sibling.name == "tr":
                    fields[label] = clean(" ".join(card_strings(sibling)))
                break
    return (fields.get("job title", ""), fields.get("company name", "")) if fields else None


def card_container(anchor, key: str):
    """The posting's own card: its nearest enclosing table, if that table has the digest card structure.

    The search never widens beyond that table, so a card lacking a title or detail rows is
    rejected instead of borrowing a neighbouring card's fields.
    """
    table = anchor.find_parent("table")
    if table is None:
        return None
    keys = {posting[0] for a in table.find_all("a", href=True) if (posting := canonical_posting(a["href"]))}
    if keys != {key}:
        return None
    strings = card_strings(table)
    if BULLET not in strings or strings.index(BULLET) == 0:
        return None
    # Digest cards link only through the "View job" button. Visible card text inside links
    # (the unsupported single top-pick shows its employer in a link) would be dropped from
    # the fields, so such a card is not bound.
    if any(clean(a.get_text(" ")).casefold() != CALL_TO_ACTION for a in table.find_all("a")):
        return None
    return table


def parse_card(container, url: str, native_id: str) -> dict[str, Any] | None:
    strings = card_strings(container)
    header = strings[:strings.index(BULLET)]
    rows: list[list[str]] = []
    for value in strings[strings.index(BULLET):]:
        if value == BULLET:
            rows.append([])
        elif rows:
            rows[-1].extend(clean(part) for part in value.split("|") if clean(part))
    marked = marked_header(container)
    if marked is None:
        title = header[0] if header else ""
        company = header[1] if len(header) == 2 else ""
    else:
        title, company = marked
    if not title:
        return None
    if GENERIC_COMPANY.fullmatch(company):
        company = ""

    locations, work_arrangement, salary = [], None, None
    for index, row in enumerate(rows):
        for segment in row:
            if WORK_ARRANGEMENT.fullmatch(segment):
                work_arrangement = work_arrangement or segment
            elif SALARY.fullmatch(segment):
                salary = salary or segment
            elif EMPLOYMENT_TYPE.fullmatch(segment):
                continue
            elif index == 0:
                locations.append(segment)   # only the first detail row carries places
    location = "; ".join(locations) or None
    if location and work_arrangement:
        location = f"{location} ({work_arrangement})"
    elif work_arrangement:
        location = work_arrangement

    return {
        "source": "jobleads",
        "source_job_id": native_id,
        "title": title,
        "company_name": company,
        "location": location,
        "salary_text": salary,
        "description": None,
        "apply_url": url,
        "posted_age_text": None,
    }


def parse_single_job(soup, url: str, native_id: str) -> dict[str, Any] | None:
    anchors = [anchor for anchor in soup.find_all("a", href=True)
               if (posting := canonical_posting(anchor["href"])) and posting[0] == url]
    if len(anchors) != 1:
        return None
    values = [text for string in anchors[0].find_all(string=True)
              if not isinstance(string, Comment) and string.parent.name not in ("style", "script")
              and (text := clean(str(string)))]
    if len(values) != 5 or values[-1].casefold() != SINGLE_JOB_ACTION or values[0].startswith(BULLET):
        return None
    title, rows = values[0], values[1:4]
    if not all(row.startswith(BULLET) for row in rows):
        return None
    company, place, terms = (row.removeprefix(BULLET).strip() for row in rows)
    location, separator, arrangement = (part.strip() for part in place.rpartition("|"))
    employment, _, salary = (part.strip() for part in terms.partition("|"))
    if (not company or "|" in company or not separator or not location or not WORK_ARRANGEMENT.fullmatch(arrangement)
            or not EMPLOYMENT_TYPE.fullmatch(employment) or (salary and not SALARY.fullmatch(salary))
            or any(pattern.fullmatch(company) for pattern in (GENERIC_COMPANY, WORK_ARRANGEMENT, SALARY, EMPLOYMENT_TYPE))):
        return None
    named = urlsplit(url).path.split("/job/")[1].split("--")[0]
    if re.sub(r"[^a-z0-9]", "", title.casefold()) != named.casefold().replace("-", ""):
        return None
    return {
        "source": "jobleads",
        "source_job_id": native_id,
        "title": title,
        "company_name": company,
        "location": f"{location} ({arrangement})",
        "salary_text": salary or None,
        "description": None,
        "apply_url": url,
        "posted_age_text": None,
    }


def parse_jobleads_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Parse JobLeads digest cards from the HTML part.

    The plain-text alternative omits the advertised employer, so it is not used
    to create jobs. Emails without validated posting links (résumé review,
    profile, marketing), or with a validated posting that cannot be bound to its
    own card, return an empty list.
    """
    if not html:
        return []
    soup = BeautifulSoup(html, "html.parser")
    postings: set[str] = set()
    jobs: dict[str, dict[str, Any]] = {}
    for anchor in soup.find_all("a", href=True):
        posting = canonical_posting(anchor["href"])
        if posting is None:
            continue
        url, native_id = posting
        postings.add(url)
        if url in jobs:
            continue
        container = card_container(anchor, url)
        job = parse_card(container, url, native_id) if container is not None else None
        if job is not None:
            jobs[url] = job
    # A validated posting that no link could bind means the email is not fully understood:
    # return nothing, so it stays unmarked and eligible for a later parser.
    if len(postings) == 1 and not jobs:
        url = next(iter(postings))
        job = parse_single_job(soup, url, canonical_posting(url)[1])
        return [job] if job else []
    if postings != set(jobs):
        return []
    return list(jobs.values())
