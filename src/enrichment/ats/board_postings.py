"""Postings on job sites the job board search can already read (J-08; user approval, December 29, 2026).

The resolver recognises these sites and reads a posting with the readers of src/ats_search/boards.py;
no second reader is written here. Sites whose posting is read from its own page (Paylocity,
Dayforce, Jobvite, Eightfold) keep the resolver's page reader, the same extraction ``boards.py`` uses
(``Reader.page``), so its closed notices, browser fallback and protections are unchanged. Sites read
from a public API or feed (Oracle, BambooHR, Teamtailor, Gem) are read here.

A recognised site is not proof of the employer: the resolver's company, title, place and posting
checks decide, and such a posting can only be matched, never verified. Only a link to one exact
posting counts: never a job list, a careers home page or an application form.
"""
from __future__ import annotations

import re
import weakref
from urllib.parse import urlsplit

from src.enrichment.official_job_resolver import BOARD_READER_SITES

# Read by boards.py from an API or feed; the rest use the resolver's page reader.
READ_HERE = frozenset({"oracle", "bamboohr", "teamtailor", "gem"})
# Where each field read here comes from (the job site's own data for this posting).
SOURCE = {"oracle": "oracle_requisition_api", "bamboohr": "bamboohr_careers_api",
          "teamtailor": "teamtailor_job_feed", "gem": "gem_job_board_api"}
# Teamtailor's feed names no company; the posting's own page states it (JobPosting data).
COMPANY_SOURCE = {**SOURCE, "teamtailor": "jobposting_json_ld"}
_NOT_A_POSTING = frozenset({"apply", "applications", "application", "refer", "referral", "login", "signin",
                            "sign-in", "sign_in", "register", "email", "share"})
_READERS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def posting_scope(url):
    """The ``boards.Listing`` of one exact posting on these sites, or None.

    None for a job list, a careers home page, an application or sign-in step, and for a site
    that names no posting. Paylocity's posting address names no company account; its posting ID
    is the site's own.
    """
    from src.ats_search import boards
    text = str(url or "").strip()
    listing = boards.named(text)
    if listing is None or listing.site not in BOARD_READER_SITES or not listing.posting_id:
        return None
    if not listing.tenant and listing.site != "paylocity":
        return None
    path = [part.casefold() for part in urlsplit(text).path.split("/") if part]
    if _NOT_A_POSTING & set(path) or any(re.match(r"apply\b", part) for part in path):
        return None
    return listing


def account(url) -> str:
    """The company's account on the site ("" when the address names none), for ``recruitment_scope``."""
    from src.ats_search import boards
    listing = boards.named(str(url or "").strip())
    return listing.tenant.casefold() if listing is not None and listing.site in BOARD_READER_SITES else ""


def _reader(client):
    from src.ats_search.reader import Reader
    from src.enrichment.host_pauses import RateLimitGuard, guard_of
    reader = _READERS.get(client)
    if reader is None:
        # The client's own hooks keep the 1-second gap and the pauses; lists are read once per client.
        reader = _READERS[client] = Reader(client, guard_of(client) or RateLimitGuard())
    return reader


def fetch_posting(url, client):
    """The posting read by its job site's reader; None when the resolver's page reader applies."""
    from src.ats_search import boards
    from src.ats_search.reader import BLOCKED, MISSING, PAUSED, Unreadable
    from src.enrichment.closed_notice import CLOSED
    from src.enrichment.job_description import JobDescriptionResult, count_words
    from src.enrichment.retrieval_policy import blocked_destination
    listing = posting_scope(url)
    if listing is None or listing.site not in READ_HERE or blocked_destination(url):
        return None
    site, method = listing.site, f"{listing.site}_job_site_reader"

    def result(status, http_status=None, error=None, **fields):
        return JobDescriptionResult(requested_url=url, final_url=url, status=status, http_status=http_status,
                                    extraction_method=method, description=fields.pop("description", ""),
                                    word_count=fields.pop("word_count", 0), error_message=error, **fields)

    try:
        found = boards.read(_reader(client), listing)
    except Unreadable as error:
        if error.kind == PAUSED:
            from src.enrichment.host_pauses import host_of
            from src.enrichment.rate_limit_cooldown import RATE_LIMIT_DEFERRED
            return result(RATE_LIMIT_DEFERRED, error=str(error), access_signal="paused:" + host_of(url))
        if error.kind == BLOCKED:
            return result("blocked", 403, str(error), access_signal="http_403")
        return result("fetch_error", 404 if error.kind == MISSING else None, str(error))
    if found.closed:
        notice = "The job site says this posting is closed."
        return result("no_description", 200, notice, page_state=CLOSED, page_notice=notice)
    text = boards.plain(found.description)
    words = count_words(text)
    title, company, location = found.title or None, found.company or None, found.location or None
    return result(
        "enriched" if words else "no_description", 200, None if words else "The posting has no description.",
        description=text, word_count=words, resolved_title=title, resolved_company=company,
        resolved_location=location, resolved_job_id=listing.posting_id,
        resolved_title_source=SOURCE[site] if title else None,
        resolved_company_source=COMPANY_SOURCE[site] if company else None,
        resolved_location_source=SOURCE[site] if location else None, resolved_job_id_source=SOURCE[site])
