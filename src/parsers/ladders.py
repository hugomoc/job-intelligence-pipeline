"""Parser for Ladders job-alert emails."""

import re
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from bs4.element import Comment, Declaration, Doctype, ProcessingInstruction


SALARY_PATTERN = re.compile(
    r"""
    (?:
        \$[\d,.]+K?
        (?:\s*[-–]\s*\$[\d,.]+K?)?
        (?:\s*/\s*(?:hour|hr|year|yr|month|week|day))?
        |
        \$[\d,.]+K\+
    )
    """,
    re.IGNORECASE | re.VERBOSE,
)

LOCATION_PATTERN = re.compile(
    r"""
    ^
    (?:
        remote
        |
        united\ states
        |
        [A-Za-z0-9 .'/&()\-]+,\s*[A-Z]{2}
    )
    $
    """,
    re.IGNORECASE | re.VERBOSE,
)

IGNORED_LINES = {
    "apply",
    "apply now",
    "contact us",
    "get started",
    "privacy",
    "privacy policy",
    "terms",
    "terms & conditions",
    "unsubscribe",
    "upload resume",
    "view options",
}

IGNORED_LINK_TEXT = IGNORED_LINES | {
    "get 20% off",
    "ladders premium",
    "see your resume results now",
    "try ladders premium",
}

MINIMUM_TITLE_LETTERS = 3

# Card layouts whose fields sit on "|"-delimited lines. A card is bound to the
# link of the anchor that carries its title, never to a link by position.
ESTIMATED_SALARY_PATTERN = re.compile(r"\$[\d,.]+K?(?:\s*[-–]\s*\$[\d,.]+K?)?\*?")
NON_TEXT_STRINGS = (Comment, Declaration, Doctype, ProcessingInstruction)
NON_TEXT_PARENTS = {"head", "script", "style", "template", "title"}


def clean_text(value: str | None) -> str:
    if not value:
        return ""

    return " ".join(value.replace("\xa0", " ").split()).strip()


def normalize_lines(text: str, html: str | None) -> list[str]:
    if html:
        soup = BeautifulSoup(html, "html.parser")
        raw_text = soup.get_text(separator="\n", strip=True)
    else:
        raw_text = text

    return [
        clean_text(line.lstrip("* "))
        for line in raw_text.splitlines()
        if clean_text(line.lstrip("* "))
    ]


LADDERS_DOMAINS = ("ladders.com", "theladders.com", "ladders.co")


def is_ladders_url(value: str) -> bool:
    """A Ladders domain or a proper subdomain of one; lookalikes such as notladders.co are not."""
    try:
        parsed = urlparse(value)
        host = parsed.hostname or ""
    except ValueError:
        return False

    return (
        parsed.scheme in {"http", "https"}
        and parsed.netloc.casefold() == host
        and any(host == domain or host.endswith("." + domain) for domain in LADDERS_DOMAINS)
    )


def is_location(value: str) -> bool:
    return bool(LOCATION_PATTERN.fullmatch(clean_text(value)))


def is_salary(value: str) -> bool:
    return bool(SALARY_PATTERN.search(clean_text(value)))


def is_ignored_line(value: str) -> bool:
    normalized = clean_text(value).casefold()

    return (
        normalized in IGNORED_LINES
        or "resume review" in normalized
        or "premium" in normalized
        or "unsubscribe" in normalized
    )


def is_valid_title(value: str) -> bool:
    title = clean_text(value)
    normalized = title.casefold()

    if not title:
        return False

    if is_ignored_line(title):
        return False

    if is_location(title) or is_salary(title):
        return False

    if title.startswith(("http://", "https://")):
        return False

    if len(re.findall(r"[a-z]", normalized)) < MINIMUM_TITLE_LETTERS:
        return False

    if not re.search(r"[a-z0-9]", normalized):
        return False

    return True


def extract_job_links(
    html: str | None,
    links: list[str] | None,
) -> list[str]:
    job_links: list[str] = []
    seen: set[str] = set()

    if html:
        soup = BeautifulSoup(html, "html.parser")

        for anchor in soup.find_all("a", href=True):
            href = clean_text(anchor["href"])
            label = clean_text(
                anchor.get_text(" ", strip=True)
            ).casefold()

            if not is_ladders_url(href):
                continue

            if label in IGNORED_LINK_TEXT:
                continue

            if href in seen:
                continue

            seen.add(href)
            job_links.append(href)

    for link in links or []:
        if not is_ladders_url(link):
            continue

        if link in seen:
            continue

        seen.add(link)
        job_links.append(link)

    return job_links


def extract_salary(
    listing_lines: list[str],
    location_index: int,
) -> str | None:
    for candidate in listing_lines[
        location_index + 1 : location_index + 4
    ]:
        if is_salary(candidate):
            return clean_text(candidate)

    return None


def parse_listing_text(
    lines: list[str],
) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []

    for location_index, line in enumerate(lines):
        if not is_location(line):
            continue

        title_index = location_index - 1
        company_index = location_index - 2

        if title_index < 0 or company_index < 0:
            continue

        title = clean_text(lines[title_index])
        company_name = clean_text(lines[company_index])

        if (
            not is_valid_title(title)
            or not company_name
            or is_ignored_line(company_name)
            or is_location(company_name)
            or is_salary(company_name)
        ):
            continue

        jobs.append(
            {
                "source": "ladders",
                "source_job_id": None,
                "title": title,
                "company_name": company_name,
                "location": clean_text(line),
                "salary_text": extract_salary(
                    lines,
                    location_index,
                ),
                "description": None,
                "apply_url": None,
                "posted_age_text": None,
            }
        )

    return jobs


def anchored_lines(html: str) -> list[tuple[str, str | None, int | None]]:
    """Visible text lines with the href and identity of the anchor that contains each."""
    soup = BeautifulSoup(html, "html.parser")
    lines: list[tuple[str, str | None, int | None]] = []
    for node in soup.find_all(string=True):
        if isinstance(node, NON_TEXT_STRINGS) or any(
            parent.name in NON_TEXT_PARENTS for parent in node.parents
        ):
            continue
        anchor = node.find_parent("a", href=True)
        href = clean_text(anchor["href"]) if anchor else None
        for raw_line in str(node).splitlines():
            if line := clean_text(raw_line):
                lines.append((line, href, id(anchor) if anchor else None))
    return lines


def is_estimated_salary(value: str) -> bool:
    return bool(ESTIMATED_SALARY_PATTERN.fullmatch(value))


def is_company(value: str) -> bool:
    return bool(
        value
        and re.search(r"[A-Za-z]", value)
        and not is_ignored_line(value)
        and not is_location(value)
        and not is_salary(value)
    )


def split_fields(line: str) -> list[str]:
    return [clean_text(part) for part in line.split("|")]


def parse_card_fields(
    lines: list[tuple[str, str | None, int | None]],
    index: int,
) -> tuple[str, str, str | None, str | None, int] | None:
    """Returns (title, company, location, salary, line count) for a card starting at index.

    A metadata line (company, location or salary) that links somewhere other
    than the title anchor's posting belongs to another card, so the card is
    rejected. Unlinked metadata lines are fine.
    """
    fields = card_layout_fields(lines, index)
    if fields is None:
        return None
    title_href = lines[index][1]
    span = fields[-1]
    if any(href is not None and href != title_href for _, href, _ in lines[index + 1:index + span]):
        return None
    return fields


def card_layout_fields(
    lines: list[tuple[str, str | None, int | None]],
    index: int,
) -> tuple[str, str, str | None, str | None, int] | None:
    """(title, company, location, salary, line count) by layout, before the link check.

    Layouts (one line each, in order):
    * title / [salary*] / "| company | location"   ("… Is Hiring", "New Jobs Posted")
    * title [| location] / "| company" / ["| salary*"]   ("Work Remotely")
    * title / "company | location | salary*"   ("Recent Actions")
    """
    title_line, _, _ = lines[index]
    following = [text for text, _, _ in lines[index + 1:index + 4]]
    title_fields = split_fields(title_line)
    title, title_location = title_fields[0], None
    if len(title_fields) == 2 and is_location(title_fields[1]):
        title_location = title_fields[1]
    elif len(title_fields) != 1:
        return None
    if not is_valid_title(title):
        return None

    salary = None
    position = 0
    if following and is_estimated_salary(following[0]) and title_location is None:
        salary, position = following[0], 1
    if position >= len(following):
        return None
    detail = following[position]
    fields = split_fields(detail)

    if detail.startswith("|") and len(fields) == 3 and not fields[0]:
        company, location = fields[1], fields[2]
        if title_location is None and is_company(company) and is_location(location):
            return title, company, location, salary, position + 2
        return None

    if detail.startswith("|") and len(fields) == 2 and not fields[0] and salary is None:
        company = fields[1]
        if not is_company(company):
            return None
        rest = following[position + 1:position + 2]
        rest_fields = split_fields(rest[0]) if rest else []
        if (len(rest_fields) == 2 and not rest_fields[0]
                and is_estimated_salary(rest_fields[1])):
            salary = rest_fields[1]
        return title, company, title_location, salary, 3 if salary else 2

    if (not detail.startswith("|") and salary is None and title_location is None
            and len(fields) in {2, 3}):
        company, location = fields[0], fields[1]
        card_salary = fields[2] if len(fields) == 3 else None
        if (is_company(company) and is_location(location)
                and (card_salary is None or is_estimated_salary(card_salary))):
            return title, company, location, card_salary, 2
    return None


REMOTE_SECTION_HEADING = "Remote Jobs for You:"


def apply_remote_section_heading(
    lines: list[tuple[str, str | None, int | None]],
    cards: list[tuple[int, int, dict[str, Any]]],
) -> None:
    """Sets location "Remote" from the "Remote Jobs for You:" heading.

    Only when the structure ties the heading to every card: the heading occurs
    once, the first card starts on the next line, the cards follow one another
    with no other line between them, and no card names a location other than
    Remote. Otherwise locations are left as the cards give them.
    """
    headings = [index for index, (text, _, _) in enumerate(lines) if text == REMOTE_SECTION_HEADING]
    if len(headings) != 1 or not cards or cards[0][0] != headings[0] + 1:
        return
    for (start, span, _), (next_start, _, _) in zip(cards, cards[1:]):
        if start + span != next_start:
            return
    if any(job["location"] not in {None, "Remote"} for _, _, job in cards):
        return
    for _, _, job in cards:
        job["location"] = "Remote"


def parse_anchored_cards(html: str | None) -> list[dict[str, Any]]:
    """Cards whose title is the text of a Ladders job anchor.

    A card without its own anchor is skipped. Two different cards sharing
    one link are both dropped, because the link cannot identify either.
    """
    if not html:
        return []
    lines = anchored_lines(html)
    cards: list[tuple[int, int, dict[str, Any]]] = []
    for index, (text, href, anchor) in enumerate(lines):
        # Only the first line of an anchor can be a card title.
        if (not href or not is_ladders_url(href)
                or text.casefold() in IGNORED_LINK_TEXT
                or (index > 0 and lines[index - 1][2] == anchor)):
            continue
        fields = parse_card_fields(lines, index)
        if not fields:
            continue
        title, company, location, salary, span = fields
        cards.append((index, span, {
            "source": "ladders",
            "source_job_id": None,
            "title": title,
            "company_name": company,
            "location": location,
            "salary_text": salary,
            "description": None,
            "apply_url": href,
            "posted_age_text": None,
        }))
    apply_remote_section_heading(lines, cards)

    by_link: dict[str, list[dict[str, Any]]] = {}
    for _, _, job in cards:
        by_link.setdefault(job["apply_url"], []).append(job)
    jobs = []
    for href, variants in by_link.items():
        if all(variant == variants[0] for variant in variants):
            jobs.append(variants[0])
    return jobs


def parse_ladders_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    lines = normalize_lines(text=text, html=html)
    jobs = parse_listing_text(lines)

    if not jobs:
        return parse_anchored_cards(html)

    job_links = extract_job_links(
        html=html,
        links=links,
    )

    if len(job_links) < len(jobs):
        return []

    for job, job_url in zip(jobs, job_links):
        job["apply_url"] = job_url

    return jobs
