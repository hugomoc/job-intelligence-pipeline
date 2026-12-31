"""Workday postings that show a legal or internal company name (J-03; user approval, December 29, 2026).

Workday often states the company as a legal entity or an internal unit (a number before the legal
name, or "US Offices & Unit"), so the right posting failed the company check. Such a posting counts as the
alert's company only when all of these hold, and then only as matched, never verified:

1. The account in the address (the first part of ``<account>.wdN.myworkdayjobs.com``) is the alert
   company's full name, or its leading words, and those words are not a general word alone.
   Similar spelling is not enough: an account that only begins like the name is another company.
2. When the account is one word or a short name, the posting itself also names the alert's company.
3. The title is the same job (today's title rules, in ``validate_job_identity``).
4. The place is compatible by today's place rules; a missing place is not proof.
5. The posting is open and is one exact posting.
6. Nothing in the posting names another employer. A legal entity or internal unit of the same
   company is not another employer; anything unclear is.

Staffing agencies, parent companies and sister brands get no exception. Nothing here opens a page.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit

from src.enrichment.company_pages import _GENERAL_WORDS     # one of these words alone names no company
from src.enrichment.job_identity import (
    COMPANY_MATCH_THRESHOLD, JobIdentityValidation, geographic_compatibility,
)

ACCEPTED = "identity accepted: the Workday account and the posting name the alert's company"

_SHORT_ACCOUNT = 4
_WORKDAY_DATA = "workday_posting_api"       # Workday's own data for the exact posting
# Words that describe a part of the company, not another employer ("US Offices & Unit").
_UNIT_WORDS = frozenset({
    "us", "usa", "na", "office", "offices", "unit", "units", "division", "divisions", "department",
    "departments", "dept", "region", "regions", "regional", "corporate", "headquarters", "hq", "branch",
    "branches", "external", "internal", "careers"})
# A recruiter writing for another employer ("Our client, a leading bank, is seeking"). "Our clients"
# alone is how a law firm or an asset manager speaks of the people it serves.
_FOR_A_CLIENT = re.compile(
    r"\bon behalf of (?:our|a|an|one of our) client\b|\b(?:our|a) client(?: of ours)?,? (?:is|has been) "
    r"(?:seeking|looking|hiring|searching|recruiting)\b|\bour client,\s+(?:a|an|one)\b", re.I)


def account(url) -> str:
    """The company account in a Workday posting address, or ''."""
    try:
        parts = urlsplit(str(url or ""))
        host = (parts.hostname or "").casefold()
    except ValueError:
        return ""
    labels = host.split(".")
    if (parts.scheme != "https" or parts.username or parts.port not in (None, 443) or len(labels) != 4
            or labels[2:] != ["myworkdayjobs", "com"] or not re.fullmatch(r"wd\d+", labels[1])):
        return ""
    return labels[0] if re.fullmatch(r"[a-z0-9]+", labels[0]) else ""


def _words(name) -> list[str]:
    from src.duplicate_jobs import company_key
    words = company_key(name).split()
    return words[1:] if len(words) > 1 and words[0] == "the" else words


def _contains(words, part) -> bool:
    return bool(part) and any(words[index:index + len(part)] == part for index in range(len(words) - len(part) + 1))


def account_names(alert_company, url) -> list[str]:
    """The alert company's leading words that the account spells exactly; [] when it does not."""
    name, words = account(url), _words(alert_company)
    for count in range(len(words), 0, -1):
        lead = words[:count]
        if "".join(lead) == name:
            return [] if count == 1 and (lead[0] in _GENERAL_WORDS or len(name) < 3) else lead
    return []


def _company_named(text, words) -> bool:
    return _contains(_words(text), words)


def agrees(job, result, company_sources=None) -> bool:
    """Conditions 1, 2, 4, 5 and 6 for this fetched Workday posting (condition 3 is the title check).

    ``company_sources``: where the stated company may come from; the usual company evidence by default."""
    from src.enrichment.closed_notice import CLOSED, POSSIBLY_CLOSED
    from src.enrichment.guessed_boards import alert_own_description
    from src.enrichment.staffing_agencies import is_staffing_agency
    from src.enrichment.verified_identity_recovery import supported_specific_posting_key
    from src.verified_posting_identity import ATS_COMPANY_EVIDENCE_SOURCES, workday_posting_scope
    company = job.get("company_name")
    url = getattr(result, "final_url", None) or ""
    lead = account_names(company, url)
    if (not lead or is_staffing_agency(company) or getattr(result, "status", None) != "enriched"
            or getattr(result, "page_state", None) in (CLOSED, POSSIBLY_CLOSED)
            or not workday_posting_scope(url) or not supported_specific_posting_key(url)
            or getattr(result, "company_evidence_conflict", False)):
        return False
    stated = getattr(result, "resolved_company", None)
    if not stated or getattr(result, "resolved_company_source", None) not in (company_sources or ATS_COMPANY_EVIDENCE_SOURCES):
        return False                                 # no company stated by Workday: unclear
    description = str(getattr(result, "description", "") or "")
    if _FOR_A_CLIENT.search(description):
        return False                                 # written for a client: another employer
    full = _words(company)
    named = _company_named(stated, full) or _company_named(description, full)
    stated_words = _words(stated)
    if not (_contains(stated_words, lead) or stated_words and _UNIT_WORDS.issuperset(stated_words)
            # A legal entity under the company's first name ("<Name> Management, Inc."), only when
            # the posting also names the alert's company in full.
            or len(lead) > 1 and _contains(stated_words, lead[:1]) and named):
        return False                                 # names something else: another employer, or unclear
    if (len(lead) == 1 or len(account(url)) <= _SHORT_ACCOUNT) and not named:
        return False
    location, _ = geographic_compatibility(
        job.get("location"), result.resolved_location, result.resolved_location_source, result.description,
        alert_own_description(job))
    return location == "compatible"


def accept(job, result, validation: JobIdentityValidation, company_sources=None) -> JobIdentityValidation:
    """``validation`` accepted when the company name was its only failure and ``agrees`` holds."""
    if not only_the_company_failed(validation) or not agrees(job, result, company_sources):
        return validation
    return with_company_accepted(validation, ACCEPTED)


def accept_board_data(job, posting, validation: JobIdentityValidation) -> JobIdentityValidation:
    """The same rule for a posting read from Workday's own data (the posting check, J-30).

    ``posting`` is the ``boards.Listing`` that Workday returned. Whether it is closed is a separate answer there,
    so it is not a reason to call the posting another company's.
    """
    from src.ats_search.boards import plain
    from src.enrichment.job_description import JobDescriptionResult
    if posting.site != "workday" or not posting.company:
        return validation
    text = plain(posting.description)
    return accept(job, JobDescriptionResult(
        requested_url=posting.url, final_url=posting.url, status="enriched", http_status=200, extraction_method=None,
        description=text, word_count=len(text.split()), error_message=None, resolved_title=posting.title,
        resolved_company=posting.company, resolved_company_source=_WORKDAY_DATA,
        resolved_location=posting.location, resolved_location_source=_WORKDAY_DATA), validation, {_WORKDAY_DATA})


def only_the_company_failed(validation: JobIdentityValidation) -> bool:
    return (not validation.accepted and validation.reason == "company mismatch"
            and (validation.company_similarity or 0.0) < COMPANY_MATCH_THRESHOLD)


def with_company_accepted(validation: JobIdentityValidation, reason: str) -> JobIdentityValidation:
    from dataclasses import replace
    occupation = 0.10 if validation.occupation_match is not False else 0.0
    confidence = (validation.title_similarity or 0.0) * 0.45 + 0.45 + occupation     # the company counts as named
    return replace(validation, accepted=True, confidence=round(confidence, 4), reason=reason)
