"""Parser for Glassdoor job-alert emails.

Glassdoor sends several layouts, including digest emails and single-job
messages. Every record is bound to its link by card-level identity: the anchor
that encloses the card carries the card's own jobListingId. Text cards are never
paired with links by position, even when the counts agree, because a title such
as "Lead Data QA Engineer, AI" reads as a location and shifts every later card.
A card that cannot be bound is skipped; an email with listed jobs but no bound
card fails loudly.
"""

import re
import unicodedata
from typing import Any
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup


RATING_PATTERN = re.compile(
    r"^\d(?:\.\d)?\s*★$"
)

SALARY_PATTERN = re.compile(
    r"""
    ^
    (?:(?:up\ to|from)\s+)?
    \$[\d,.]+K?
    (?:\s*-\s*\$[\d,.]+K?)?
    (?:\s+(?:an?\s+|per\s+)?(?:hour|day|week|month|year))?
    (?:\s+\((?:Employer|Glassdoor)\s+est\.\))?
    $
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

MATCH_PERCENT_PATTERN = re.compile(
    r"^\d{1,3}%$"
)

# Trailing parts of a job-card anchor after its location. A card with any other
# trailing part is not recognised and is skipped.
CARD_BADGES = {
    "easy apply",
    "best place to work",
    "best-led company",
}
CARD_AGE_PATTERN = re.compile(r"^(?:[1-9][0-9]?[hd]|30d\+|just posted)$", re.IGNORECASE)
GLASSDOOR_HOSTS = {"glassdoor.com", "www.glassdoor.com"}

IGNORED_COMPANY_LINES = {
    "easy apply",
    "just posted",
    "best place to work",
    "employer est.",
}


def clean_line(value: str) -> str:
    # Remove invisible formatting characters included in some
    # Glassdoor emails.
    without_formatting = "".join(
        character
        for character in value
        if unicodedata.category(character) != "Cf"
    )

    return " ".join(
        without_formatting.replace("\xa0", " ").split()
    ).strip()


def normalize_lines(text: str) -> list[str]:
    lines: list[str] = []

    for raw_line in text.splitlines():
        line = clean_line(raw_line)

        if line:
            lines.append(line)

    return lines


def is_rating(value: str) -> bool:
    return bool(RATING_PATTERN.fullmatch(value))


def is_salary(value: str) -> bool:
    normalized = clean_line(value).replace("–", "-")

    if bool(SALARY_PATTERN.fullmatch(normalized)):
        return True

    return (
        "$" in normalized
        and bool(re.search(r"\d", normalized))
        and bool(
            re.search(
                r"\b(?:yr|year|hour|month|week|day)\b",
                normalized,
                re.IGNORECASE,
            )
        )
    )


def is_location(value: str) -> bool:
    return bool(LOCATION_PATTERN.fullmatch(value))


def extract_source_job_id(url: str) -> str | None:
    query_parameters = parse_qs(
        urlparse(url).query
    )

    job_ids = query_parameters.get("jobListingId")

    if not job_ids:
        return None

    return job_ids[0]


def find_listing_range(
    lines: list[str],
) -> tuple[int, int]:
    start_index = None
    end_index = None

    for index, line in enumerate(lines):
        if line.lower().startswith("your job listings for"):
            # The next two lines contain the saved-search title
            # and saved-search location, not an actual job.
            start_index = index + 3
            break

    if start_index is None:
        raise ValueError(
            "Glassdoor listing section was not found."
        )

    for index in range(start_index, len(lines)):
        if lines[index].lower() == "see more jobs":
            end_index = index
            break

    if end_index is None:
        raise ValueError(
            "Glassdoor listing section ending was not found."
        )

    return start_index, end_index


def parse_listing_text(
    listing_lines: list[str],
) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []

    for location_index, line in enumerate(listing_lines):
        if not is_location(line):
            continue

        title_index = location_index - 1

        if title_index < 0:
            continue

        title = listing_lines[title_index]

        company_index = title_index - 1

        if (
            company_index >= 0
            and is_rating(listing_lines[company_index])
        ):
            company_index -= 1

        if company_index < 0:
            continue

        company_name = listing_lines[company_index]

        if company_name.casefold() in IGNORED_COMPANY_LINES:
            continue

        salary_text = None
        salary_index = location_index + 1

        if (
            salary_index < len(listing_lines)
            and is_salary(listing_lines[salary_index])
        ):
            salary_text = listing_lines[salary_index]

        jobs.append(
            {
                "source": "glassdoor",
                "source_job_id": None,
                "title": title,
                "company_name": company_name,
                "location": line,
                "salary_text": salary_text,
                "description": None,
                "apply_url": None,
            }
        )

    return jobs


def parse_super_match_text(
    lines: list[str],
) -> list[dict[str, Any]]:
    """
    Parses Glassdoor's "New roles to put on your radar"
    template, which exposes one featured job plus a
    "Review N new matches" CTA.
    """
    percent_index = None

    for index, line in enumerate(lines):
        if MATCH_PERCENT_PATTERN.fullmatch(line):
            percent_index = index
            break

    if percent_index is None:
        return []

    detail_lines = lines[:percent_index]

    if not detail_lines:
        return []

    salary_text = None

    if is_salary(detail_lines[-1]):
        salary_text = detail_lines[-1]
        detail_lines = detail_lines[:-1]

    if len(detail_lines) < 3:
        return []

    location = detail_lines[-1]

    if not is_location(location):
        return []

    title = detail_lines[-2]
    company_name = detail_lines[-3]
    description = None

    if len(detail_lines) >= 4:
        description = detail_lines[-4]

    return [
        {
            "source": "glassdoor",
            "source_job_id": None,
            "title": title,
            "company_name": company_name,
            "location": location,
            "salary_text": salary_text,
            "description": description,
            "apply_url": None,
        }
    ]


def card_listing_id(href: str) -> str | None:
    try:
        parsed = urlparse(href)
    except ValueError:
        return None
    job_ids = parse_qs(parsed.query).get("jobListingId", [])
    if (
        parsed.scheme != "https"
        or parsed.netloc.lower() not in GLASSDOOR_HOSTS
        or len(job_ids) != 1
        or not job_ids[0].isdigit()
    ):
        return None
    return job_ids[0]


def is_card_tail(value: str) -> bool:
    return (
        value.casefold() in CARD_BADGES
        or bool(CARD_AGE_PATTERN.fullmatch(value))
    )


def parse_card_anchor(parts: list[str]) -> tuple[str, str, str, str | None] | None:
    """Reads "company | [rating] | title | location | [salary] | [badges/age]"."""
    if len(parts) < 3:
        return None
    company, index = parts[0], 1
    if is_rating(parts[index]):
        index += 1
    if index + 1 >= len(parts):
        return None
    title, location, tail = parts[index], parts[index + 1], parts[index + 2:]
    salary_text = None
    if tail and is_salary(tail[0]):
        salary_text, tail = tail[0], tail[1:]
    for value in (company, title, location):
        if (
            not re.search(r"[A-Za-z]", value)
            or is_rating(value)
            or is_salary(value)
            or is_card_tail(value)
            or value.casefold() in IGNORED_COMPANY_LINES
        ):
            return None
    if not all(is_card_tail(value) for value in tail):
        return None
    return company, title, location, salary_text


def parse_card_anchors(html: str | None) -> list[dict[str, Any]]:
    """Job cards that each carry their own jobListingId link.

    Each card is one anchor whose text holds the whole card, so the link is
    bound to the card it encloses rather than by position. Unrecognised
    cards are skipped; a jobListingId shown with two different cards
    identifies neither and both are dropped.
    """
    if not html:
        return []
    cards: dict[str, list[dict[str, Any]]] = {}
    for anchor in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        href = anchor["href"].strip().rstrip(".,);]")
        job_id = card_listing_id(href)
        parts = [part for part in (clean_line(value) for value in anchor.stripped_strings) if part]
        if not job_id or not parts or not (fields := parse_card_anchor(parts)):
            continue
        company, title, location, salary_text = fields
        cards.setdefault(job_id, []).append({
            "source": "glassdoor",
            "source_job_id": job_id,
            "title": title,
            "company_name": company,
            "location": location,
            "salary_text": salary_text,
            "description": None,
            "apply_url": href,
        })
    jobs = []
    for variants in cards.values():
        observed = {tuple((key, job[key]) for key in ("title", "company_name", "location", "salary_text"))
                    for job in variants}
        if len(observed) == 1:
            jobs.append(variants[0])
    return jobs


def bind_featured_card(
    job: dict[str, Any],
    html: str | None,
) -> dict[str, Any] | None:
    """Binds the featured super-match job to the one anchor enclosing it.

    The anchor must carry a valid jobListingId and enclose both the featured
    company and title. No anchor, or anchors with different IDs, leave the job
    unbound.
    """
    if not html:
        return None
    hrefs: dict[str, str] = {}
    for anchor in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        href = anchor["href"].strip().rstrip(".,);]")
        job_id = card_listing_id(href)
        parts = {clean_line(value) for value in anchor.stripped_strings}
        if job_id and job["company_name"] in parts and job["title"] in parts:
            hrefs.setdefault(job_id, href)
    if len(hrefs) != 1:
        return None
    (job_id, href), = hrefs.items()
    return dict(job, source_job_id=job_id, apply_url=href)


def parse_glassdoor_email(
    text: str,
    links: list[str],
    html: str | None = None,
) -> list[dict[str, Any]]:
    """Glassdoor jobs, each bound to the jobListingId link of its own card.

    ``links`` is accepted for the common parser signature but never paired
    with text cards: Glassdoor mail is HTML-only, and the card anchors in
    ``html`` are the only source of job-to-link identity.
    """
    if card_jobs := parse_card_anchors(html):
        return card_jobs

    lines = normalize_lines(text)

    try:
        start_index, end_index = find_listing_range(lines)
    except ValueError:
        featured = parse_super_match_text(lines)
        if not featured:
            raise
        if bound := bind_featured_card(featured[0], html):
            return [bound]
        raise ValueError(
            "Glassdoor featured job could not be bound to its own link."
        )

    listed = parse_listing_text(lines[start_index:end_index])
    if listed:
        raise ValueError(
            "Glassdoor parser could not bind any of the "
            f"{len(listed)} listed jobs to its own link."
        )
    return []
