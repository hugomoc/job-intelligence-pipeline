"""Parser for beBee job-digest emails."""

import re
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup


BEBEE_JOB_HOST_PATTERN = re.compile(
    r"(?:^|\.)bebee\.com$",
    re.IGNORECASE,
)

JOB_LINE_PATTERN = re.compile(
    r"^\d+\.\s+(?P<title>.+?)\s+[—-]\s+(?P<company>.+?)\s+·\s+(?P<details>.+)$"
)
RECOMMENDATION_HEADING = re.compile(r"([1-9][0-9]*) more roles?", re.IGNORECASE)
FEATURED_HEADING = re.compile(r"(?:featured role|.+, this one['’]s for you)", re.IGNORECASE)
FEATURED_BADGE = re.compile(r"(?:[A-Z][a-z]{2}, [A-Z][a-z]{2} [0-9]{1,2}|Applicants: .+)")
FEATURED_MATCH_BADGE = re.compile(r" \((?:[0-9]{1,2}|100)% match\)$", re.IGNORECASE)
FEATURED_LINK_LABELS = {"view role", "view role and apply"}
WORK_ARRANGEMENTS = {"hybrid", "remote", "on-site", "onsite", "in office", "in-office"}
PUBLIC_POSTING_PATH = re.compile(r"/us/jobs/[A-Za-z0-9][A-Za-z0-9_-]*/?")

SALARY_PATTERN = re.compile(
    r"\$[\d,]+(?:\s*[-–]\s*\$[\d,]+)?\s*/\s*(?:year|yr|hour|hr|month|week|day)",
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


def is_bebee_job_url(value: str) -> bool:
    parsed = urlparse(clean_text(value).strip("<>"))

    return (
        parsed.scheme in {"http", "https"}
        and bool(BEBEE_JOB_HOST_PATTERN.search(parsed.netloc))
        and parsed.path.startswith("/us/jobs/")
        and "?q=" not in value
    )


def extract_salary(value: str) -> str | None:
    match = SALARY_PATTERN.search(value)
    return clean_text(match.group(0)) if match else None


def extract_location(details: str) -> str | None:
    parts = [clean_text(part) for part in details.split("·")]
    non_salary_parts = [
        part for part in parts if part and not SALARY_PATTERN.search(part)
    ]

    return non_salary_parts[0] if non_salary_parts else None


def extract_source_job_id(url: str) -> str | None:
    slug = urlparse(url).path.rstrip("/").split("/")[-1]
    return slug or None


def find_next_job_url(lines: list[str], start_index: int) -> str | None:
    for line in lines[start_index + 1 : start_index + 5]:
        candidate = clean_text(line).strip("<>")

        if is_bebee_job_url(candidate):
            return candidate

    return None


def build_job(title: str, company: str, details: str, apply_url: str) -> dict[str, Any]:
    return {
        "source": "bebee",
        "source_job_id": extract_source_job_id(apply_url),
        "title": clean_text(title),
        "company_name": clean_text(company),
        "location": extract_location(details),
        "salary_text": extract_salary(details),
        "description": None,
        "apply_url": apply_url,
        "posted_age_text": None,
    }


def public_posting_url(url: str) -> str | None:
    try:
        parts = urlparse(url)
    except ValueError:
        return None
    if (parts.scheme != "https" or parts.netloc.lower() not in {"bebee.com", "www.bebee.com"}
            or not PUBLIC_POSTING_PATH.fullmatch(parts.path)
            or parts.params or parts.query or parts.fragment):
        return None
    return url


def parse_digest_card(card: str, url: str) -> dict[str, Any] | None:
    heading, details_separator, details = card.partition(" · ")
    title, employer_separator, company = heading.rpartition(" — ")
    if (not details_separator or not employer_separator or not title or not company
            or title.startswith("—") or title.endswith("—") or company.endswith("—")):
        return None
    job = build_job(title, company, details, url)
    location = clean_text(details.partition("·")[0])
    if (not location or job["location"] != location
            or location.startswith("—") or location.endswith("—")):
        return None
    place, mode_separator, mode = location.partition(" — ")
    if mode_separator:
        if mode.casefold() not in WORK_ARRANGEMENTS:
            return None
        job["location"] = place
    return job


def parse_featured(lines: list[str]) -> tuple[dict[str, Any], bool] | None:
    headings = [index for index, line in enumerate(lines) if FEATURED_HEADING.fullmatch(line)]
    link_lines = [
        (index, label.casefold(), url)
        for index, line in enumerate(lines)
        for label, _, url in [line.partition(":")]
        if label.casefold() in FEATURED_LINK_LABELS
    ]
    links = {label: public_posting_url(href.strip()) for _, label, href in link_lines}
    if len(headings) != 1 or not links or len(links) != len(link_lines):
        return None
    first_link_index = link_lines[0][0]
    if len(link_lines) == 2 and link_lines[1][0] != first_link_index + 1:
        return None
    view_link = links.get("view role")
    apply_link = links.get("view role and apply")
    if "view role" in links and not view_link:
        return None
    if view_link and apply_link and extract_source_job_id(view_link) != extract_source_job_id(apply_link):
        return None
    fields = lines[headings[0] + 1:first_link_index]
    url = view_link or apply_link
    if not fields or not url:
        return None
    if len(fields) == 1:
        card = fields[0]
    elif (" · " not in fields[0] and not FEATURED_BADGE.fullmatch(fields[1])
          and all(FEATURED_BADGE.fullmatch(line) for line in fields[2:])):
        # In the authentic layout the location is on its own line, before
        # the optional date and applicant badges. The match rating is not
        # part of the employer name.
        heading = FEATURED_MATCH_BADGE.sub("", fields[0])
        card = f"{heading} · {fields[1]}"
    else:
        return None
    job = parse_digest_card(card, url)
    return (job, bool(view_link)) if job else None


def parse_recommendations(lines: list[str]) -> list[dict[str, Any]] | None:
    sections = [(index, match) for index, line in enumerate(lines)
                if (match := RECOMMENDATION_HEADING.fullmatch(line))]
    if not sections:
        return None
    if len(sections) != 1:
        return []

    index, heading = sections[0]
    start = index + 1
    if len(heading[1]) > len(str(len(lines))):
        return []
    count = int(heading[1])
    end = start + 2 * count
    if end > len(lines) or (end < len(lines) and lines[end].startswith("* ")):
        return []

    jobs = {}
    for card, link in zip(lines[start:end:2], lines[start + 1:end:2]):
        label, _, href = link.partition(": ")
        url = public_posting_url(href) if label.casefold() == "view role" else None
        if not card.startswith("* ") or not url or not (job := parse_digest_card(card[2:], url)):
            return []
        prior = jobs.setdefault(job["source_job_id"], job)
        if prior != job:
            return []

    prelude = lines[:index]
    if any(FEATURED_HEADING.fullmatch(line) or line.partition(":")[0].casefold() in FEATURED_LINK_LABELS
           for line in prelude):
        if not (featured := parse_featured(prelude)):
            return []
        job, has_public_view_link = featured
        posting_id = job["source_job_id"]
        if recommendation := jobs.get(posting_id):
            for key in ("title", "company_name", "location", "salary_text"):
                observed, advertised = job[key], recommendation[key]
                if observed and advertised and observed != advertised:
                    return []
        elif has_public_view_link:
            jobs[posting_id] = job
        else:
            # An apply-labelled link can corroborate a repeat. It cannot
            # supply the retrieval URL for a distinct featured posting.
            return []
    return list(jobs.values())


def parse_bebee_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    lines = normalize_lines(text=text, html=html)
    if text and (recommendations := parse_recommendations(lines)) is not None:
        return recommendations

    jobs: list[dict[str, Any]] = []

    for index, line in enumerate(lines):
        match = JOB_LINE_PATTERN.match(line)

        if not match:
            continue

        apply_url = find_next_job_url(lines, index)

        if not apply_url:
            continue

        jobs.append(build_job(match["title"], match["company"], clean_text(match["details"]), apply_url))

    return jobs
