"""Descriptions from any other public page of the same job in the search results (December 25, 2026).

The search often returns a readable page of the job on a site that is neither the employer's
nor a job board the app knows: 47 failed jobs of the December 24 run had one that was never
opened. Up to three are read, after the alert's own page, Built In and Dice, for the description
only. The page must show the same job by itself: the full title, the company, the place, a full
description and no closed notice. It is never stored as a job link.

Sites that refuse automatic reading or need an account are never opened, and one refusal ends
the reading of that site for the whole run.
"""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from src.job_domains import THIRD_PARTY_DOMAINS, is_domain_in

OTHER_SITE = "copy_other"
MAX_OTHER_COPIES_READ = 3
# They refuse automatic reading, need an account, or their links act on an alert.
NEVER_READ = THIRD_PARTY_DOMAINS | {
    "careerbuilder.com", "experteer.com", "indeed.com", "jooble.org", "linkedin.com", "monster.com",
    "simplyhired.com", "talent.com", "wellfound.com", "ziprecruiter.com"}
_REFUSED = "_copy_sites_that_refused"


def is_other_site(url) -> bool:
    from src.enrichment.official_job_resolver import ats_type_for_url
    from src.enrichment.retrieval_policy import protected_alert_url
    from src.ui.job_links import login_required_third_party
    try:
        parts = urlsplit(str(url or ""))
        plain = (parts.scheme == "https" and parts.hostname and not parts.username
                 and parts.port in (None, 443) and parts.path.strip("/"))
    except ValueError:
        return False
    return bool(plain and not parts.path.casefold().endswith((".pdf", ".doc", ".docx"))
                and not is_domain_in(url, NEVER_READ) and not ats_type_for_url(url)
                and not login_required_third_party(url) and not protected_alert_url(url))


def _company_words(company) -> list[str]:
    from src.duplicate_jobs import company_key
    return re.findall(r"[a-z0-9]+", company_key(company))


def _text(value) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def links(job, wanted, words) -> list[str]:
    """Search results whose address holds the whole title; those that name the company first."""
    company = _company_words(job.get("company_name"))
    found = {}
    for hit in (job.get("public_search_trace") or {}).get("organic_results", ()):
        url = hit.get("url")
        if not wanted or not is_other_site(url):
            continue
        path = unquote(urlsplit(url).path)
        if wanted <= words(path, None):
            place = _text(path) + " " + _text(hit.get("title"))
            named = bool(company) and ("".join(company) in place.replace(" ", ""))
            found.setdefault(url, not named)
    return sorted(found, key=found.get)[:MAX_OTHER_COPIES_READ]


def _names_company(job, result) -> bool:
    """The page's stated company, or the company's own full name in its text.

    Step's page says "a Beast Industries company". One word alone counts only in the heading.
    """
    from src.enrichment.company_pages import _GENERAL_WORDS, stated_company, without_code
    from src.enrichment.readable_copies import same_company
    # A code in the company's place ("IIIIIIUS") states no company; a leading internal number of the
    # alert's company ("1 DexCom Inc") is not part of its name (J-16).
    stated, alert = stated_company(result), without_code(job.get("company_name"), result)
    if stated and same_company(alert, stated):
        return True
    words = _company_words(alert)
    if not words or _GENERAL_WORDS.issuperset(words):
        return False
    name, headings = f" {' '.join(words)} ", f" {_text(' '.join(result.page_headings))} "
    if len(words) > 1:
        return name in headings or name in f" {_text(result.description)} "
    return not stated and name in headings


def _titles(job, result) -> list[str]:
    from src.enrichment.company_pages import _titles as heading_titles
    from dataclasses import replace
    titles = [result.resolved_title] if result.resolved_title else []
    for heading in (*titles, *heading_titles(job, replace(result, resolved_title=None))):
        # "Data Engineer at Harris Computer": the company and what follows it go.
        titles += [heading, re.split(r"\s+at\s+|\s+@\s+|\s+\|\s+", heading)[0]]
    return titles


def rejection(job, result) -> str:
    """Why this page is not a usable copy of the job, or '' when it is."""
    from src.enrichment.company_pages import _location_problem
    from src.enrichment.job_identity import compare_posting_evidence, same_title_main_words
    from src.enrichment.official_job_resolver import incomplete_description
    if result.status != "enriched":
        return f"not readable ({result.status})"
    if not is_other_site(result.final_url):
        return "the link leads to a site that is not read"
    if result.page_state in ("CLOSED", "POSSIBLY_CLOSED"):
        return "the page says that the job is closed"
    if result.company_evidence_conflict or not _names_company(job, result):
        return "another company, or none shown"
    if compare_posting_evidence(job, result)["requisition_conflict"]:
        return "another requisition"
    title = next((title for title in _titles(job, result) if same_title_main_words(
        job.get("title"), title, (job.get("location"), result.resolved_location))), None)
    if title is None:
        return "another title, or none shown"
    if problem := _location_problem(job, result, title):
        return f"location not confirmed: {problem}"
    return "no full description" if incomplete_description(result) else ""


def refused_sites(client) -> set:
    """Sites that refused once in this run. They are not asked again."""
    refused = getattr(client, _REFUSED, None)
    if refused is None:
        refused = set()
        if hasattr(client, "__dict__"):
            setattr(client, _REFUSED, refused)
    return refused
