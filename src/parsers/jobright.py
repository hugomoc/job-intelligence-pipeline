"""Parser for Jobright job-alert emails."""

from collections import defaultdict
import logging
import re
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup, NavigableString, Tag


LOGGER = logging.getLogger(__name__)
JOBRIGHT_HOSTS = {"jobright.ai", "www.jobright.ai"}
POSTING_PREFIX = "/jobs/info/"
POSTING_PATH = re.compile(r"/jobs/info/([0-9a-fA-F]{24})/?")
WORK_ARRANGEMENTS = {
    "remote": "remote",
    "hybrid": "hybrid",
    "on-site": "onsite",
    "onsite": "onsite",
    "in-office": "onsite",
    "in office": "onsite",
}
COMPANY_STAGE = re.compile(r"(?:[a-z]+(?:[ -][a-z]+)* stage|public|private)", re.IGNORECASE)
JOB_LINK_LABELS = {"apply", "apply now", "view job", "view details"}

URL_PATTERN = re.compile(r"https?://[^\s\])]+", re.IGNORECASE)

SALARY_PATTERN = re.compile(
    r"""
    ^
    \$[\d,.]+K?
    (?:\s*/\s*(?:yr|year|hr|hour))?
    (?:\s*[-–]\s*\$[\d,.]+K?
        (?:\s*/\s*(?:yr|year|hr|hour))?
    )?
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
        massachusetts\ state
        |
        [A-Za-z0-9 .'/&()\-]+,\s*[A-Z]{2}
    )
    $
    """,
    re.IGNORECASE | re.VERBOSE,
)

JOBRIGHT_MARKERS = {
    "APPLY NOW",
    "Be an early applicant",
}

JOBOT_MARKER_TEXT = (
    "Based on your resume",
    "Based on your job alert",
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
        clean_text(line.lstrip("* "))
        for line in raw_text.splitlines()
        if clean_text(line.lstrip("* "))
    ]


def extract_source_job_id(url: str) -> str | None:
    try:
        parsed = urlparse(url)
        default_port = {"http": 80, "https": 443}.get(parsed.scheme)
        if (
            default_port is None
            or parsed.hostname not in JOBRIGHT_HOSTS
            or parsed.username is not None
            or parsed.port not in (None, default_port)
            or parsed.params
        ):
            return None
    except ValueError:
        return None

    match = POSTING_PATH.fullmatch(parsed.path)
    return match[1] if match else None


def is_jobright_job_url(value: str) -> bool:
    return extract_source_job_id(value) is not None


def is_jobot_click_url(value: str) -> bool:
    parsed = urlparse(value)

    return (
        parsed.scheme in {"http", "https"}
        and parsed.netloc.casefold().endswith("alerts.jobot.com")
        and parsed.path.startswith("/ls/click")
    )


def is_salary(value: str | None) -> bool:
    return bool(SALARY_PATTERN.fullmatch(clean_text(value)))


def is_location(value: str | None) -> bool:
    return bool(LOCATION_PATTERN.fullmatch(clean_text(value)))


def is_posted_age(value: str) -> bool:
    return bool(re.fullmatch(
        r"(?:just now|today|yesterday|\d+ (?:minute|hour|day|week|month)s? ago)(?: ·)?",
        value, re.IGNORECASE,
    ))


def card_fields(lines: list[str]) -> dict[str, str | None] | None:
    salary = next((line for line in lines if is_salary(line)), None)
    modes = {}
    locations = {}
    for line in lines:
        name = line.casefold()
        if mode := WORK_ARRANGEMENTS.get(name):
            modes.setdefault(mode, line)
        elif is_location(line):
            locations.setdefault(name, line)
    if len(modes) > 1 or len(locations) > 1:
        return None

    arrangement = next(iter(modes.values()), None)
    location = next(iter(locations.values()), None)
    if location and arrangement:
        location = f"{location} ({arrangement})"
    elif not location:
        location = modes.get("remote")

    age = None
    for index, line in enumerate(lines):
        if is_posted_age(line):
            age = line + " ·" if lines[index + 1:index + 2] == ["·"] else line
            break

    return {
        "salary_text": salary,
        "location": location,
        "work_arrangement": arrangement,
        "posted_age_text": age,
    }


def posting_record(company: str, title: str, url: str, fields: list[str]) -> dict[str, Any] | None:
    job_id = extract_source_job_id(url)
    metadata = card_fields(fields)
    if not (company and title and job_id and metadata and metadata["location"]):
        return None
    return {
        "source": "jobright",
        "source_job_id": job_id,
        "title": title,
        "company_name": company,
        "description": None,
        "apply_url": url,
        **metadata,
    }


def deduplicate_postings(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups = defaultdict(list)
    for job in jobs:
        groups[job["source_job_id"]].append(job)

    accepted = []
    fields = ("title", "company_name", "location", "salary_text", "work_arrangement")
    for cards in groups.values():
        if all(len({card[field] for card in cards if card[field]}) <= 1 for field in fields):
            accepted.append(cards[0])
    ambiguous = len(groups) - len(accepted)
    if ambiguous:
        LOGGER.warning("Skipping %d JobRight posting(s) with conflicting card evidence", ambiguous)
    return accepted


def posting_shaped_url(url: str) -> bool:
    # Include invalid posting links when bounding cards or legacy slots.
    try:
        return urlparse(url).path.startswith(POSTING_PREFIX)
    except ValueError:
        return False


def posting_anchor(anchor: Tag) -> bool:
    return posting_shaped_url(anchor["href"])


def anchor_label(anchor: Tag) -> str:
    return clean_text(anchor.get_text(" ", strip=True))


def title_anchor(anchor: Tag) -> bool:
    return (
        anchor.find("a") is None
        and bool(label := anchor_label(anchor))
        and label.casefold() not in JOB_LINK_LABELS
    )


def card_boundary(apply_link: Tag) -> Tag | None:
    # Observed alerts wrap each entire card in a posting anchor.
    wrapper = apply_link.find_parent("a", href=True)
    if wrapper is not None and posting_anchor(wrapper):
        return wrapper

    # Reconstructed and legacy HTML cards put both links in their own table.
    # The nearest table owns the CTA, even when its title is missing.
    table = apply_link.find_parent("table")
    if table is not None and all(
        link.find_parent("table") is table
        for link in table.find_all("a", href=True)
        if posting_anchor(link)
    ):
        return table
    return None


def is_industry_stage(value: str) -> bool:
    industry, separator, stage = value.partition("·")
    return bool(industry.strip() and separator and COMPANY_STAGE.fullmatch(stage.strip()))


def wrapped_card_company(title: Tag) -> str:
    # In both captured layouts the details cell starts with a nested
    # advertiser paragraph followed by its industry/stage paragraph.
    title_cell = title.find_parent("td")
    first = title_cell.find("p") if title_cell is not None else None
    if first is None or title in first.descendants:
        return ""
    paragraphs = first.parent.find_all("p", recursive=False)
    if len(paragraphs) != 2 or paragraphs[0] is not first:
        return ""
    industry, separator, stage = anchor_label(paragraphs[1]).partition("·")
    if not (industry.strip() and separator and stage.strip()):
        return ""
    return anchor_label(first)


def unwrapped_card_company(before: list[str]) -> str:
    if not before or is_industry_stage(before[0]):
        return ""
    # The split industry and stage format requires an advertiser before both.
    if len(before) == 2 and COMPANY_STAGE.fullmatch(before[1]):
        return ""
    return before[0]


def parse_html_card(card: Tag) -> dict[str, Any] | None:
    anchors = [a for a in card.find_all("a", href=True) if posting_anchor(a)]
    if card.name == "a":
        anchors.insert(0, card)
    ids = {extract_source_job_id(anchor["href"]) for anchor in anchors}
    titles = [anchor for anchor in anchors if title_anchor(anchor)]
    if len(ids) != 1 or None in ids or len({anchor_label(a) for a in titles}) != 1:
        return None

    title = titles[0]
    # Use the actual title node as the field boundary. Splitting the
    # displayed label in a text list would confuse repeated text or badges.
    before, after = [], []
    lines = before
    for node in card.descendants:
        if node is title:
            lines = after
        elif type(node) is NavigableString and (value := clean_text(node)):
            lines.append(value)

    company = wrapped_card_company(title) if card.name == "a" else unwrapped_card_company(before)
    if not company or is_salary(company) or is_location(company) or re.fullmatch(r"\d+\s*%?", company):
        return None
    title_parts = sum(bool(clean_text(node)) for node in title.strings)
    return posting_record(company, anchor_label(title), anchors[0]["href"], after[title_parts:])


def parse_jobright_html(html: str) -> list[dict[str, Any]] | None:
    soup = BeautifulSoup(html, "html.parser")
    anchors = [anchor for anchor in soup.find_all("a", href=True) if posting_anchor(anchor)]
    if not anchors:
        return None
    jobs = []
    seen_cards = set()
    for anchor in anchors:
        if anchor_label(anchor).casefold() != "apply now":
            continue
        card = card_boundary(anchor)
        if card is not None and id(card) not in seen_cards:
            seen_cards.add(id(card))
            if job := parse_html_card(card):
                jobs.append(job)
    return deduplicate_postings(jobs)


def parse_jobright_legacy(text: str, lines: list[str], links: list[str]) -> list[dict[str, Any]]:
    # A rejected text segment still occupies its original slot. A missing
    # or additional URL makes the whole positional correspondence ambiguous.
    urls = {}
    for url in [*URL_PATTERN.findall(text), *links]:
        if posting_shaped_url(url):
            urls.setdefault(extract_source_job_id(url) or url, url)

    segments = []
    start = 0
    for index, line in enumerate(lines):
        if line == "APPLY NOW":
            segments.append(lines[start:index])
            start = index + 1
    if len(segments) != len(urls):
        return []

    jobs = []
    for segment, url in zip(segments, urls.values(), strict=True):
        # A leading link list is supported by legacy alerts. Once the card
        # text begins, its own explicit posting links must agree with its slot.
        segment_copy = "\n".join(segment).lstrip()
        while match := URL_PATTERN.match(segment_copy):
            segment_copy = segment_copy[match.end():].lstrip()
        local_urls = [link for link in URL_PATTERN.findall(segment_copy) if posting_shaped_url(link)]
        if any(extract_source_job_id(link) != extract_source_job_id(url) for link in local_urls):
            continue

        fields = [
            line for line in segment
            if not line.casefold().startswith(("hi ", "here are", "you are invited", "why jobright"))
            and not URL_PATTERN.search(line) and line not in JOBRIGHT_MARKERS
        ]
        if not fields or is_industry_stage(fields[0]):
            continue
        title_index = 2 if len(fields) > 1 and "·" in fields[1] else 1
        if len(fields) <= title_index + 1:
            continue
        title = fields[title_index]
        next_field = fields[title_index + 1]
        if (
            is_location(title) or is_salary(title) or re.fullmatch(r"\d+\s*%?", title)
            or not (is_salary(next_field) or is_location(next_field) or next_field.casefold() in WORK_ARRANGEMENTS)
        ):
            continue
        if job := posting_record(fields[0], title, url, fields[title_index + 1:]):
            jobs.append(job)
    return deduplicate_postings(jobs)


def extract_jobot_metadata(
    line: str,
) -> tuple[str | None, str | None]:
    location = None
    salary_text = None

    location_match = re.search(
        r"\[📍\]\s*(?P<location>.*?)(?:\s*\[💵\]|$)",
        line,
    )

    if location_match:
        location = clean_text(location_match.group("location"))

    salary_match = re.search(r"\[💵\]\s*(?P<salary>.+)$", line)

    if salary_match:
        salary_text = clean_text(salary_match.group("salary"))

    if line.startswith("[🏡] REMOTE") and location:
        location = f"{location} (Remote)"

    return location, salary_text


def parse_jobot_segment(
    segment: list[str],
) -> dict[str, Any] | None:
    lines = [
        line
        for line in segment
        if clean_text(line)
    ]

    marker_index = next(
        (
            index
            for index, line in enumerate(lines)
            if any(marker in line for marker in JOBOT_MARKER_TEXT)
        ),
        None,
    )

    if marker_index is None or marker_index + 2 >= len(lines):
        return None

    title = lines[marker_index + 1]
    apply_url = None
    metadata_index = None

    for index in range(marker_index + 2, len(lines)):
        if not apply_url:
            url_match = URL_PATTERN.search(lines[index])

            if url_match and is_jobot_click_url(url_match.group(0)):
                apply_url = url_match.group(0)
                continue

        if "[📍]" in lines[index]:
            metadata_index = index
            break

    if not apply_url or metadata_index is None:
        return None

    location, salary_text = extract_jobot_metadata(lines[metadata_index])

    if not location:
        return None

    description_lines = [
        line
        for line in lines[marker_index + 2 : metadata_index]
        if not URL_PATTERN.search(line)
    ]

    description = "\n\n".join(description_lines) or None

    return {
        "source": "jobright",
        "source_job_id": None,
        "title": title,
        "company_name": "Jobot",
        "location": location,
        "salary_text": salary_text,
        "description": description,
        "apply_url": apply_url,
        "posted_age_text": None,
    }


def parse_jobot_alert_email(lines: list[str]) -> list[dict[str, Any]]:
    marker_indexes = [
        index
        for index, line in enumerate(lines)
        if any(marker in line for marker in JOBOT_MARKER_TEXT)
    ]
    jobs: list[dict[str, Any]] = []

    for marker_position, marker_index in enumerate(marker_indexes):
        next_marker = (
            marker_indexes[marker_position + 1]
            if marker_position + 1 < len(marker_indexes)
            else len(lines)
        )
        job = parse_jobot_segment(lines[marker_index:next_marker])

        if job:
            jobs.append(job)

    return jobs


def parse_jobright_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    if html and (structured_jobs := parse_jobright_html(html)) is not None:
        return structured_jobs

    lines = normalize_lines(text=text, html=html)
    jobs = parse_jobright_legacy(text, lines, links or [])
    return jobs or parse_jobot_alert_email(lines)
