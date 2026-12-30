"""Parser for beBee job-digest emails."""

import re
import unicodedata
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup


BEBEE_JOB_HOST_PATTERN = re.compile(
    r"(?:^|\.)bebee\.com$",
    re.IGNORECASE,
)

JOB_LINE_PATTERN = re.compile(
    r"^\d+\.\s+(?P<heading>.+?\s+[—-]\s+.+?)\s+·\s+(?P<details>.+)$"
)
NUMBERED_LINE = re.compile(r"\d+\.\s")
RECOMMENDATION_HEADING = re.compile(
    r"([1-9][0-9]*) (more roles?|roles? today|more compan(?:y|ies) hiring)", re.IGNORECASE,
)
COMPANIES_HIRING_HEADING = re.compile(r"more compan(?:y|ies) hiring", re.IGNORECASE)
SPONSORED_LINE = re.compile(r"\[Sponsored\]\s.+", re.IGNORECASE)
SPONSORED_LINK_PATH = re.compile(r"/api/advertise/[A-Za-z0-9/_-]*")
FEATURED_HEADING = re.compile(r"(?:featured role|.+, this one['’]s for you)", re.IGNORECASE)
FEATURED_BADGE = re.compile(r"(?:[A-Z][a-z]{2}, [A-Z][a-z]{2} [0-9]{1,2}|Applicants: .+)")
FEATURED_MATCH_BADGE = re.compile(r" \((?:[0-9]{1,2}|100)% match\)$", re.IGNORECASE)
FEATURED_LINK_LABELS = {"view role", "view role and apply"}
# Shown on its own line under the featured job, after the place.
FEATURED_WORK_CODES = {"full_remote"}
# A posting link ends in "<title>-<company>-<place>--<id>". Only the country is left when there is no place.
COUNTRY_SLUGS = {"us", "usa", "united-states"}
LONGEST_SLUG = 99       # beBee cuts longer ones
WORK_ARRANGEMENTS = {"hybrid", "remote", "on-site", "onsite", "in office", "in-office"}
PUBLIC_POSTING_PATH = re.compile(r"/us/jobs/[A-Za-z0-9][A-Za-z0-9_-]*/?")
# Plain-text list layouts. Each item is followed on the next line by the bare
# public posting URL, and the introduction states how many items follow.
LIST_ITEM_START = re.compile(r"(?:[1-9][0-9]*\.|-)\s")
NUMBERED_EMPLOYER_LOCATION_ITEM = re.compile(
    r"(?P<number>[1-9][0-9]*)\.\s+(?P<title>.+)\s—\s(?P<company>.+?)\s\((?P<location>[^()]+)\)"
    r"(?:\s\[(?P<salary>[^\[\]]+)\])?"
)
NUMBERED_DOTTED_ITEM = re.compile(r"(?P<number>[1-9][0-9]*)\.\s+(?P<card>.+)")
RECRUITER_PICK_ITEM = re.compile(r"-\s+(?P<card>.+)")
LIST_COUNT = re.compile(r"\b([1-9][0-9]*) (?:new )?(?:opportunities|jobs|roles|openings)\b", re.IGNORECASE)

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
        if NUMBERED_LINE.match(line):
            return None         # the next job: its link is not this one's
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


def split_heading(heading: str) -> tuple[str, str] | None:
    """(title, company). The company follows the last long dash, as in the digests (J-13).

    With short dashes only, one dash is clear; with more, nothing says which one it is.
    """
    title, separator, company = heading.rpartition(" — ")
    if separator:
        return title, company
    parts = re.split(r"\s+[—-]\s+", heading)
    return (parts[0], parts[1]) if len(parts) == 2 else None


def slug_pattern(value: str) -> str:
    """How beBee writes a title or company in a link; the word after a "/" may be left out."""
    value = re.sub(r"[™®©]|\((?:[mfdwx]/)+[mfdwx]\)", "", value.casefold())
    value = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode()
    words = []
    for word in re.split(r"[\s-]+", re.sub(r"[^a-z0-9\s/-]", "", value)):
        first, *others = [part for part in word.split("/") if part] or [""]
        if first:
            words.append(first + "".join(f"(?:-{part})?" for part in others))
    return "-".join(words)


def posting_slug(url: str) -> str:
    return (extract_source_job_id(url) or "").rpartition("--")[0]


def link_names_card(job: dict[str, Any]) -> bool:
    """The link itself names this title and company."""
    title, company = slug_pattern(job["title"]), slug_pattern(job["company_name"])
    slug = posting_slug(job["apply_url"])
    if not title or not company or not slug:
        return False
    if job["location"] is None:
        # "Title — Place" looks the same as "Title — Company"; the country right after the name tells them apart.
        return (job["company_name"].casefold() not in WORK_ARRANGEMENTS
                and bool(re.fullmatch(f"{title}-{company}-(?:{'|'.join(sorted(COUNTRY_SLUGS))})", slug)))
    if re.match(f"{title}-{company}(?:-|$)", slug):
        return True
    return len(slug) >= LONGEST_SLUG and bool(re.match(f"{title}-", slug))


def parse_card_without_place(card: str, url: str) -> dict[str, Any] | None:
    """"Title — Company", with nothing after it. The place stays empty."""
    title, separator, company = card.rpartition(" — ")
    if (not separator or " · " in card or not title or not company
            or title.startswith("—") or title.endswith("—") or company.endswith("—")):
        return None
    return dict(build_job(title, company, "", url), location=None)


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
    if len(fields) > 1 and all(FEATURED_BADGE.fullmatch(line) or line in FEATURED_WORK_CODES for line in fields[1:]):
        job = parse_card_without_place(FEATURED_MATCH_BADGE.sub("", fields[0]), url)
        return (job, bool(view_link)) if job else None
    if len(fields) > 2 and fields[2] in FEATURED_WORK_CODES:
        del fields[2]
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


def strip_sponsored_blocks(lines: list[str]) -> list[str]:
    """Drops "[Sponsored] …" lines whose next line is a beBee advertising link.

    A sponsored line followed by anything else is kept, so the strict card
    pairing below still rejects the digest.
    """
    kept: list[str] = []
    index = 0
    while index < len(lines):
        if SPONSORED_LINE.fullmatch(lines[index]) and index + 1 < len(lines):
            _, separator, href = lines[index + 1].partition(": ")
            try:
                parts = urlparse(href.strip())
            except ValueError:
                parts = None
            if (separator and parts and parts.scheme == "https"
                    and parts.netloc.lower() in {"bebee.com", "www.bebee.com"}
                    and SPONSORED_LINK_PATH.fullmatch(parts.path)):
                index += 2
                continue
        kept.append(lines[index])
        index += 1
    return kept


def is_title_only_featured(prelude: list[str]) -> bool:
    """The "companies hiring" layout opens with a title and an apply link only.

    It names neither the employer nor the location in the text part, so it
    cannot yield a record; it is accepted as a prelude but never emitted.
    """
    if len(prelude) != 2:
        return False
    title, (label, _, href) = prelude[0], prelude[1].partition(": ")
    return (
        label.casefold() == "view role and apply"
        and public_posting_url(href.strip()) is not None
        and ":" not in title and " — " not in title and " · " not in title
        and not FEATURED_HEADING.fullmatch(title)
    )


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
    left_out = set()
    without_place = False
    for card, link in zip(lines[start:end:2], lines[start + 1:end:2]):
        label, _, href = link.partition(": ")
        url = public_posting_url(href) if label.casefold() == "view role" else None
        if not card.startswith("* ") or not url:
            return []
        if job := parse_card_without_place(card[2:], url):
            without_place = True
            if not link_names_card(job):
                left_out.add(job["source_job_id"])      # not certain: nothing is read from this card
                continue
        elif not (job := parse_digest_card(card[2:], url)):
            return []
        prior = jobs.setdefault(job["source_job_id"], job)
        if prior != job:
            return []

    if without_place:
        # Such a digest was never read before. Its other cards must not carry another job's link either.
        left_out.update(key for key, job in jobs.items() if not link_names_card(job))
    jobs = {key: job for key, job in jobs.items() if key not in left_out}

    prelude = lines[:index]
    if COMPANIES_HIRING_HEADING.search(heading[2]) and is_title_only_featured(prelude):
        return list(jobs.values())
    if any(FEATURED_HEADING.fullmatch(line) or line.partition(":")[0].casefold() in FEATURED_LINK_LABELS
           for line in prelude):
        if not (featured := parse_featured(prelude)):
            return []
        job, has_public_view_link = featured
        posting_id = job["source_job_id"]
        if posting_id in left_out:
            pass
        elif recommendation := jobs.get(posting_id):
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


def parse_list_item(line: str, url: str) -> dict[str, Any] | None:
    if match := NUMBERED_EMPLOYER_LOCATION_ITEM.fullmatch(line):
        salary = match["salary"]
        if salary is not None and not SALARY_PATTERN.fullmatch(salary):
            return None
        details = match["location"] + (f" · {salary}" if salary else "")
        job = build_job(match["title"], match["company"], details, url)
        return job if job["location"] == clean_text(match["location"]) else None
    if (match := NUMBERED_DOTTED_ITEM.fullmatch(line)) and " — " not in line:
        parts = [clean_text(part) for part in match["card"].split(" · ")]
        if len(parts) != 3 or not all(parts) or any(SALARY_PATTERN.search(part) for part in parts):
            return None
        return build_job(parts[0], parts[1], parts[2], url)
    if match := RECRUITER_PICK_ITEM.fullmatch(line):
        return parse_digest_card(match["card"], url)
    return None


def list_item_number(line: str) -> int | None:
    number = line.partition(".")[0]
    return int(number) if LIST_ITEM_START.match(line) and number.isdigit() else None


def parse_list_layout(lines: list[str]) -> list[dict[str, Any]]:
    """Numbered and recruiter-pick lists, each item followed by its posting URL.

    All items must parse and bind to a public posting URL on the next line,
    and their number must equal the count stated in the introduction;
    otherwise nothing is returned.
    """
    starts = [index for index, line in enumerate(lines) if LIST_ITEM_START.match(line)]
    if not starts:
        return []
    counts = {int(match[1]) for line in lines[:starts[0]] for match in LIST_COUNT.finditer(line)}
    jobs: dict[str, dict[str, Any]] = {}
    kinds = set()
    for position, index in enumerate(starts):
        line = lines[index]
        url = public_posting_url(lines[index + 1]) if index + 1 < len(lines) else None
        job = parse_list_item(line, url) if url else None
        if not job:
            return []
        number = list_item_number(line)
        kinds.add(number is None)
        if number is not None and number != position + 1:
            return []
        prior = jobs.setdefault(job["source_job_id"], job)
        if prior != job:
            return []
    if len(kinds) != 1 or counts != {len(starts)}:
        return []
    return list(jobs.values())


def parse_bebee_email(
    text: str = "",
    html: str | None = None,
    links: list[str] | None = None,
) -> list[dict[str, Any]]:
    lines = normalize_lines(text=text, html=html)
    if text and (recommendations := parse_recommendations(strip_sponsored_blocks(lines))) is not None:
        return recommendations

    jobs: list[dict[str, Any]] = []
    unclear = False

    for index, line in enumerate(lines):
        match = JOB_LINE_PATTERN.match(line)

        if not match:
            continue

        if not (heading := split_heading(match["heading"])):
            unclear = True
            continue

        apply_url = find_next_job_url(lines, index)

        if not apply_url:
            continue

        jobs.append(build_job(*heading, clean_text(match["details"]), apply_url))

    if not jobs and text and not unclear:
        return parse_list_layout(lines)
    return jobs
