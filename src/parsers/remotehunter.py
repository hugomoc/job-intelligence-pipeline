"""Parser for RemoteHunter job-alert emails.

Two card layouts are supported. Older digests end each card with
"Optimize For This Role". The "Latest Remote Job Matches" digest ends each card
with "Apply Now →"; there the card is read from the plain-text part, where the
title line and the "Apply Now →" line carry the same apply-with-ai URL. That
shared URL binds the card to its own posting; the HTML links are opaque
trackers and are never used. A card without a location is not emitted.

Newer "Latest Remote Job Matches" emails also show sponsored cards ("View Job →")
and "Auto Apply" cards ("Apply for me →"), bound in the same way. An "Auto Apply"
card is saved with the posting's own page, never with the address that starts an
application.
"""

import re
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup


APPLY_PATH_PATTERN = re.compile(
    r"/apply-with-ai/(?P<job_id>[0-9a-f-]{36})",
    re.IGNORECASE,
)

APPLY_URL_PATTERN = re.compile(
    r"https://www\.remotehunter\.com/apply-with-ai/[^\s)]+",
    re.IGNORECASE,
)

SALARY_PATTERN = re.compile(
    r"""
    ^
    (?:
        \$[\d,.]+k?
        (?:\s*[-–]\s*\$[\d,.]+k?)?
        (?:\s*/\s*(?:hour|hr|year|yr|month|week|day))?
        |
        \$/yr
    )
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
        remote,\s*[A-Z]{2}
        |
        united\ states
        |
        [A-Z]{2},\s*US
        |
        [A-Za-z .'-]+,\s*[A-Z]{2},\s*US
        |
        US
        |
        London,\s*United\ Kingdom
        |
        Spain
    )
    $
    """,
    re.IGNORECASE | re.VERBOSE,
)

APPLY_NOW_PREFIX = "Apply Now →"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
# The button of each kind of card, and the only address it may have.
CARD_LINKS = {
    APPLY_NOW_PREFIX: re.compile(rf"/apply-with-ai/({UUID})", re.IGNORECASE),
    "Apply for me →": re.compile(rf"/apply-with-ai/({UUID})/auto-apply", re.IGNORECASE),
    "View Job →": re.compile(rf"/sponsored-job/({UUID})", re.IGNORECASE),
}
CARD_HOSTS = {"remotehunter.com", "www.remotehunter.com"}
LINE_URL_PATTERN = re.compile(r"\(\s*(https?://[^\s)]+)\s*\)$")
SPONSORED_PLACE_PATTERN = re.compile(r"[A-Za-z .'-]+, [A-Z]{2}|Remote|United States")
WRAPPED_URL_PATTERN = re.compile(r"^\(\s*https?://\S+\s*\)$")
ARRANGEMENTS = {"remote", "hybrid", "on-site", "onsite"}
COMPACT_DETAIL_PATTERN = re.compile(
    r"^(?P<arrangement>Remote|Hybrid|On-site|Onsite)\s+(?:(?P<salary>\$\S+)\s+)?(?P<location>.+)$",
    re.IGNORECASE,
)
CARD_LOCATION_PATTERN = re.compile(r"^(?:[A-Za-z .'-]+,\s*)?(?:[A-Z]{2},\s*)?US$|^United States$")

SECTION_MARKERS = {
    "best match",
    "your next roles to explore",
    "your new job matches are below",
    "roles you can target right now",
}

IGNORED_DESCRIPTION_LINES = {
    "attach resume/cv",
    "description",
    "email...",
    "full name",
    "on-site",
    "remote",
    "resume/cv",
    "submit your application",
    "✱",
}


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


def is_remotehunter_apply_url(value: str) -> bool:
    parsed = urlparse(value)

    return (
        parsed.scheme in {"http", "https"}
        and parsed.netloc.casefold().endswith(
            "remotehunter.com"
        )
        and bool(APPLY_PATH_PATTERN.search(parsed.path))
    )


def extract_source_job_id(url: str) -> str | None:
    match = APPLY_PATH_PATTERN.search(
        urlparse(url).path
    )

    if not match:
        return None

    return match.group("job_id")


def extract_apply_links(
    text: str,
    html: str | None,
    links: list[str] | None,
) -> list[str]:
    apply_links: list[str] = []
    seen: set[str] = set()

    for value in APPLY_URL_PATTERN.findall(text):
        if value not in seen:
            seen.add(value)
            apply_links.append(value)

    if html:
        soup = BeautifulSoup(html, "html.parser")

        for anchor in soup.find_all("a", href=True):
            href = clean_text(anchor["href"])

            if not is_remotehunter_apply_url(href):
                continue

            if href in seen:
                continue

            seen.add(href)
            apply_links.append(href)

    for link in links or []:
        if not is_remotehunter_apply_url(link):
            continue

        if link in seen:
            continue

        seen.add(link)
        apply_links.append(link)

    return apply_links


def marker_line_to_url(line: str) -> str | None:
    match = APPLY_URL_PATTERN.search(line)

    if not match:
        return None

    return match.group(0)


def marker_line_to_location(line: str) -> str | None:
    prefix = line.split(
        "Optimize For This Role",
        maxsplit=1,
    )[0]
    prefix = clean_text(prefix.replace("→", ""))

    if not prefix:
        return None

    return prefix


def is_salary(value: str) -> bool:
    return bool(SALARY_PATTERN.fullmatch(clean_text(value)))


def is_location(value: str) -> bool:
    return bool(LOCATION_PATTERN.fullmatch(clean_text(value)))


def prepare_segment(lines: list[str]) -> list[str]:
    normalized = [clean_text(line) for line in lines if clean_text(line)]

    for index in range(len(normalized) - 1, -1, -1):
        if normalized[index].casefold() in SECTION_MARKERS:
            normalized = normalized[index + 1 :]
            break

    while normalized and normalized[0].casefold() in SECTION_MARKERS:
        normalized = normalized[1:]

    return normalized


def extract_location(
    segment: list[str],
    marker_line: str,
) -> str | None:
    marker_location = marker_line_to_location(marker_line)

    if marker_location and marker_location.casefold() != "us":
        return marker_location

    if marker_location:
        for line in reversed(segment):
            if clean_text(line).casefold() in {
                "united states",
                "remote, us",
            }:
                return line

        return marker_location

    for line in reversed(segment):
        if is_salary(line):
            continue

        if line.casefold() in {"on-site", "remote"}:
            continue

        if is_location(line):
            return line

    return marker_location


def extract_salary(
    segment: list[str],
) -> str | None:
    for line in reversed(segment):
        if is_salary(line):
            return line

    return None


def extract_description(
    segment: list[str],
    title: str,
    company_name: str,
) -> str | None:
    description_lines: list[str] = []
    seen: set[str] = set()

    for line in segment[2:]:
        normalized = line.casefold()

        if (
            line == title
            or line == company_name
            or normalized in IGNORED_DESCRIPTION_LINES
            or is_salary(line)
            or is_location(line)
            or normalized.startswith("product ")
        ):
            continue

        if len(line) < 25:
            continue

        if normalized in seen:
            continue

        seen.add(normalized)
        description_lines.append(line)

    if not description_lines:
        return None

    return "\n\n".join(description_lines)


def parse_job_segment(
    segment_lines: list[str],
    marker_line: str,
    fallback_url: str | None,
) -> dict[str, Any] | None:
    segment = prepare_segment(segment_lines)

    if len(segment) < 2:
        return None

    apply_url = marker_line_to_url(marker_line) or fallback_url

    if not apply_url:
        return None

    company_name = segment[0]
    title = segment[1]
    location = extract_location(
        segment=segment,
        marker_line=marker_line,
    )

    if not company_name or not title or not location:
        return None

    return {
        "source": "remotehunter",
        "source_job_id": extract_source_job_id(apply_url),
        "title": title,
        "company_name": company_name,
        "location": location,
        "salary_text": extract_salary(segment),
        "description": extract_description(
            segment=segment,
            title=title,
            company_name=company_name,
        ),
        "apply_url": apply_url,
        "posted_age_text": None,
    }


def parse_remotehunter_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    lines = normalize_lines(text=text, html=html)
    apply_links = extract_apply_links(
        text=text,
        html=html,
        links=links,
    )
    link_index = 0
    jobs: list[dict[str, Any]] = []
    segment_start = 0

    for index, line in enumerate(lines):
        if "Optimize For This Role" not in line:
            continue

        fallback_url = None

        if link_index < len(apply_links):
            fallback_url = apply_links[link_index]
            link_index += 1

        job = parse_job_segment(
            segment_lines=lines[segment_start:index],
            marker_line=line,
            fallback_url=fallback_url,
        )

        if job:
            jobs.append(job)

        segment_start = index + 1

    if not jobs:
        return parse_apply_now_cards(text) or parse_match_cards(text)

    return jobs


def joined_text_lines(text: str) -> list[str]:
    """Plain-text lines with a wrapped "( URL )" line joined to the line it ends."""
    lines: list[str] = []
    for raw_line in (text or "").splitlines():
        line = clean_text(raw_line)
        if not line:
            continue
        if WRAPPED_URL_PATTERN.fullmatch(line) and lines:
            lines[-1] = f"{lines[-1]} {line}"
        else:
            lines.append(line)
    return lines


def strip_url(line: str) -> str:
    return clean_text(re.sub(r"\(\s*https?://\S+\s*\)", "", line))


def card_details(lines: list[str]) -> tuple[str | None, str | None] | None:
    """(salary, location) from the lines between a card's title and "Apply Now →"."""
    if len(lines) == 1:
        compact = COMPACT_DETAIL_PATTERN.fullmatch(lines[0])
        if not compact:
            return None
        salary, location = compact.group("salary"), compact.group("location")
    elif len(lines) in {2, 3} and lines[0].casefold() in ARRANGEMENTS:
        salary = lines[1] if len(lines) == 3 else None
        location = lines[-1]
    else:
        return None
    if salary is not None and not is_salary(salary):
        return None
    if not CARD_LOCATION_PATTERN.fullmatch(location):
        return None
    return salary, location


def parse_apply_now_cards(text: str) -> list[dict[str, Any]]:
    lines = joined_text_lines(text)
    by_id: dict[str, list[dict[str, Any]]] = {}
    card_start = 0
    for index, line in enumerate(lines):
        if not line.startswith(APPLY_NOW_PREFIX):
            continue
        start, card_start = card_start, index + 1
        apply_url = marker_line_to_url(line)
        if not apply_url or not is_remotehunter_apply_url(apply_url):
            continue
        titles = [
            position for position in range(start + 1, index)
            if marker_line_to_url(lines[position]) == apply_url
            and strip_url(lines[position]).casefold() != "best match"
        ]
        if len(titles) != 1:
            continue
        title_index = titles[0]
        title = strip_url(lines[title_index])
        company_name = lines[title_index - 1]
        details = card_details(lines[title_index + 1:index])
        if (not title or not details or marker_line_to_url(company_name)
                or company_name.casefold() in SECTION_MARKERS):
            continue
        salary, location = details
        job_id = extract_source_job_id(apply_url)
        by_id.setdefault(job_id or apply_url, []).append({
            "source": "remotehunter",
            "source_job_id": job_id,
            "title": title,
            "company_name": company_name,
            "location": location,
            "salary_text": salary,
            "description": None,
            "apply_url": apply_url,
            "posted_age_text": None,
        })
    # A posting ID shown with two different cards identifies neither.
    return [variants[0] for variants in by_id.values()
            if all(variant == variants[0] for variant in variants)]


def line_url(line: str) -> str | None:
    match = LINE_URL_PATTERN.search(line)
    return match[1] if match else None


def parse_match_cards(text: str) -> list[dict[str, Any]]:
    """Company, title with its link, details, and a button with the same link."""
    lines = joined_text_lines(text)
    by_id: dict[str, list[dict[str, Any]]] = {}
    for index in range(3, len(lines)):
        action = strip_url(lines[index])
        if action not in CARD_LINKS:
            continue
        company_name, title_line, details = lines[index - 3:index]
        url = line_url(lines[index])
        parsed = urlparse(url or "")
        posting = CARD_LINKS[action].fullmatch(parsed.path)
        title = strip_url(title_line)
        if (not posting or parsed.scheme != "https" or parsed.netloc.casefold() not in CARD_HOSTS
                or line_url(title_line) != url or not title or line_url(company_name) or line_url(details)
                or company_name.casefold() in SECTION_MARKERS):
            continue
        if SPONSORED_PLACE_PATTERN.fullmatch(details):
            salary, location = None, details
        elif not (fields := card_details([details])):
            continue
        else:
            salary, location = fields
        by_id.setdefault(posting[1], []).append({
            "source": "remotehunter",
            "source_job_id": posting[1],
            "title": title,
            "company_name": company_name,
            "location": location,
            "salary_text": salary,
            "description": None,
            "apply_url": parsed._replace(path=parsed.path.removesuffix("/auto-apply")).geturl(),
            "posted_age_text": None,
        })
    return [variants[0] for variants in by_id.values()
            if all(variant == variants[0] for variant in variants)]
