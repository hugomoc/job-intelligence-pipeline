"""Parser for JobLookup email alerts."""

import re
from typing import Any
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup, Tag


JOBLOOKUP_HOST_PATTERN = re.compile(
    r"(?:^|\.)joblookup\.com$",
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


def is_joblookup_job_url(value: str) -> bool:
    try:
        parsed = urlparse(clean_text(value).strip("<>"))
    except ValueError:
        return False

    return (
        parsed.scheme in {"http", "https"}
        and bool(JOBLOOKUP_HOST_PATTERN.search(parsed.netloc))
        and "/dispatch/job/" in parsed.path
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

        if not is_joblookup_job_url(href) or href in seen:
            return

        seen.add(href)
        job_links.append(href)

    if html:
        soup = BeautifulSoup(html, "html.parser")

        for anchor in soup.find_all("a", href=True):
            add(anchor["href"])

    for link in links or []:
        add(link)

    for match in re.findall(r"https://joblookup\.com/[^\s>]+", text):
        add(match)

    return job_links


def extract_source_job_id(url: str) -> str | None:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)

    if query.get("uid"):
        return query["uid"][0]

    slug = parsed.path.rstrip("/").split("/")[-1]
    return slug or None


def parse_primary_card(card: Tag) -> dict[str, Any] | None:
    titles = card.select("a.a[href] > .a__text")
    if len(titles) != 1:
        return None

    title = clean_text(titles[0].get_text(" ", strip=True))
    url = clean_text(titles[0].parent["href"])
    if not title or not is_joblookup_job_url(url):
        return None
    for anchor in card.select("a[href]"):
        href = clean_text(anchor["href"])
        if (is_joblookup_job_url(href) or clean_text(anchor.get_text()).casefold() == "apply now") and href != url:
            return None

    locations = []
    salaries = []
    companies = []
    for paragraph in card.select("p.text.p"):
        value = clean_text(paragraph.get_text(" ", strip=True))
        if value.startswith("📍"):
            locations.append(clean_text(value.removeprefix("📍")))
            continue

        spans = [clean_text(span.get_text(" ", strip=True))
                 for span in paragraph.find_all("span", recursive=False)]
        for field in filter(None, spans):
            if field.startswith("$"):
                salaries.append(field)
            else:
                companies.append(field)

    if (len(locations) != 1 or not locations[0]
            or len(companies) != 1 or len(salaries) > 1):
        return None

    return {
        "source": "joblookup",
        # The digest repeats its alert-level uid across different postings.
        # The exact card dispatch URL still supplies the existing record key.
        "source_job_id": None,
        "title": title,
        "company_name": companies[0],
        "location": locations[0],
        "salary_text": salaries[0] if salaries else None,
        "description": None,
        "apply_url": url,
        "posted_age_text": None,
    }


def parse_joblookup_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    if html:
        soup = BeautifulSoup(html, "html.parser")
        # Primary cards have title/metadata slots and their own dispatch links.
        # Secondary recommendations are link rows without these slots.
        cards = [
            card for card in soup.select("td.job-box")
            if card.select_one(".a__text, p.text.p")
            or any(is_joblookup_job_url(a["href"]) for a in card.select("a[href]"))
        ]
        primary_fields = [
            field for field in soup.select("p.text.p")
            if clean_text(field.get_text()).startswith("📍")
            or any(clean_text(anchor.get_text()).casefold() == "apply now"
                   and is_joblookup_job_url(anchor["href"]) for anchor in field.select("a[href]"))
        ]
        if cards or primary_fields:
            recognized = {id(card) for card in cards}
            if any(id(field.find_parent("td", class_="job-box")) not in recognized for field in primary_fields):
                return []
            jobs = []
            seen = {}
            for card in cards:
                job = parse_primary_card(card)
                if job is None:
                    return []
                url = job["apply_url"]
                if url in seen:
                    if seen[url] != job:
                        return []
                    continue
                seen[url] = job
                jobs.append(job)
            return jobs

    lines = normalize_lines(text=text, html=html)
    job_links = extract_job_links(text=text, html=html, links=links)

    title = None
    location = None

    for line in lines:
        if line.casefold().startswith("job title:"):
            title = clean_text(line.split(":", maxsplit=1)[1])
        elif line.casefold().startswith("location:"):
            location = clean_text(line.split(":", maxsplit=1)[1])

        if title and location:
            break

    if not title or not job_links:
        return []

    return [
        {
            "source": "joblookup",
            "source_job_id": extract_source_job_id(job_links[0]),
            "title": title,
            "company_name": "Unknown company",
            "location": location,
            "salary_text": None,
            "description": None,
            "apply_url": job_links[0],
            "posted_age_text": None,
        }
    ]
