"""Job boards inside a company's own careers page (J-09; user approval, December 30, 2026).

Labeled links ("Careers", "Jobs") to a job site are leads already: ``untrusted_ats_links`` in
employer_careers.py. This module adds, only on a careers or job page that is clearly the company's
own, a board loaded by a frame or a script, and a link to a board with any other words.

Such a board is only a lead. It never proves ownership and is never saved; its postings pass the same
title, company, place and closed-job checks and are at most matched, never verified. Addresses are
taken only from the HTML already downloaded: no script or frame is run or requested. The board is
read by the reader that labeled leads use, after them, and only when the job is still not found.
"""
from __future__ import annotations

import re
import time
from urllib.parse import parse_qsl, urljoin, urlsplit

from bs4 import BeautifulSoup

LEADS = "embedded_ats_leads"      # run-local, on the job; taken once, by ``candidates``
INSIDE, LINKED = "job_board_found_inside_the_page", "job_board_linked_from_the_page"
READ, NOT_READ = "job_board_from_the_page_read", "job_board_from_the_page_not_read"

# --- The company's name in the registered domain ------------------------------------------------
# No domain list is downloaded: an ending that is not listed here is not certain, and gives no name.

# Endings of three or more letters are registered directly, except these.
_OTHER_ENDINGS = frozenset({"aero", "arpa", "coop", "int", "mil", "museum", "name", "post", "pro", "tel"})
_COUNTRY_DIRECT = frozenset({"ai", "au", "ca", "co", "de", "eu", "fr", "ie", "in", "io", "me", "nl", "nz", "tv", "uk", "us"})
_COUNTRY_SECOND = {
    "uk": {"co", "org", "ltd", "plc", "me"}, "au": {"com", "net", "org"}, "nz": {"co", "net", "org"},
    "in": {"co", "net", "org"}, "za": {"co"}, "jp": {"co"}, "kr": {"co"}, "il": {"co"}, "co": {"com"},
    "br": {"com"}, "mx": {"com"}, "ar": {"com"}, "sg": {"com"}, "hk": {"com"}, "tw": {"com"}, "cn": {"com"},
    "my": {"com"}, "ph": {"com"}, "tr": {"com"}}
# Under a country ending these are never a company's own name.
_SECOND_WORDS = frozenset({
    "com", "net", "org", "edu", "gov", "ltd", "plc", "web", "biz", "info", "nom", "firm", "gen", "ind", "sch", "mil",
    "nhs", "police", "asso", "gouv", "govt", "off", "its", "priv", "asn", "fed", "nsn", "dni", "isa", "kids"})
# Anyone can publish under these, or register a name under them.
_SHARED = frozenset({
    "wixsite.com", "github.io", "gitlab.io", "netlify.app", "vercel.app", "pages.dev", "workers.dev", "web.app",
    "firebaseapp.com", "herokuapp.com", "webflow.io", "squarespace.com", "weebly.com", "wordpress.com", "blogspot.com",
    "myshopify.com", "notion.site", "sites.google.com", "godaddysites.com", "azurewebsites.net", "cloudfront.net",
    "amazonaws.com", "onrender.com", "framer.website", "framer.app", "carrd.co", "strikingly.com", "hs-sites.com",
    "hubspotpagebuilder.com", "wpengine.com", "wpcomstaging.com", "myportfolio.com", "tumblr.com", "medium.com",
    "substack.com", "linktr.ee", "bubbleapps.io", "softr.app", "replit.app", "fly.dev", "glitch.me", "surge.sh",
    "jimdosite.com", "us.com", "uk.com", "eu.com", "de.com", "co.com", "br.com", "cn.com", "jpn.com", "za.com",
    "ru.com", "sa.com", "gr.com", "africa.com", "gb.net", "uk.net", "se.net", "hu.net", "jp.net", "in.net", "ae.org",
    "us.org", "com.de"})


def _host(url) -> str:
    try:
        return (urlsplit(str(url or "")).hostname or "").casefold().rstrip(".")
    except ValueError:
        return ""


def registered_name(url) -> str:
    """The name in the registered domain ("acme" for careers.acme.co.uk), or "" when it is not certain.

    Never a subdomain, a path or a query. Only a hint for finding a lead: never saved, never
    ownership evidence. ``company_pages._site_name`` answers another question and stays as it is.
    """
    labels = _host(url).split(".")
    if len(labels) < 2 or any(".".join(labels[-count:]) in _SHARED for count in (2, 3)):
        return ""
    ending, second = labels[-1], labels[-2]
    if len(ending) >= 3:
        name = second if ending.isalpha() and ending not in _OTHER_ENDINGS else ""
    elif second in _COUNTRY_SECOND.get(ending, ()):
        name = labels[-3] if len(labels) >= 3 and labels[-3] != "www" else ""
    else:
        # Two letters under a country ending are often a state or a category: k12.ca.us, ac.uk.
        name = second if ending in _COUNTRY_DIRECT and len(second) > 2 and second not in _SECOND_WORDS else ""
    return "" if name.startswith("xn--") else re.sub(r"[^a-z0-9]", "", name)


# --- The company's own careers page -------------------------------------------------------------

_CAREERS_WORDS = frozenset({"career", "careers", "job", "jobs", "opening", "openings", "position", "positions",
                            "vacancy", "vacancies", "employment", "hiring"})
_CAREERS_PATHS = frozenset({"join-us", "join-our-team", "work-with-us"})


def _careers_address(url) -> bool:
    """A careers or job page by its address; never a home page."""
    from src.enrichment.employer_careers import _site_path, is_other_kind_of_page
    if is_other_kind_of_page(url):
        return False
    path = [part.casefold() for part in _site_path(url) if part]
    words = {word for part in path for word in re.split(r"[^a-z0-9]+", part)}
    return bool(_CAREERS_WORDS & words or _CAREERS_PATHS & set(path) or _CAREERS_WORDS & set(_host(url).split(".")[:-2]))


def clearly_the_companys_careers_page(company, soup, url) -> bool:
    """The title names the full company, and the site's own name starts with the company's first word."""
    from src.duplicate_jobs import company_key
    from src.enrichment.company_pages import _GENERAL_WORDS
    from src.enrichment.employer_careers import PARENT_PROBE_STOP_WORDS, excluded_corporate_lead, public_https_url
    from src.enrichment.job_identity import employer_name_comparison_key
    from src.enrichment.official_job_resolver import ats_type_for_url
    from src.verified_posting_identity import is_shared_recruiting_platform
    words = company_key(company).split()
    if (not words or words[0] in _GENERAL_WORDS or words[0] in PARENT_PROBE_STOP_WORDS or not public_https_url(url)
            or excluded_corporate_lead(url) or ats_type_for_url(url) or is_shared_recruiting_platform(url)
            or not _careers_address(url)):
        return False
    site = registered_name(url)
    if not (site.startswith(words[0]) if len(words[0]) >= 4 else site == words[0]):
        return False
    heading = next((tag for tag in soup.find_all("title") if tag.find_parent("svg") is None), None)
    title = employer_name_comparison_key(heading.get_text(" ", strip=True) if heading else "").split()
    return any(title[at:at + len(words)] == words for at in range(len(title)))


# --- The board an address names ------------------------------------------------------------------

def board_named(url):
    """(provider, account, region, readable) when the address names exactly one account of a known job
    site, else None. Sign-in and application addresses name none."""
    from src.ats_search import boards
    from src.enrichment.ats.careerplug import tenant_host
    from src.enrichment.ats.manatal import company_slug
    from src.enrichment.employer_careers import _TENANT_API, excluded_corporate_lead, lead_region, public_https_url
    from src.enrichment.retrieval_policy import classify_blocked_destination
    from src.verified_posting_identity import recruitment_scope
    if not public_https_url(url) or excluded_corporate_lead(url) or classify_blocked_destination(url):
        return None
    parts = urlsplit(url)
    steps = {part.casefold() for part in parts.path.split("/")}
    if "job_app" in steps or steps & {"login", "signin", "sign_in", "sign-in"} or (
            "apply" in steps and "jobs" in steps):
        return None
    if len({value for key, value in parse_qsl(parts.query) if key.casefold() == "for"}) > 1:
        return None
    if tenant_host(url) or company_slug(url):
        provider, account = recruitment_scope(url)
        return (provider, account, "", True) if account else None
    named = boards.named(url)              # exact board addresses only, never a site's assets or API paths
    if named is None or not named.tenant:
        return None
    provider, account = recruitment_scope(url)
    if account == "embed":                 # Greenhouse: the account is in ?for=
        account = named.tenant.removeprefix("eu/").casefold()
    if provider != named.site or not account:
        return None
    # The lead code asks Lever's standard API; an account of its European site is another account there.
    readable = provider in _TENANT_API and not (provider == "lever" and named.tenant.startswith("eu/"))
    return provider, account, lead_region(provider, url), readable


def _boards_in(soup, base_url):
    """[(address, board, how)] in document order: frames and scripts by ``src``, links whatever their words."""
    found = []
    for element in soup.find_all(["a", "iframe", "frame", "script"]):
        target = element.get("href" if element.name == "a" else "src")
        if not target:
            continue
        try:
            address = urljoin(base_url, target)
            board = board_named(address)
        except ValueError:
            continue                       # a malformed address names nothing
        if board:
            found.append((address, board, LINKED if element.name == "a" else INSIDE))
    return found


# --- The leads of one job ------------------------------------------------------------------------

def _site(provider) -> str:
    from src.run_summary import BOARD_NAMES
    return BOARD_NAMES.get(provider, provider)


def _trace(job, **event) -> None:
    job.setdefault("employer_discovery_trace", []).append(event)


def record(job, pages) -> None:
    """Note the boards on these already downloaded pages. No request is made."""
    from src.enrichment.employer_careers import untrusted_ats_links
    from src.enrichment.official_job_resolver import KNOWN_ATS_DOMAINS
    leads = job.setdefault(LEADS, {})
    for html, url in pages:
        lowered = (html or "").casefold()
        if not any(domain in lowered for domain in KNOWN_ATS_DOMAINS):
            continue
        soup = BeautifulSoup(html, "html.parser")
        if not clearly_the_companys_careers_page(job.get("company_name"), soup, url):
            continue
        labeled = {(provider, account, region) for _, provider, account, region in untrusted_ats_links(html, url)}
        for address, (provider, account, region, readable), how in _boards_in(soup, url):
            key = (provider, account, region)
            if key in labeled:
                continue                   # a labeled lead already, exactly as today
            lead = dict(url=address, provider=provider, tenant=account, region=region, published_on=url,
                        readable=readable)
            if key not in leads:
                _trace(job, url=address, reason=how, provider=provider, published_on=url,
                       detail=f"{_site(provider)}, on the company's own careers page at {_host(url)}; only a lead, "
                              "never proof of the employer")
            # The same choice whatever the order of the pages.
            leads[key] = min(leads.get(key, lead), lead, key=lambda one: (one["url"], one["published_on"]))


def not_needed(job) -> None:
    """The job was settled without these leads."""
    for lead in _taken(job):
        _trace(job, url=lead["url"], reason=NOT_READ, provider=lead["provider"],
               detail=f"{_site(lead['provider'])}: not needed, today's other leads settled this job's search")


def _taken(job) -> list[dict]:
    """The new leads of the whole job, once, in a fixed order; none that a labeled lead already names."""
    labeled = {(lead["provider"], lead["tenant"], lead["region"]) for lead in job.get("untrusted_ats_leads") or ()}
    return [lead for key, lead in sorted((job.pop(LEADS, None) or {}).items(), key=lambda item: tuple(map(str, item[0])))
            if key not in labeled]


def _refused(guard) -> tuple:
    """Requests this run did not send to a paused site, and its "too many requests" answers."""
    return (sum(guard.not_sent.values()), guard.total) if guard is not None else ()


def candidates(job, client, *, deadline=None) -> list:
    """The postings on the new boards that may be this job; one read of each board.

    Counted over the whole job, labeled leads included: with more than two boards, or one name in two
    regions, every new lead is dropped. The labeled ones were read before, exactly as today.
    """
    from src.enrichment import employer_careers as careers
    from src.enrichment.host_pauses import guard_of
    new = _taken(job)
    if not new:
        return []
    known = job.setdefault("untrusted_ats_leads", [])
    boards = {(lead["provider"], lead["tenant"], lead["region"]) for lead in (*known, *new)}

    def unread(lead, why):
        _trace(job, url=lead["url"], reason=NOT_READ, provider=lead["provider"], detail=f"{_site(lead['provider'])}: {why}")
    if careers.too_many_or_conflicting(boards):
        for lead in new:
            unread(lead, "more than two boards for this job, or one name in two regions; no new one is read")
        return []
    found, guard = [], guard_of(client)
    for lead in new:
        if not lead["readable"]:
            unread(lead, "recorded only, this kind of lead is not read on this site")
            continue
        if deadline is not None and time.monotonic() >= deadline:
            unread(lead, "this job's time was over")
            continue
        entry = {name: lead[name] for name in ("url", "provider", "tenant", "region", "published_on")} | {"pursued": True}
        known.append(entry)                # published by the company's page, like a labeled lead; never verified
        refused = _refused(guard)
        postings = careers._untrusted_tenant_candidates(job, client, entry, job["employer_discovery_trace"], deadline)
        if _refused(guard) != refused:
            unread(lead, "the job site is paused (too many requests), so its board could not be read now")
            continue
        _trace(job, url=lead["url"], reason=READ, provider=lead["provider"], candidates_found=len(postings),
               detail=f"{_site(lead['provider'])}: " + ("each posting is checked next" if postings else
                                                        "no posting like this job, or the site gave no answer"))
        found.extend(postings)
    return found
