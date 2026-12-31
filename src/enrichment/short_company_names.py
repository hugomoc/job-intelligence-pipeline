"""A posting that states a shorter company name, on the job board of the company's own website (J-29).

User approval, December 31, 2026. In the run of December 30 the right Ashby posting was refused because it
states only the first word of the company's name. A shorter name is accepted only when all of these hold,
and then only as matched, never verified:

1. The job board (the job site, its account and its region) is linked from the company's own website, the one
   that JobRight names (``named_careers_page``), and that website names the alert's company in full.
2. The stated name is the leading distinctive words of the alert's company (J-15), never a general word alone.
3. The title is the same job (today's title rules, in ``validate_job_identity``).
4. The place is confirmed by the rules for a page of the company's own site. A missing place is not proof.
5. The posting is open, is one exact posting on that board, and was not written for another employer.

Staffing agencies get no exception. Nothing here opens a page. The save reads the same rule again.
"""
from __future__ import annotations

from dataclasses import dataclass

from src.enrichment.job_identity import JobIdentityValidation

ACCEPTED = "identity accepted: a shorter company name, on the job board that the company's own website links to"


@dataclass(frozen=True)
class LinkedBoard:
    """One company's account on a job site, and the page of the company's website that links to it."""
    website: str
    published_on: str
    provider: str
    account: str
    region: str


def agrees(job, result, linked: LinkedBoard | None) -> bool:
    """Conditions 1, 2, 4 and 5 for this fetched posting (condition 3 is the title check)."""
    from src.enrichment.closed_notice import CLOSED, POSSIBLY_CLOSED
    from src.enrichment.company_pages import _location_problem, leading_name
    from src.enrichment.named_careers_page import _board
    from src.enrichment.named_website import organization_site
    from src.enrichment.staffing_agencies import is_staffing_agency
    from src.enrichment.verified_identity_recovery import supported_specific_posting_key
    from src.enrichment.workday_names import _FOR_A_CLIENT
    from src.verified_posting_identity import ATS_COMPANY_EVIDENCE_SOURCES
    if linked is None or result is None or result.status != "enriched" or is_staffing_agency(job.get("company_name")):
        return False
    site, url = organization_site(linked.website), result.final_url or ""
    return bool(
        site and organization_site(linked.published_on) == site
        and _board(url) == (linked.provider, linked.account, linked.region) and supported_specific_posting_key(url)
        and result.page_state not in (CLOSED, POSSIBLY_CLOSED)
        and not result.company_evidence_conflict and result.resolved_company_source in ATS_COMPANY_EVIDENCE_SOURCES
        and leading_name(job.get("company_name"), result.resolved_company)
        and not _FOR_A_CLIENT.search(result.description or "")
        and not _location_problem(job, result, result.resolved_title or ""))


def accept(job, result, validation: JobIdentityValidation, linked: LinkedBoard | None) -> JobIdentityValidation:
    """``validation`` accepted when the company name was its only failure and ``agrees`` holds."""
    from src.enrichment.workday_names import only_the_company_failed, with_company_accepted
    if linked is None or not only_the_company_failed(validation) or not agrees(job, result, linked):
        return validation
    return with_company_accepted(validation, ACCEPTED)
