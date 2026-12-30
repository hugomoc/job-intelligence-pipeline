"""Parser for Built In job-alert emails."""

import re
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup, Tag


BUILTIN_JOB_HOST_PATTERN = re.compile(
    r"(?:^|\.)builtin\.com$",
    re.IGNORECASE,
)

BUILTIN_TRACKING_HOST_PATTERN = re.compile(
    r"\.awstrack\.me$",
    re.IGNORECASE,
)

SALARY_PATTERN = re.compile(
    r"^\$[\d,]+(?:\s*[-–]\s*\$[\d,]+)?$",
    re.IGNORECASE,
)

LOCATION_MARKERS = {
    "remote",
    "hybrid",
    "in office",
}

FOOTER_LINES = {
    "get more recommendations",
    "share your feedback",
    "update email frequency",
    "unsubscribe",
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
        clean_text(line)
        for line in raw_text.splitlines()
        if clean_text(line)
    ]


def is_builtin_job_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
    except ValueError:
        return False

    if parsed.scheme not in {"http", "https"}:
        return False

    if BUILTIN_JOB_HOST_PATTERN.search(parsed.netloc):
        return parsed.path.startswith("/job/")

    if BUILTIN_TRACKING_HOST_PATTERN.search(parsed.netloc):
        return "%2Fjob%2F" in value or "/job/" in value

    return False


def extract_job_links(
    html: str | None,
    links: list[str] | None,
) -> list[str]:
    job_links: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        href = clean_text(value)

        if not is_builtin_job_url(href):
            return

        if href in seen:
            return

        seen.add(href)
        job_links.append(href)

    if html:
        soup = BeautifulSoup(html, "html.parser")

        for anchor in soup.find_all("a", href=True):
            add(anchor["href"])

    for link in links or []:
        add(link)

    return job_links


def is_salary(value: str) -> bool:
    return bool(SALARY_PATTERN.fullmatch(clean_text(value)))


def is_location_marker(value: str) -> bool:
    normalized = clean_text(value).casefold()

    return normalized in LOCATION_MARKERS or (
        "remote" in normalized
        and len(normalized.split()) <= 4
    )


def is_footer(value: str) -> bool:
    normalized = clean_text(value).casefold()

    return normalized in FOOTER_LINES or normalized.startswith("© built in")


def find_job_starts(lines: list[str]) -> list[int]:
    starts: list[int] = []

    for index in range(len(lines) - 4):
        company = lines[index]
        title = lines[index + 1]
        location_marker = lines[index + 2]
        location = lines[index + 3]

        if is_footer(company):
            break

        if not is_location_marker(location_marker):
            continue

        if is_salary(company) or is_salary(title):
            continue

        if location.casefold() in {"|", "unsubscribe"}:
            continue

        starts.append(index)

    return starts


def is_work_mode(value: str) -> bool:
    """"Remote", "Hybrid", "In Office", or several of them ("Hybrid and Remote")."""
    return all(part in LOCATION_MARKERS for part in re.split(r",\s*(?:and\s+)?|\s+and\s+", value.casefold()))


def digest_fields(anchor: Tag) -> list[str] | None:
    matches = []
    for container in [anchor, *anchor.find_all("div")]:
        slots = [tag for tag in container.find_all(["div", "span"], recursive=False)
                 if tag.get_text(strip=True)]
        if len(slots) < 3 or any(tag.name != "div" for tag in slots[:2]):
            continue

        # The two heading divs own company/title. Remaining slots contain
        # work mode, geography and optional salary spans, with or without icons.
        labels = [clean_text(tag.get_text(" ", strip=True)) for tag in slots[:2]]
        for slot in slots[2:]:
            spans = [slot] if slot.name == "span" else [
                span for span in slot.find_all("span") if span.find_parent("span") is None
            ]
            labels.extend(clean_text(span.get_text(" ", strip=True)) for span in spans)
        if (len(labels) in {4, 5} and all(labels[:4])
                and is_work_mode(labels[2])
                and not is_salary(labels[3])
                and labels[3].casefold() not in LOCATION_MARKERS
                and (len(labels) == 4 or is_salary(labels[4]))):
            matches.append(labels)
    return matches[0] if len(matches) == 1 else None


def parse_digest_cards(html: str) -> list[dict[str, Any]] | None:
    soup = BeautifulSoup(html, "html.parser")
    anchors = soup.select("a")
    in_digest = {id(anchor) for anchor in soup.select("td.padded-item a")}
    job_links = {id(anchor) for anchor in anchors if is_builtin_job_url(anchor.get("href", "").strip())}
    candidate_anchors = in_digest | job_links
    card_shape = {id(anchor) for anchor in anchors
                  if id(anchor) in candidate_anchors and anchor.find("div") and anchor.find("span")}
    if not card_shape & in_digest and not any(
        id(anchor) in card_shape and digest_fields(anchor) for anchor in anchors
    ):
        return None
    if not card_shape <= in_digest:
        return []
    expected = card_shape | (in_digest & job_links)

    jobs: list[dict[str, Any]] = []
    seen: dict[str, list[str]] = {}
    for anchor in anchors:
        if id(anchor) not in expected:
            continue
        url = anchor.get("href", "").strip()
        fields = digest_fields(anchor)
        if not fields or not is_builtin_job_url(url):
            return []
        if url in seen:
            if seen[url] != fields:
                return []
            continue
        seen[url] = fields
        company, title, work_mode, location = fields[:4]
        jobs.append({
            "source": "builtin",
            "source_job_id": None,
            "title": title,
            "company_name": company,
            "location": f"{location} ({work_mode})",
            "salary_text": fields[4] if len(fields) == 5 else None,
            "description": None,
            "apply_url": url,
            "posted_age_text": None,
        })
    return jobs


def parse_builtin_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    if html and (jobs := parse_digest_cards(html)) is not None:
        return jobs

    lines = normalize_lines(text=text, html=html)
    job_links = extract_job_links(html=html, links=links)
    jobs: list[dict[str, Any]] = []

    for job_index, start in enumerate(find_job_starts(lines)):
        company_name = lines[start]
        title = lines[start + 1]
        work_mode = lines[start + 2]
        location = lines[start + 3]
        salary_text = None

        if start + 4 < len(lines) and is_salary(lines[start + 4]):
            salary_text = lines[start + 4]

        if job_index >= len(job_links):
            continue

        jobs.append(
            {
                "source": "builtin",
                "source_job_id": None,
                "title": title,
                "company_name": company_name,
                "location": (
                    "Remote"
                    if "remote" in work_mode.casefold()
                    else location
                ),
                "salary_text": salary_text,
                "description": None,
                "apply_url": job_links[job_index],
                "posted_age_text": None,
            }
        )

    return jobs
