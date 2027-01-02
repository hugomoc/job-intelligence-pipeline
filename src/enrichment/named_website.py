"""The company website that JobRight names, as evidence of which site belongs to the company (J-22).

User approval, December 30, 2026. JobRight's page has JobPosting data, and its hiringOrganization
names the company's website in ``sameAs``. The search often opens the right posting on that site and
drops it, because nothing on the page proves whose site it is. After the alert page is read, the
postings already read for the job are checked again with that website. Nothing is requested here.

The website never proves ownership: a posting found this way is matched, never verified, and it gives
no posting key and no employer provenance. The page itself must still show the same job: the company,
the full title, the place, an open page, a full description, no other requisition and an address of
one posting. The save guard repeats these checks on the fetched page (``rejection``).
"""
from __future__ import annotations

import ipaddress
import re
from urllib.parse import parse_qsl, unquote, urlsplit

from src.job_domains import is_domain_in

SOURCE = "named_website"          # official_url_source of a posting found on that website

# Pages whose JobPosting data may name the company's website.
_NAMED_BY = frozenset({"jobright.ai"})

# Never a company's own website, next to the job sites and aggregators the app already lists.
_JOB_SITES = frozenset({
    "adp.com", "applicantpro.com", "applicantstack.com", "atsondemand.com", "bullhornstaffing.com", "careerbuilder.com",
    "catsone.com", "clearcompany.com", "comeet.com", "governmentjobs.com", "jobs.gusto.com", "hirebridge.com",
    "isolvedhire.com", "jobscore.com", "jobvite.com", "jooble.org", "monster.com", "myworkday.com", "oraclecloud.com",
    "otta.com", "paycomonline.net", "paylocity.com", "personio.com", "personio.de", "polymer.co", "recruitee.com",
    "recruiterbox.com", "simplyhired.com", "successfactors.com", "taleo.net", "trinethire.com", "ukg.com",
    "ultipro.com", "usajobs.gov", "wellfound.com", "workable.com", "ycombinator.com", "zohorecruit.com"})
_SOCIAL = frozenset({
    "bsky.app", "crunchbase.com", "discord.com", "discord.gg", "facebook.com", "fb.com", "github.com", "instagram.com",
    "linkedin.com", "medium.com", "pinterest.com", "reddit.com", "substack.com", "t.me", "threads.net", "tiktok.com",
    "tumblr.com", "twitter.com", "wikidata.org", "wikipedia.org", "x.com", "xing.com", "yelp.com", "youtube.com"})
_SHORTENERS = frozenset({
    "aka.ms", "bit.ly", "buff.ly", "cutt.ly", "goo.gl", "is.gd", "lnkd.in", "ow.ly", "rb.gy", "rebrand.ly", "shorturl.at",
    "t.co", "t.ly", "tiny.cc", "tinyurl.com", "linktr.ee"})
# Anyone can publish under these addresses.
_SHARED = frozenset({
    "azurewebsites.net", "amazonaws.com", "blogspot.com", "carrd.co", "cloudfront.net", "docs.google.com",
    "firebaseapp.com", "fly.dev", "framer.app", "framer.website", "github.io", "gitlab.io", "godaddysites.com",
    "herokuapp.com", "hs-sites.com", "myshopify.com", "netlify.app", "notion.site", "notion.so", "onrender.com",
    "pages.dev", "sites.google.com", "squarespace.com", "strikingly.com", "vercel.app", "web.app", "webflow.io",
    "weebly.com", "wixsite.com", "wordpress.com", "workers.dev"})

# Names in front of a company's domain that only say what the site is for.
_SERVICE_WORDS = frozenset({
    "www", "www2", "www3", "career", "careers", "job", "jobs", "apply", "talent", "hiring", "recruiting", "recruitment",
    "employment", "opportunities", "search", "en", "us", "usa"})
# Second names under a country ending that belong to no company: co.uk, com.au, ca.us.
_CATEGORIES = frozenset({
    "ac", "asn", "co", "com", "edu", "gob", "gouv", "gov", "govt", "id", "info", "ltd", "me", "mil", "ne", "net",
    "nhs", "nom", "or", "org", "plc", "sch", "web"})


def _is_public_suffix(labels) -> bool:
    """No company's own name: one label, or a category under a country ending. No list is downloaded."""
    if len(labels) < 2:
        return True
    second, ending = labels[-2:]
    return len(labels) == 2 and len(ending) == 2 and (second in _CATEGORIES or ending == "us" and len(second) == 2)


def organization_site(url) -> str:
    """The part of an address that belongs to one organization, or '' when it is no company's website.

    careers.weill.cornell.edu and jobs.weill.cornell.edu are weill.cornell.edu. Only names that say what
    a site is for are left out, so cornell.edu, another school and a public suffix stay different.
    """
    from src.enrichment.employer_careers import excluded_corporate_lead
    from src.enrichment.official_job_resolver import ats_type_for_url
    from src.ui.job_links import login_required_third_party
    from src.verified_posting_identity import is_shared_recruiting_platform
    text = url.strip() if isinstance(url, str) else ""
    if not text or re.search(r"\s", text):
        return ""
    text = text if re.match(r"[a-z][a-z0-9+.-]*:", text, re.I) and "://" in text else f"https://{text}"
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").encode("idna").decode("ascii").casefold().rstrip(".")
        if parts.scheme.casefold() not in ("http", "https") or parts.username or parts.password or (
                parts.port not in (None, 80, 443)):
            return ""
    except ValueError:
        return ""
    labels = host.split(".")
    if _is_public_suffix(labels) or not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label) for label in labels):
        return ""
    try:
        ipaddress.ip_address(host)
        return ""
    except ValueError:
        pass
    address = f"https://{host}/"
    if (is_domain_in(address, _JOB_SITES | _SOCIAL | _SHORTENERS | _SHARED) or excluded_corporate_lead(address)
            or ats_type_for_url(address) or is_shared_recruiting_platform(address) or login_required_third_party(address)):
        return ""
    while _SERVICE_WORDS.issuperset(labels[0].split("-")) and not _is_public_suffix(labels[1:]):
        labels = labels[1:]
    return ".".join(labels)


def websites_named_by(soup, page_url) -> tuple[str, ...]:
    """What JobRight's JobPosting data gives as the hiring company's website. Never read on another site."""
    if not is_domain_in(page_url, _NAMED_BY):
        return ()
    from src.enrichment.job_description import job_posting_nodes
    found = []
    for node in job_posting_nodes(soup):
        organization = node.get("hiringOrganization")
        named = organization.get("sameAs") if isinstance(organization, dict) else None
        found += [one.strip() for one in (named if isinstance(named, list) else [named])
                  if isinstance(one, str) and one.strip()]
    return tuple(dict.fromkeys(found))[:10]


def company_website(result) -> str:
    """The one website that this alert page names for the company, or ''. Two companies' sites name none."""
    usable = {organization_site(url): url for url in reversed(getattr(result, "named_company_websites", ()) or ())}
    usable.pop("", None)
    return next(iter(usable.values())) if len(usable) == 1 else ""


_POSTING_NUMBER = re.compile(r"(?!(?:19|20)\d\d$)(?:[a-z]{1,4}[-_]?)?\d{4,}", re.I)      # never a year


def _one_posting(job, url) -> bool:
    """The address names one exact posting, never a list. One that the app does not know needs the posting's
    number as its own folder and the job's title: /corporate-careers/jr-46575/data-engineer/."""
    from src.enrichment.company_pages import COMPANY_SITE, _LIST_PARAMETERS, _LIST_PATHS, _LIST_WORDS, same_page_key
    from src.enrichment.employer_careers import is_other_kind_of_page
    from src.enrichment.job_identity import same_title_main_words
    if same_page_key(job.get("company_name"), COMPANY_SITE, url):
        return True
    parts = urlsplit(str(url or ""))
    folders = [unquote(part).casefold() for part in parts.path.split("/") if part]
    names = {name.casefold() for name, _ in parse_qsl(parts.query, keep_blank_values=True)}
    return bool(parts.scheme == "https" and folders and not is_other_kind_of_page(url) and any(map(_POSTING_NUMBER.fullmatch, folders))
                and _LIST_PATHS.isdisjoint(folders) and _LIST_PARAMETERS.isdisjoint(names)
                and not _LIST_WORDS.search(folders[-1])
                and any(same_title_main_words(job.get("title"), re.sub(r"[-_]+", " ", folder)) for folder in folders))


def _names_the_company(job, result) -> bool:
    """The page itself says whose job it is: a wrong website in JobRight's data is never enough."""
    from src.enrichment.company_pages import site_match
    from src.enrichment.other_copies import _names_company
    return _names_company(job, result) or site_match(job.get("company_name"), result.final_url, result) == "full"


def rejection(job, result, website) -> str:
    """Why this page is not the job's posting on ``website``, or '' when it is."""
    from src.enrichment.company_pages import _location_problem, _titles, stated_company, without_code
    from src.enrichment.job_identity import compare_posting_evidence, same_title_main_words
    from src.enrichment.official_job_resolver import incomplete_description
    from src.enrichment.readable_copies import same_company
    from src.verified_posting_identity import fetched_posting_identifier_conflict, posting_urls_equivalent
    if result is None or result.status != "enriched":
        return "not readable"
    site = organization_site(website)
    if not site or urlsplit(str(result.final_url or "")).scheme != "https" or organization_site(result.final_url) != site:
        return "not on the company website that JobRight names"
    if not _one_posting(job, result.final_url) or fetched_posting_identifier_conflict(result.final_url, result):
        return "the address is not one exact posting"
    # The resolver's rule, with (Multiple-Openings) and %28Multiple-Openings%29 read as the same address.
    if result.canonical_url and not posting_urls_equivalent(
            unquote(result.final_url), unquote(result.canonical_url), result.resolved_job_id):
        return "the page's own address names another posting"
    if result.page_state in ("CLOSED", "POSSIBLY_CLOSED"):
        return "the page says that the job is closed"
    stated = stated_company(result)
    if result.company_evidence_conflict or (
            stated and not same_company(without_code(job.get("company_name"), result), stated)):
        return "the page names another company"
    if not _names_the_company(job, result):
        return "the page does not name the company"
    if compare_posting_evidence(job, result)["requisition_conflict"]:
        return "another requisition"
    title = next((title for title in _titles(job, result) if same_title_main_words(
        job.get("title"), title, (job.get("location"), result.resolved_location))), None)
    if title is None:
        return "another title, or none shown"
    if problem := _location_problem(job, result, title):
        return f"location not confirmed: {problem}"
    return "no full description" if incomplete_description(result) else ""


def _pages_already_read(job, client, site) -> list:
    """This job's pages on ``site`` that the run holds: the refused postings, and the search results that
    were opened only as a lead to the company ("unsupported posting path"). Nothing is requested."""
    from src.enrichment import company_pages
    from src.enrichment.job_description import extract_job_description_from_html
    found = [result for result in job.get(company_pages._KEPT, ()) if organization_site(result.final_url) == site]
    held = {company_pages._posting_key(result.final_url) for result in found}
    opened = getattr(client, "_employer_public_pages", None) or {}
    for hit in (job.get("public_search_trace") or {}).get("organic_results") or ():
        url = str(hit.get("url") or "")
        response = opened.get(url)
        if response is None or response.status_code != 200 or organization_site(url) != site or (
                company_pages._posting_key(url) in held) or not _one_posting(job, url):
            continue
        held.add(company_pages._posting_key(url))
        found.append(extract_job_description_from_html(
            requested_url=url, final_url=str(response.url), http_status=200, html_text=response.text))
    return found


def matched_posting(job, website, alert=None, client=None):
    """The one page already read for this job that is its posting on ``website``, as a matched posting.

    None without exactly one: two open postings that both pass are never guessed between.
    """
    from datetime import datetime, timezone
    from src.enrichment import company_pages, retrieval_diagnostics
    from src.enrichment.job_identity import JobIdentityValidation, conflicting_requisitions
    from src.enrichment.official_job_resolver import OFFICIAL_MATCHED_UNVERIFIED, OfficialJobResolutionResult
    site, accepted = organization_site(website), {}
    for result in _pages_already_read(job, client, site) if site else ():
        reason = rejection(job, result, website)
        if not reason and alert is not None and conflicting_requisitions(alert, result):
            reason = "another requisition than the alert's own page"
        retrieval_diagnostics.record(
            job, stage="named_website", url=result.final_url, result=result, method="already_read",
            identity="rejected: " + reason if reason else f"accepted: same job, on {site}, the website that JobRight names")
        if not reason:
            accepted.setdefault(company_pages.posting_identity(result), result)
    if len(company_pages.different_postings(accepted)) != 1:
        return None
    result = next(iter(accepted.values()))
    reason = (f"same company, title and place on {site}, the company website that JobRight names; "
              "employer ownership not independently established")
    return OfficialJobResolutionResult(
        status=OFFICIAL_MATCHED_UNVERIFIED, official_job_url=None, official_url_source=SOURCE,
        official_url_resolved_at=datetime.now(timezone.utc), official_url_confidence=0.9,
        official_url_validation_reason=reason, resolved_title=result.resolved_title,
        resolved_company=result.resolved_company, resolved_location=result.resolved_location,
        stated_location=result.stated_location, description_result=result,
        identity_validation=JobIdentityValidation(
            accepted=True, confidence=0.9, title_similarity=1.0, occupation_match=None, reason=reason,
            company_similarity=1.0 if company_pages.stated_company(result) else None, location_compatibility="compatible", location_reason="checked on the page"),
        named_website=website)


def covers(resolution, update) -> bool:
    """``update`` is the very page of this matched posting."""
    fetched = getattr(resolution, "description_result", None)
    return bool(getattr(resolution, "named_website", None) and fetched is not None and update is not None
                and fetched.final_url == update.final_url and fetched.description == update.description)
