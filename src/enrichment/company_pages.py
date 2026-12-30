"""Descriptions from a company's own site when its page cannot be proven official (December 24, 2026).

The search often opens the right job on the company's site, reads its full description, and
rejects the page because its address or structured data does not prove one exact posting. That
proof stays required for a link. The text alone is used when the page itself shows the same
job: the site carries the company's name, the full title is the same, the place is confirmed,
the description is full and the job is not closed. Pages already read for the job are checked
again here; nothing is requested.
"""
from __future__ import annotations

import re
from dataclasses import replace
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

from src.enrichment.job_identity import (
    _alert_is_us, _anchor, _on_site_only, _remote_in_us_by_text, compare_posting_evidence,
    geographic_compatibility, guessed_board_location, location_confirmed, posting_location_statement,
    same_title_main_words,
)

COMPANY_SITE = "copy_company"
_KEPT = "rejected_postings"
_LINKS = "company_page_links"

# Words that a company adds to its own name in an address: amentumcareers.com, axos (Axos Bank).
_HOST_ENDINGS = ("careers", "career", "jobs", "inc", "corp", "bank", "usa", "hq")
# One of these words alone never names a company.
_GENERAL_WORDS = frozenset({
    "advanced", "american", "analytics", "applied", "cloud", "data", "digital", "first", "general", "global",
    "health", "innovative", "insight", "integrated", "international", "national", "pacific", "premier",
    "smart", "software", "solutions", "systems", "talent", "tech", "technology", "united", "universal"})
# Sites that host one company per name: costar.eightfold.ai, axos.wd5.myworkdayjobs.com.
_TENANT_SITES = ("eightfold.ai", "myworkdayjobs.com")


def _site_name(url) -> str:
    """The name in the address that belongs to the company, or '' when none can."""
    from src.enrichment.official_job_resolver import ats_type_for_url, is_aggregator_domain
    try:
        parts = urlsplit(str(url or ""))
        host = (parts.hostname or "").casefold()
        if parts.scheme != "https" or parts.username or parts.port not in (None, 443):
            return ""
    except ValueError:
        return ""
    labels = host.split(".")
    if any(host.endswith("." + site) for site in _TENANT_SITES):
        return re.sub(r"[^a-z0-9]", "", labels[0])
    from src.ui.job_links import login_required_third_party
    if len(labels) < 2 or is_aggregator_domain(url) or ats_type_for_url(url) or login_required_third_party(url):
        return ""
    return re.sub(r"[^a-z0-9]", "", labels[-2])


def site_match(company, url) -> str:
    """'full' when the site carries the company's name, 'part' for its first word only, else ''.

    General Dynamics Information Technology is gdit.com (full). CoStar Realty Information is
    costargroup.com (part): another company can share one word, so a part needs more proof.
    """
    from src.duplicate_jobs import company_key
    from src.enrichment.official_job_resolver import company_initials
    site = _site_name(url)
    words = company_key(re.sub(r"\.(?:com|org|net|io|ai|co)\s*$", "", str(company or "").strip(), flags=re.I)).split()
    if not site or not words:
        return ""
    name = "".join(words)
    if len(name) >= 4 and name not in _GENERAL_WORDS and (
            site == name or site in {name + end for end in _HOST_ENDINGS}
            or len(site) >= 4 and name in {site + end for end in _HOST_ENDINGS}):
        return "full"
    if len(site) >= 3 and site in company_initials(company):
        return "full"
    for count in range(len(words) - 1, 0, -1):
        start = "".join(words[:count])
        if len(start) >= 4 and start not in _GENERAL_WORDS and site in {
                start + end for end in ("", "group", *_HOST_ENDINGS)}:
            return "full" if count >= 2 else "part"
    return ""


def _titles(job, result) -> list[str]:
    """The page's stated title; its headings only when it states none."""
    from src.enrichment.readable_copies import same_company
    if result.resolved_title:
        return [result.resolved_title]
    titles = []
    for heading in result.page_headings:
        titles.append(heading)
        # "Senior Data Platform Engineer - 67718 - MANTECH": the job number and the company go.
        parts = [part for part in re.split(r"\s+[-–—|]\s+", heading)
                 if not re.fullmatch(r"[A-Za-z]*\d{3,}", part) and not same_company(job.get("company_name"), part)]
        titles.append(" - ".join(parts))
    return titles


def _location_problem(job, result, title) -> str:
    """'' when the page confirms the alert's place. A page that names none must say it in words."""
    alert = str(job.get("location") or "").strip()
    if not alert:
        return "the alert has no location"
    if result.resolved_location and result.resolved_location_source:
        return guessed_board_location(alert, result.resolved_location, result.resolved_location_source,
                                      result.description)[0]
    status, reason = geographic_compatibility(alert, None, None, result.description)
    if status in ("mismatch", "disputed"):
        return reason
    anchor = _anchor(alert)
    if anchor and anchor[0]:
        address = re.sub(r"[^a-z]+", " ", unquote(urlsplit(str(result.final_url)).path).casefold())
        named = f" {title.casefold()} {address} "
        return "" if re.search(rf"\b{re.escape(anchor[0])}\b", named) else "the page does not name the alert's city"
    countries = posting_location_statement(result.description)
    if countries and "US" not in countries:
        return "the page limits the job to another country"
    if _alert_is_us(alert) and not _on_site_only(None, result.description) and (
            re.search(r"\bremote\b", title, re.I) or _remote_in_us_by_text(None, result.description)):
        return ""
    return "the page does not say that the job is remote"


def rejection(job, result) -> str:
    """Why this page's text is not used for the job, or '' when it is."""
    from src.enrichment.official_job_resolver import incomplete_description
    if result.status != "enriched":
        return f"not readable ({result.status})"
    match = site_match(job.get("company_name"), result.final_url)
    if not match:
        return "not the company's site"
    if result.page_state in ("CLOSED", "POSSIBLY_CLOSED"):
        return "the page says that the job is closed"
    from src.enrichment.readable_copies import same_company
    if result.company_evidence_conflict or result.resolved_company and not (
            same_company(job.get("company_name"), result.resolved_company)
            or site_match(result.resolved_company, result.final_url)):
        return "the page names another company"
    if compare_posting_evidence(job, result)["requisition_conflict"]:
        return "another requisition"
    title = next((title for title in _titles(job, result) if same_title_main_words(
        job.get("title"), title, (job.get("location"), result.resolved_location))), None)
    if title is None:
        return "another title, or none shown"
    if problem := _location_problem(job, result, title):
        return f"location not confirmed: {problem}"
    if match == "part" and not (_anchor(str(job.get("location") or "")) and location_confirmed(
            job["location"], result.resolved_location, result.resolved_location_source, result.description)[0]):
        return "the site carries only a part of the company's name, and no city confirms it"
    return "no full description" if incomplete_description(result) else ""


def keep(job, result) -> None:
    """Remember a page that was read and rejected as a link. In memory only."""
    if result.status == "enriched" and _site_name(result.final_url):
        job.setdefault(_KEPT, []).append(result)


def read_page(job):
    """The one kept page that is this job, else None. Different texts for one title are never guessed."""
    from src.enrichment import retrieval_diagnostics
    accepted = []
    for result in job.pop(_KEPT, ()):
        reason = rejection(job, result)
        if site_match(job.get("company_name"), result.final_url):
            retrieval_diagnostics.record(job, stage="company_page", url=result.final_url, result=result,
                                         method="already_read",
                                         identity="rejected: " + reason if reason else "accepted: same job")
        if not reason:
            accepted.append(result)
    if not accepted or len({" ".join(result.description.casefold().split()) for result in accepted}) > 1:
        return None
    return replace(accepted[0], extraction_method=COMPANY_SITE)


def save_link(connection, record_key, url) -> None:
    """The page the text came from: shown on the card as not verified, never used as a job link."""
    connection.execute(f"CREATE TABLE IF NOT EXISTS {_LINKS} (record_key VARCHAR PRIMARY KEY, url VARCHAR NOT NULL)")
    connection.execute(f"INSERT OR REPLACE INTO {_LINKS} VALUES (?, ?)", [record_key, url])


# Words in an address that name a search or a list of jobs, never one posting.
_LIST_PATHS = frozenset({
    "search", "searchjobs", "search-jobs", "job-search", "jobsearch", "search-results", "results", "page", "category",
    "categories"})
_LIST_WORDS = re.compile(r"(?:^|[-_.])(?:jobs|openings|careers|vacancies|positions|opportunities)(?:[-_.]|$)", re.I)
_LIST_PARAMETERS = frozenset({"q", "query", "keyword", "keywords", "search", "searchtext", "page"})


def same_page_key(company, source, url) -> str:
    """The saved page as proof that two alerts are one posting (J-04), or '' when it proves nothing.

    It must be one posting's page on the company's own site. ``copy_other`` only says which step
    read the page, so there the address must carry the company's full name (user decision,
    December 29, 2026). Only tracking parameters and the fragment are left out: any other
    difference is another page.
    """
    from src.enrichment.other_copies import OTHER_SITE
    from src.verified_posting_identity import TRACKING_QUERY_PARAMETERS, is_specific_job_posting_url, route_fragment
    url = str(url or "").strip()
    if source != COMPANY_SITE and not (source == OTHER_SITE and site_match(company, url) == "full"):
        return ""
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not is_specific_job_posting_url(url) or route_fragment(url):
            return ""
    except ValueError:
        return ""
    folders = [part.casefold() for part in parts.path.split("/") if part]
    names = {name.casefold() for name, _ in parse_qsl(parts.query, keep_blank_values=True)}
    if not _LIST_PATHS.isdisjoint(folders) or not _LIST_PARAMETERS.isdisjoint(names) or (
            folders and _LIST_WORDS.search(folders[-1])):
        return ""

    def tracking(item):
        name = unquote(item.partition("=")[0]).casefold()
        return not name or name in TRACKING_QUERY_PARAMETERS or name.startswith("utm_")
    query = "&".join(item for item in parts.query.split("&") if not tracking(item))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def attach_links(connection, jobs) -> None:
    from src.database import table_exists
    from src.enrichment.other_copies import OTHER_SITE
    keys = {job["record_key"]: job for job in jobs if job.get("description_source") in (COMPANY_SITE, OTHER_SITE)}
    if not keys or not table_exists(connection, _LINKS):
        return
    for key, url in connection.execute(f"SELECT record_key, url FROM {_LINKS}").fetchall():
        if key in keys:
            keys[key]["company_page_url"] = url


def card_note(job) -> str | None:
    from src.enrichment.other_copies import OTHER_SITE, is_other_site
    source = job.get("description_source")
    if source not in (COMPANY_SITE, OTHER_SITE):
        return None
    url = str(job.get("company_page_url") or "")
    note = "Description from " + ("the company site" if source == COMPANY_SITE else "another site")
    if not (_site_name(url) if source == COMPANY_SITE else is_other_site(url)) or re.search(r"[\s<>()\[\]]", url):
        return note
    return f"{note}: [open page]({url}) (not verified)"
