"""Parser for Lensa email alerts.

Lensa emails mix real job cards with header, image, and Markdown tracking-link
fragments. The validation helpers are conservative so wrapper text does not
become fake jobs in the UI.

The text reading below accepts the original sg3email click links. Mail sent
through Lensa's other click hosts (sg1/sg2email, email.mg2/mg3, email.lensa.com)
and the personalised "Company › Title" layout are read from the HTML part, where
one anchor encloses each whole card; that anchor's link is the card's own. Cards
are never paired with links by position, and the tracker links are never
retrieved (see src/enrichment/retrieval_policy.py).
"""

import re
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup


LENSA_CLICK_HOST = "sg3email.lensa.com"

LINK_PATTERN = re.compile(
    r"https://sg3email\.lensa\.com/ls/click\?[^\s)\]]+",
    re.IGNORECASE,
)

SALARY_PATTERN = re.compile(
    r"""
    \$[\d,.]+K?
    (?:\s*[-–]\s*\$[\d,.]+K?)?
    \s*/\s*
    (?:yr|year|hr|hour|month|week|day)
    \.?
    (?:\s*\(est\.\))?
    """,
    re.IGNORECASE | re.VERBOSE,
)

# Lensa's click-tracking hosts and the path each one uses for job cards.
CARD_TRACKERS = {
    "sg1email.lensa.com": "/ls/click",
    "sg2email.lensa.com": "/ls/click",
    "sg3email.lensa.com": "/ls/click",
    "email.mg2.lensa.com": "/c/",
    "email.mg3.lensa.com": "/c/",
    "email.lensa.com": "/f/a/",
}
CARD_LOCATION_PATTERN = re.compile(r"^[A-Za-z][A-Za-z .'()-]*(?:,\s*[A-Za-z][A-Za-z .'()-]*){0,2}$")
CARD_PLACE_PATTERN = re.compile(r"^[A-Za-z][A-Za-z .'-]*,\s*[A-Z]{2}$")
POSTED_PATTERN = re.compile(r"^Posted\s.+\sago$", re.IGNORECASE)

DATE_LINE_PATTERN = re.compile(
    r"^(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2},\s+\d{4}$",
    re.IGNORECASE,
)

IGNORED_LINES = {
    "---|---",
    "apply",
    "apply now",
    "change preferences",
    "manage alerts",
    "unsubscribe",
    "view job",
}

IGNORED_TITLES = {
    "hi there,",
    "hi there",
    "hello,",
    "hello",
}

INVALID_COMPANY_NAMES = {
    "›",
    ">",
    "|",
}


def clean_text(value: str | None) -> str:
    if not value:
        return ""

    return " ".join(value.replace("\xa0", " ").split()).strip()


def normalize_lines(text: str, html: str | None) -> list[str]:
    if text:
        raw_text = text
    elif html:
        soup = BeautifulSoup(html, "html.parser")
        raw_text = soup.get_text(separator="\n", strip=True)
    else:
        raw_text = ""

    return [
        clean_text(line.lstrip("* "))
        for line in raw_text.splitlines()
        if clean_text(line.lstrip("* "))
    ]


def is_lensa_click_url(value: str) -> bool:
    parsed = urlparse(value)

    return (
        parsed.scheme in {"http", "https"}
        and parsed.netloc.casefold() == LENSA_CLICK_HOST
        and parsed.path.startswith("/ls/click")
    )


def extract_job_links(
    text: str,
    html: str | None,
    links: list[str] | None,
) -> list[str]:
    job_links: list[str] = []
    seen: set[str] = set()

    if html:
        soup = BeautifulSoup(html, "html.parser")

        for anchor in soup.find_all("a", href=True):
            href = clean_text(anchor["href"])

            if not is_lensa_click_url(href):
                continue

            if href in seen:
                continue

            seen.add(href)
            job_links.append(href)

    for link in links or []:
        if not is_lensa_click_url(link):
            continue

        if link in seen:
            continue

        seen.add(link)
        job_links.append(link)

    for value in LINK_PATTERN.findall(text):
        if value in seen:
            continue

        seen.add(value)
        job_links.append(value)

    return job_links


def extract_company_before_separator(lines: list[str], index: int) -> str | None:
    for candidate in reversed(lines[max(0, index - 3) : index]):
        if "|" in candidate:
            company = clean_text(candidate.rsplit("|", maxsplit=1)[-1])
        else:
            company = clean_text(candidate)

        if not company or company.casefold() in IGNORED_LINES:
            continue

        if company in INVALID_COMPANY_NAMES:
            continue

        if DATE_LINE_PATTERN.fullmatch(company):
            continue

        if company.endswith((".webp)", ".png)", ".jpg)")):
            continue

        if company.startswith("["):
            continue

        return company

    return None


def is_valid_title(value: str) -> bool:
    title = clean_text(value)

    if not title:
        return False

    if title.casefold() in IGNORED_LINES | IGNORED_TITLES:
        return False

    if DATE_LINE_PATTERN.fullmatch(title):
        return False

    if title.startswith(("http://", "https://", "[", "](", "›")):
        return False

    return True


def has_job_details(
    salary_text: str | None,
    details: str | None,
) -> bool:
    if salary_text:
        return True

    details_text = clean_text(details).casefold()

    return any(
        marker in details_text
        for marker in ("remote", "full-time", "part-time", "contract")
    )


def extract_salary(value: str | None) -> str | None:
    match = SALARY_PATTERN.search(clean_text(value))

    if not match:
        return None

    return clean_text(match.group(0))


def extract_location(details: str | None) -> str | None:
    details_text = clean_text(details)

    if "remote" in details_text.casefold():
        return "Remote"

    return None


def find_following_link(
    lines: list[str],
    start_index: int,
    job_links: list[str],
    link_index: int,
) -> tuple[str | None, int]:
    # Prefer the tracking link that appears next to the parsed card text. Lensa
    # emails can include image/header links before the actual job links, so a
    # global link list alone can pair a job card with the wrong destination.
    for line in lines[start_index : start_index + 6]:
        match = LINK_PATTERN.search(line)

        if match:
            url = match.group(0)

            if "](" in line and ")" not in line[match.end() :]:
                continue

            if url in job_links:
                found_index = job_links.index(url)
                return (
                    url,
                    max(link_index, found_index + 1),
                )

            if not job_links:
                return url, link_index

    if link_index < len(job_links):
        return job_links[link_index], link_index + 1

    return None, link_index


def parse_lensa_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    lines = normalize_lines(text=text, html=html)
    job_links = extract_job_links(
        text=text,
        html=html,
        links=links,
    )
    jobs: list[dict[str, Any]] = []
    link_index = 0

    for index, line in enumerate(lines):
        if clean_text(line) != "---|---":
            continue

        company_name = extract_company_before_separator(lines, index)

        if not company_name:
            _unused_url, link_index = find_following_link(
                lines=lines,
                start_index=index + 1,
                job_links=job_links,
                link_index=link_index,
            )
            continue

        title_index = index + 1

        if title_index >= len(lines):
            continue

        title = clean_text(lines[title_index])

        if not is_valid_title(title):
            continue

        salary_text = None
        details = None

        if title_index + 1 < len(lines):
            salary_text = extract_salary(lines[title_index + 1])

        if title_index + 2 < len(lines):
            details = lines[title_index + 2]

        if not has_job_details(
            salary_text=salary_text,
            details=details,
        ):
            _unused_url, link_index = find_following_link(
                lines=lines,
                start_index=title_index + 1,
                job_links=job_links,
                link_index=link_index,
            )
            continue

        apply_url, link_index = find_following_link(
            lines=lines,
            start_index=title_index + 1,
            job_links=job_links,
            link_index=link_index,
        )

        if not apply_url:
            continue

        jobs.append(
            {
                "source": "lensa",
                "source_job_id": None,
                "title": title,
                "company_name": company_name,
                "location": extract_location(details),
                "salary_text": salary_text,
                "description": None,
                "apply_url": apply_url,
                "posted_age_text": None,
            }
        )

    if not jobs:
        return parse_card_anchors(html)

    return jobs


def is_lensa_card_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    host = (parsed.hostname or "").casefold()
    prefix = CARD_TRACKERS.get(host)
    if not prefix or parsed.scheme != "https" or parsed.netloc.casefold() != host:
        return False
    if prefix == "/ls/click":
        return parsed.path == prefix and bool(parsed.query)
    return parsed.path.startswith(prefix) and len(parsed.path) > len(prefix)


def is_company_name(value: str) -> bool:
    return bool(
        value
        and re.search(r"[A-Za-z0-9]", value)
        and value not in INVALID_COMPANY_NAMES
        and value.casefold() not in IGNORED_LINES
        and not DATE_LINE_PATTERN.fullmatch(value)
        and not extract_salary(value)
    )


def parse_card_parts(parts: list[str]) -> tuple[str, str, str | None, str | None] | None:
    """(company, title, salary, location) of one card anchor's text, or None.

    * digest card: company / title / [salary] / ["Posted … ago"] / details joined by "•"
    * personalised card: company / "›" / title / [salary] / [location]
    """
    if len(parts) >= 3 and parts[1] in {"›", ">"}:
        company, title, rest = parts[0], parts[2], parts[3:]
        salary = rest[0] if rest and extract_salary(rest[0]) else None
        rest = rest[1:] if salary else rest
        if len(rest) > 1:
            return None
        location = rest[0] if rest else None
        if location is not None and not CARD_LOCATION_PATTERN.fullmatch(location):
            return None
        details = location
    elif len(parts) >= 3:
        company, title, rest = parts[0], parts[1], parts[2:]
        salary = rest[0] if extract_salary(rest[0]) else None
        rest = rest[1:] if salary else rest
        if rest and POSTED_PATTERN.fullmatch(rest[0]):
            rest = rest[1:]
        tokens = [part for part in rest if part != "•"]
        if any(len(token) > 60 or extract_salary(token) for token in tokens):
            return None
        details = " • ".join(tokens)
        places = [token for token in tokens if CARD_PLACE_PATTERN.fullmatch(token)]
        if len(places) > 1:
            return None
        if places:
            location = places[0]
        else:
            location = "Remote" if any(token.casefold() == "remote" for token in tokens) else None
    else:
        return None
    if not is_company_name(company) or not is_valid_title(title) or title == company:
        return None
    if not has_job_details(salary_text=extract_salary(salary), details=details):
        return None
    return company, title, extract_salary(salary), location


def parse_card_anchors(html: str | None) -> list[dict[str, Any]]:
    """Cards that each sit inside one anchor carrying the card's own link.

    A link shown with two different cards identifies neither; both are dropped.
    """
    if not html:
        return []
    by_url: dict[str, list[dict[str, Any]]] = {}
    for anchor in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        href = clean_text(anchor["href"])
        if not is_lensa_card_url(href):
            continue
        parts = [part for part in (clean_text(value) for value in anchor.stripped_strings) if part]
        fields = parse_card_parts(parts)
        if not fields:
            continue
        company, title, salary, location = fields
        by_url.setdefault(href, []).append({
            "source": "lensa",
            "source_job_id": None,
            "title": title,
            "company_name": company,
            "location": location,
            "salary_text": salary,
            "description": None,
            "apply_url": href,
            "posted_age_text": None,
        })
    return [variants[0] for variants in by_url.values()
            if all(variant == variants[0] for variant in variants)]
