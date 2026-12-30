"""Descriptions from readable copies of a job on Built In or Dice (user decision, December 24, 2026).

The public search often finds the right job on a site that may be read, although its link can
never be the employer's. When the company site, the job boards, the search and the alert's own
page gave no full description, up to two such results are read last (user decision, December 28,
2026): a copy can still be another job of the same company, the alert's page is the job itself.

A copy supplies the description only. It never becomes an official, verified or matched link,
and it is accepted only on what its own page shows: the same company, the same full title, a
compatible location, a full description, and no sign that the job is closed. Other public pages
of the job are read next (other_copies). A refusal, a security check or a pause ends the reading
of that site.
"""
from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime, timezone
from urllib.parse import urlsplit

from src.enrichment.job_identity import (
    employer_names_equivalent, guessed_board_location, same_title_main_words, title_main_words,
)
from src.job_domains import BUILT_IN_DOMAINS

MAX_COPIES_READ = 2
BUILT_IN, DICE = "copy_builtin", "copy_dice"
DESCRIPTION_NOTES = {BUILT_IN: "Description from Built In", DICE: "Description from Dice"}
_BUILT_IN_JOB = re.compile(r"/job/([^/]+)/(\d+)/?")
_DICE_JOB = re.compile(r"/job-detail/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})/?", re.I)


def _posting(url) -> tuple[str, str, str] | None:
    """(source, job ID, title in the address) of one job's page on Built In or Dice, else None."""
    try:
        parts = urlsplit(str(url or ""))
        host = (parts.hostname or "").casefold().removeprefix("www.")
        if parts.scheme != "https" or parts.username or parts.port not in (None, 443):
            return None
    except ValueError:
        return None
    if host in BUILT_IN_DOMAINS and (match := _BUILT_IN_JOB.fullmatch(parts.path)):
        return BUILT_IN, match[2], match[1]
    if host == "dice.com" and (match := _DICE_JOB.fullmatch(parts.path)):
        return DICE, match[1].casefold(), ""
    return None


def _words(text, location) -> frozenset:
    """Title words as an address writes them: no punctuation."""
    return title_main_words(" ".join(re.findall(r"[a-z0-9]+", str(text or "").casefold())), (location,))


def copy_links(job) -> list[str]:
    """Up to two search results that are a page of this job, by the title in the address.

    A Dice address holds no title, so the result's own title must contain the job's words. One
    job on several Built In city sites is one copy.
    """
    wanted = _words(job.get("title"), job.get("location"))
    links = {}
    for hit in (job.get("public_search_trace") or {}).get("organic_results", ()):
        found = _posting(hit.get("url"))
        if not found or not wanted:
            continue
        source, job_id, slug = found
        if (_words(slug, job.get("location")) == wanted if source == BUILT_IN
                else wanted <= _words(hit.get("title"), None)):
            links.setdefault((source, job_id), hit["url"])
    return list(links.values())[:MAX_COPIES_READ]


# Words that a company may add to its own name. Anything else can name another company.
_NAME_ENDINGS = frozenset({"financial", "group", "holdings", "services", "international", "global",
                           "usa", "us", "america"})


def same_company(alert, page) -> bool:
    """The same company name, apart from its own initials in it or a general ending.

    "Raymond James" is Raymond James Financial and "General Motors" is General Motors (GM). A
    single word never stands for a longer name: "Harris" is not Harris Computer.
    """
    from src.duplicate_jobs import company_key
    from src.enrichment.official_job_resolver import company_initials
    if employer_names_equivalent(alert, page):
        return True
    names = []
    for name in (alert, page):
        words = company_key(name).split()
        initials = company_initials(name)
        names.append([word for word in words if word not in initials] if len(words) > 2 else words)
    shorter, longer = sorted(names, key=len)
    return (shorter == longer and bool(shorter)
            or len(shorter) >= 2 and longer[:len(shorter)] == shorter
            and _NAME_ENDINGS.issuperset(longer[len(shorter):]))


def is_copy(result) -> bool:
    from src.enrichment.company_pages import COMPANY_SITE
    from src.enrichment.other_copies import OTHER_SITE
    return getattr(result, "extraction_method", None) in {*DESCRIPTION_NOTES, COMPANY_SITE, OTHER_SITE}


def rejection(job, result) -> str:
    """Why this page is not a usable copy of the job, or '' when it is."""
    from src.enrichment import company_pages, other_copies
    from src.enrichment.official_job_resolver import incomplete_description
    if result.extraction_method == company_pages.COMPANY_SITE:
        return company_pages.rejection(job, result)
    if result.extraction_method == other_copies.OTHER_SITE:
        return other_copies.rejection(job, result)
    if result.status != "enriched":
        return f"not readable ({result.status})"
    if not _posting(result.final_url):
        return "the link no longer opens a job page of Built In or Dice"
    if result.page_state in ("CLOSED", "POSSIBLY_CLOSED"):
        return "the page says that the job is closed"
    return content_rejection(job, result) or ("no full description" if incomplete_description(result) else "")


def content_rejection(job, result) -> str:
    """The rules for any text that is not the employer's: company, title and place."""
    if result.company_evidence_conflict or not same_company(job.get("company_name"), result.resolved_company):
        return "another company, or none shown"
    if not same_title_main_words(job.get("title"), result.resolved_title,
                                 (job.get("location"), result.resolved_location)):
        return "another title, or none shown"
    from src.enrichment.company_pages import alert_place, no_place_problem
    place = alert_place(job)       # "Remote only, Austin" is Austin and remote (J-17)
    reason = no_place_problem(job, result) if not place else guessed_board_location(
        place, result.resolved_location, result.resolved_location_source, result.description)[0]
    if reason:
        return f"location not confirmed: {reason}"
    return ""


def read_copy(job, client):
    """The first acceptable copy among this job's search results, else None."""
    from src.enrichment import other_copies, retrieval_diagnostics
    from src.enrichment.host_pauses import guard_of, host_of
    from src.enrichment.official_job_resolver import OfficialJobCandidate, fetch_candidate_description
    refused, sites = set(), other_copies.refused_sites(client)
    wanted = _words(job.get("title"), job.get("location"))
    for url in [*copy_links(job), *other_copies.links(job, wanted, _words)]:
        source, host = (_posting(url) or (other_copies.OTHER_SITE,))[0], host_of(url)
        other = source == other_copies.OTHER_SITE
        if source in refused or other and host in sites:
            continue
        result = fetch_candidate_description(OfficialJobCandidate(url=url, label="", source="search"), client,
                                             require_full_jd=True)
        from src.enrichment.company_pages import read
        read(job, result)            # for the alerts without a place (J-19); in memory only
        if guard := guard_of(client):
            guard.optional([host])      # the job never waits for a copy
        reason = (other_copies.rejection if other else rejection)(job, result)
        retrieval_diagnostics.record(job, stage="readable_copy", url=url, result=result, method="http_get",
                                     identity="rejected: " + reason if reason else "accepted: same job")
        if not reason:
            return replace(result, extraction_method=source)
        if result.status in ("blocked", "rate_limit_deferred", "policy_skipped"):
            sites.add(host) if other else refused.add(source)
    return None


# --- One more search for recent failures ------------------------------------------------

SECOND_SEARCH_ALERT_DAYS = 14
SECOND_SEARCHES_PER_RUN = 100
# Searches answered since any public page of the job is read (other_copies). An earlier search
# ignored those pages, so it does not count as used.
_TABLE = "public_copy_searches"


def record_search(record_key) -> None:
    """This job's search was answered since copies are read: its one more search is used."""
    from src.database import get_connection
    with get_connection() as connection:
        connection.execute(f"CREATE TABLE IF NOT EXISTS {_TABLE} (record_key VARCHAR PRIMARY KEY,"
                           " searched_at TIMESTAMPTZ NOT NULL)")
        connection.execute(f"INSERT INTO {_TABLE} VALUES (?, ?) ON CONFLICT DO NOTHING",
                           [record_key, datetime.now(timezone.utc)])


def annotate(connection, jobs) -> None:
    """Mark every copy of a job whose search was answered since copies are read. Read-only."""
    from src.database import table_exists
    if not jobs or not table_exists(connection, _TABLE):
        return
    searched = {key for key, in connection.execute(f"SELECT record_key FROM {_TABLE}").fetchall()}
    groups = {job["job_group"] for job in jobs if job["record_key"] in searched and job.get("job_group")}
    for job in jobs:
        job["copies_searched"] = job["record_key"] in searched or job.get("job_group") in groups


def latest_alert(members):
    """When the newest alert of this job arrived, or None when no date is known."""
    from src.enrich_jobs import as_utc_datetime
    from src.similar_role_history import _alert_time
    dates = [_alert_time(job.get("email_date")) or as_utc_datetime(job.get("discovered_at")) for job in members]
    return max((date for date in dates if date is not None), default=None)
