"""Parser for ZipRecruiter job-alert emails.

Digest cards are read one at a time: a card that is malformed, has no
location, or has no safe title link of its own is skipped without discarding
the other cards. A link shown on two different cards identifies neither.
Single-job emails are read from the intro sentence or, failing that, from the
one title anchor followed by its company and location lines. Location stays
required, and a title link that is also labelled Apply is never used.
"""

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
CARD_CLASSES = ["no-inline--inset-card", "no-inline--two-col-jc"]
TITLE_SELECTOR = "a.no-inline--job-title-link-a"
NON_TITLE_LABELS = IGNORED_TITLE_TEXT | {"privacy policy", "unsubscribe", "show me more", "show me more →"}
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


def card_containers(soup: BeautifulSoup) -> list[Tag]:
    """The innermost card container of each job title link.

    A title link outside every container, or a container holding more than
    one title link, identifies no card and is skipped.
    """
    containers: dict[int, Tag] = {}
    for title in soup.select(TITLE_SELECTOR):
        container = title.find_parent("div", class_=CARD_CLASSES)
        if container is not None and len(container.select(TITLE_SELECTOR)) == 1:
            containers.setdefault(id(container), container)
    return list(containers.values())


def extract_digest_cards(card_tags: list[Tag]) -> list[dict[str, Any]]:
    cards = []
    for card in card_tags:
        titles = card.select(f"{TITLE_SELECTOR}[href]")
        metadata = [clean_text(p.get_text(" ", strip=True)).split(" • ")
                    for p in card.find_all("p")]
        details = [fields for fields in metadata if len(fields) in {2, 3}]
        if len(titles) != 1 or len(details) != 1:
            continue
        title = clean_text(titles[0].get_text(" ", strip=True))
        company, location, *work_arrangement = details[0]
        if not all((title, company, location)):
            continue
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
    if soup.select(TITLE_SELECTOR):
        cards = extract_digest_cards(card_containers(soup))
        _, _, action_urls = extract_card_links(soup, None)
        by_url: dict[str, list[dict[str, Any]]] = {}
        for card in cards:
            url = select_posting_url(card["title_urls"], action_urls)
            if not url:
                continue
            by_url.setdefault(url, []).append({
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
        return [variants[0] for variants in by_url.values()
                if all(variant == variants[0] for variant in variants)]

    lines = extract_lines(text=text, html=html)
    title = extract_title(lines)

    if not title:
        return parse_single_card(soup, lines)

    title_urls, _, action_urls = extract_card_links(soup, title)
    selected_url = select_posting_url(title_urls, action_urls)
    company = extract_company(lines, title)
    location = extract_location(lines)

    if not selected_url or not company or not location:
        return parse_single_card(soup, lines)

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


def split_card_location(value: str) -> str | None:
    """"City, ST" or "City, ST • arrangement" as the digest cards format it."""
    location, *work_arrangement = [clean_text(part) for part in value.split(" • ")]
    if len(work_arrangement) > 1 or not LOCATION_PATTERN.fullmatch(location):
        return None
    return f"{location} ({work_arrangement[0]})" if work_arrangement else location


def parse_single_card(soup: BeautifulSoup, lines: list[str]) -> list[dict[str, Any]]:
    """A single-job card: one title anchor followed by company and location lines."""
    _, _, action_urls = extract_card_links(soup, None)
    found = []
    for anchor in soup.find_all("a", href=True):
        href = anchor["href"].strip()
        title = clean_text(anchor.get_text(" ", strip=True))
        if (not is_ziprecruiter_link(href) or not re.search(r"[A-Za-z]", title)
                or ACTION_LABEL.match(title) or title.casefold() in NON_TITLE_LABELS):
            continue
        for index in [position for position, line in enumerate(lines) if line == title]:
            card = lines[index + 1:]
            company = card[0] if card else ""
            location = split_card_location(card[1]) if len(card) > 1 else None
            if (not location or " • " in company or LOCATION_PATTERN.fullmatch(company)
                    or SALARY_PATTERN.fullmatch(company) or not re.search(r"[A-Za-z]", company)
                    or company.casefold() in NON_TITLE_LABELS):
                continue
            details = []
            for line in card[2:]:
                if ACTION_LABEL.match(line) or line.casefold() in NON_TITLE_LABELS:
                    break
                details.append(line)
            found.append((title, company, location, details, href))
    if len({(title, company, location) for title, company, location, _, _ in found}) != 1:
        return []
    title, company, location, details, _ = found[0]
    url = select_posting_url([href for *_, href in found], action_urls)
    if not url:
        return []
    return [{
        "source": "ziprecruiter",
        "source_job_id": None,
        "title": title,
        "company_name": company,
        "location": location,
        "salary_text": extract_salary(details),
        "description": None,
        "apply_url": url,
        "posted_age_text": extract_posted_age(details),
    }]
