"""Parser for ZipRecruiter job-alert emails."""

import re
from typing import Any
from urllib.parse import parse_qsl, urlparse

from bs4 import BeautifulSoup, Tag


SALARY_PATTERN = re.compile(
    r"""
    (?:CA)?\$[\d,.]+K?
    (?:\s*[-–]\s*(?:CA)?\$[\d,.]+K?)?
    (?:\s*/\s*(?:hour|hr|year|yr|month|week|day))?
    """,
    re.IGNORECASE | re.VERBOSE,
)

LOCATION_PATTERN = re.compile(
    r"^[A-Za-z0-9 .'/&()\-]+,\s*[A-Z]{2}$"
)

IGNORED_TITLE_TEXT = {
    "1-click apply",
    "view details",
    "view more jobs",
}
ACTION_LABEL = re.compile(
    r"(?:1.click|easy|quick|view (?:and|&))\s+apply\b|apply\b|"
    r"(?:start|continue|submit) (?:an? |your )?application\b",
    re.IGNORECASE,
)
POSTING_PATH = re.compile(r"/(?:km|ekm|jobs/v2)/[A-Za-z0-9_-]+/?")
ALERT_HOSTS = {"ziprecruiter.com", "www.ziprecruiter.com"}
CAMPAIGN_PARAMETERS = {"tsid", "utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term"}
TRACKER_PARAMETERS = CAMPAIGN_PARAMETERS | {"auth_token", "contact_id", "expires"}


def clean_text(value: str | None) -> str:
    if not value:
        return ""

    return " ".join(value.replace("\xa0", " ").split()).strip()


def is_ziprecruiter_link(value: str) -> bool:
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    host = parsed.hostname or ""
    return (parsed.scheme in {"http", "https"}
            and parsed.netloc.lower() == host
            and host in ALERT_HOSTS
            and bool(POSTING_PATH.fullmatch(parsed.path)))


def discovery_link(value: str) -> str | None:
    if not is_ziprecruiter_link(value):
        return None
    parsed = urlparse(value)
    allowed = CAMPAIGN_PARAMETERS if parsed.path.startswith("/jobs/v2/") else TRACKER_PARAMETERS
    if parsed.scheme != "https" or parsed.params or parsed.fragment or any(key not in allowed for key, _ in parse_qsl(
        parsed.query, keep_blank_values=True
    )):
        return None
    # Keep the card-specific path for the existing occurrence key. The
    # provider token is opaque, and the automatic retrieval guard blocks it.
    return parsed._replace(query="").geturl()


def extract_lines(text: str, html: str | None) -> list[str]:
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


def extract_card_links(
    card: Tag, title: str | None, title_anchor: Tag | None = None,
) -> tuple[list[str], list[str], set[str]]:
    title_urls = []
    detail_urls = []
    action_urls = set()
    for anchor in card.find_all("a", href=True):
        href = anchor["href"].strip()
        if not is_ziprecruiter_link(href):
            continue
        label = clean_text(anchor.get_text(" ", strip=True))
        if ACTION_LABEL.match(label):
            action_urls.add(href)
        elif label.casefold() == "view details":
            detail_urls.append(href)
        elif title and label == title and (title_anchor is None or anchor is title_anchor):
            title_urls.append(href)
    return list(dict.fromkeys(title_urls)), list(dict.fromkeys(detail_urls)), action_urls


def select_posting_url(
    title_urls: list[str],
    action_urls: set[str],
) -> str | None:
    # Prefer the title anchor, regardless of where the separate details CTA
    # points. Conflicting title links and paths also labelled Apply are unsafe.
    urls = {discovery_link(url) for url in title_urls}
    action_paths = {urlparse(url).path.rstrip("/") for url in action_urls}
    if len(urls) != 1 or None in urls:
        return None
    url = urls.pop()
    return None if urlparse(url).path.rstrip("/") in action_paths else url


def extract_digest_cards(card_tags: list[Tag]) -> list[dict[str, Any]]:
    cards = []
    for card in card_tags:
        titles = card.select("a.no-inline--job-title-link-a[href]")
        metadata = [clean_text(p.get_text(" ", strip=True)).split(" • ")
                    for p in card.find_all("p")]
        details = [fields for fields in metadata if len(fields) in {2, 3}]
        if len(titles) != 1 or len(details) != 1:
            return []
        title = clean_text(titles[0].get_text(" ", strip=True))
        company, location, *work_arrangement = details[0]
        if not all((title, company, location)):
            return []
        lines = [clean_text(line) for line in card.stripped_strings]
        title_urls, detail_urls, action_urls = extract_card_links(card, title, titles[0])
        cards.append({
            "title": title,
            "company_name": company,
            "location": f"{location} ({work_arrangement[0]})" if work_arrangement else location,
            "salary_text": extract_salary(lines),
            "posted_age_text": extract_posted_age(lines),
            "title_urls": title_urls,
            "detail_urls": detail_urls,
            "action_urls": action_urls,
        })
    return cards


def extract_title(lines: list[str]) -> str | None:
    for index, line in enumerate(lines):
        normalized = line.casefold()

        if normalized in IGNORED_TITLE_TEXT:
            continue

        if " at " in line and " for you" in line:
            match = re.search(
                r"found an? (?P<title>.+?) job at ",
                line,
                re.IGNORECASE,
            )

            if match:
                return clean_text(match.group("title"))

        if normalized.startswith(("hi ", "i recently found")):
            continue

        if is_ziprecruiter_link(line):
            continue

        next_index = index + 1

        if next_index < len(lines) and is_ziprecruiter_link(lines[next_index]):
            return line

    return None


def extract_company(lines: list[str], title: str) -> str | None:
    intro_pattern = re.compile(
        rf"found an? {re.escape(title)} job at (?P<company>.+?) for you",
        re.IGNORECASE,
    )

    for line in lines:
        match = intro_pattern.search(line)

        if match:
            return clean_text(match.group("company"))

    for index, line in enumerate(lines):
        if line == title:
            for candidate in lines[index + 1 : index + 5]:
                if is_ziprecruiter_link(candidate):
                    continue

                if LOCATION_PATTERN.fullmatch(candidate):
                    continue

                if SALARY_PATTERN.search(candidate):
                    continue

                if candidate.casefold() not in IGNORED_TITLE_TEXT:
                    return candidate

    return None


def extract_location(lines: list[str]) -> str | None:
    for line in lines:
        if LOCATION_PATTERN.fullmatch(line):
            return line

    return None


def extract_salary(lines: list[str]) -> str | None:
    for line in lines:
        match = SALARY_PATTERN.fullmatch(line)

        if match:
            return clean_text(match.group(0))

    return None


def extract_posted_age(lines: list[str]) -> str | None:
    for line in lines:
        if line == "New":
            return "New"

    return None


def parse_ziprecruiter_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    # Bare URLs have no card or link role and cannot be promoted to posting URLs.
    if not html:
        return []

    soup = BeautifulSoup(html, "html.parser")
    card_tags = soup.select("div.no-inline--inset-card")
    title_nodes = soup.select("a.no-inline--job-title-link-a")
    if card_tags or title_nodes:
        if any(node.find_parent("div", class_="no-inline--inset-card") is None for node in title_nodes):
            return []
        jobs = []
        cards = extract_digest_cards(card_tags)
        _, _, action_urls = extract_card_links(soup, None)
        seen = set()
        for card in cards:
            url = select_posting_url(card["title_urls"], action_urls)
            if not url or url in seen:
                return []
            seen.add(url)
            jobs.append({
                "source": "ziprecruiter",
                "source_job_id": None,
                "title": card["title"],
                "company_name": card["company_name"],
                "location": card["location"],
                "salary_text": card["salary_text"],
                "description": None,
                "apply_url": url,
                "posted_age_text": card["posted_age_text"],
            })
        return jobs

    lines = extract_lines(text=text, html=html)
    title = extract_title(lines)

    if not title:
        return []

    title_urls, _, action_urls = extract_card_links(soup, title)
    selected_url = select_posting_url(title_urls, action_urls)
    company = extract_company(lines, title)
    location = extract_location(lines)

    if not selected_url or not company or not location:
        return []

    return [
        {
            "source": "ziprecruiter",
            "source_job_id": None,
            "title": title,
            "company_name": company,
            "location": location,
            "salary_text": extract_salary(lines),
            "description": None,
            "apply_url": selected_url,
            "posted_age_text": extract_posted_age(lines),
        }
    ]
