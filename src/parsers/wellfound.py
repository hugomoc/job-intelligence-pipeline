"""Parser for Wellfound digest emails with repeated title/company blocks."""

import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup


WELLFOUND_HOST_PATTERN = re.compile(
    r"(?:^|\.)wellfound\.com$",
    re.IGNORECASE,
)

SALARY_PATTERN = re.compile(
    r"\$[\d,]+\s*[–-]\s*\$?[\d,]+k?",
    re.IGNORECASE,
)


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


def is_wellfound_job_url(value: str) -> bool:
    parsed = urlparse(clean_text(value).strip("<>"))

    return (
        parsed.scheme in {"http", "https"}
        and bool(WELLFOUND_HOST_PATTERN.search(parsed.netloc))
        and parsed.path.startswith("/jobs")
        and "job_listing_slug" in parse_qs(parsed.query)
    )


def extract_job_links(
    text: str,
    html: str | None,
    links: list[str] | None,
) -> list[str]:
    job_links: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        href = clean_text(value).strip("<>")

        if not is_wellfound_job_url(href) or href in seen:
            return

        seen.add(href)
        job_links.append(href)

    if html:
        soup = BeautifulSoup(html, "html.parser")

        for anchor in soup.find_all("a", href=True):
            add(anchor["href"])

    for link in links or []:
        add(link)

    for match in re.findall(r"https://wellfound\.com/jobs\?job_listing_slug=[^\s>)]+", text):
        add(match)

    return job_links


def extract_source_job_id(url: str) -> str | None:
    slug = parse_qs(urlparse(url).query).get("job_listing_slug", [None])[0]

    if not slug:
        return None

    return slug.split("-", maxsplit=1)[0]


def parse_company(value: str) -> str:
    return clean_text(value.split("/", maxsplit=1)[0])


def extract_salary(details: str) -> str | None:
    match = SALARY_PATTERN.search(details)
    return clean_text(match.group(0)) if match else None


def extract_location(details: str) -> str | None:
    parts = [clean_text(part) for part in details.split("|")]

    for part in parts:
        normalized = part.casefold()

        if "remote" in normalized:
            return part

        if "in office" in normalized or "hybrid" in normalized:
            return part

    return None


def extract_employment_type(details: str) -> str | None:
    parts = [clean_text(part) for part in details.split("|")]

    for part in parts:
        if part.casefold() in {"full-time", "part-time", "contract", "internship"}:
            return part

    return None


VIEWED_HEADING = re.compile(r"Jobs You Viewed at (?P<company>.+)", re.IGNORECASE)
VIEWED_ACTION = "finish applying"


def viewed_job_ids(line: str) -> tuple[str, str] | None:
    """(listing ID, company ID) of a "Finish applying" link."""
    match = re.fullmatch(r"<(https://\S+)>", line)
    parsed = urlparse(match[1]) if match else None
    if not parsed or parsed.netloc.lower() not in {"wellfound.com", "www.wellfound.com"} or parsed.path != "/jobs":
        return None
    query = parse_qs(parsed.query)
    values = [query.get(key, []) for key in ("apply_to_job_listing_id", "apply_to_startup_id")]
    return tuple(value[0] for value in values) if all(len(v) == 1 and v[0].isdigit() for v in values) else None


def parse_viewed_jobs(lines: list[str]) -> list[dict[str, Any]]:
    """"Jobs You Viewed at COMPANY": per job "*", title, place, "Finish applying" and its own link.

    Every line must follow that order and every link must belong to the same company; otherwise nothing is read.
    """
    headings = [index for index, line in enumerate(lines) if VIEWED_HEADING.fullmatch(line)]
    if len(headings) != 1:
        return []
    company = VIEWED_HEADING.fullmatch(lines[headings[0]])["company"]
    jobs: dict[str, dict[str, Any]] = {}
    startups = set()
    index = headings[0] + 1
    while index < len(lines) and lines[index] == "*":
        block = lines[index + 1:index + 5]
        ids = viewed_job_ids(block[3]) if len(block) == 4 else None
        if (not ids or block[2].casefold() != VIEWED_ACTION or ids[0] in jobs
                or any(line == "*" or line.startswith("<") for line in block[:2])):
            return []
        startups.add(ids[1])
        jobs[ids[0]] = {
            "source": "wellfound",
            "source_job_id": ids[0],
            "title": block[0],
            "company_name": company,
            "location": block[1],
            "salary_text": None,
            "description": None,
            "apply_url": block[3].strip("<>"),
            "posted_age_text": None,
        }
        index += 5
    if len(startups) != 1 or sum(line.casefold() == VIEWED_ACTION for line in lines) != len(jobs):
        return []
    return list(jobs.values())


def parse_wellfound_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    lines = normalize_lines(text=text, html=html)
    job_links = extract_job_links(text=text, html=html, links=links)
    jobs: list[dict[str, Any]] = []
    link_index = 0

    for index in range(len(lines) - 2):
        title = lines[index]
        company_line = lines[index + 1]
        details = lines[index + 2]

        if "/" not in company_line or "employees" not in company_line.casefold():
            continue

        if "|" not in details:
            continue

        if link_index >= len(job_links):
            continue

        apply_url = job_links[link_index]
        link_index += 1
        employment_type = extract_employment_type(details)
        description = None

        if employment_type:
            description = f"Employment type: {employment_type}"

        jobs.append(
            {
                "source": "wellfound",
                "source_job_id": extract_source_job_id(apply_url),
                "title": title,
                "company_name": parse_company(company_line),
                "location": extract_location(details),
                "salary_text": extract_salary(details),
                "description": description,
                "apply_url": apply_url,
                "posted_age_text": None,
            }
        )

    return jobs or parse_viewed_jobs(lines)
