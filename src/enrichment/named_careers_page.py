"""The careers page of the company website that JobRight names, as the way to the company's job site (J-22).

User approval, December 30, 2026, with the part of J-09 that it needs. When no posting that was read
is on that website (``named_website``), its careers page is read in place of guessed company addresses.
A job site it uses is only a lead: a link with careers words on any of these pages, and on a careers
page also a board in a frame or script, or a link with any other words. Addresses are taken from the
HTML only: no script or frame is run or requested. The lead's postings pass the unchanged title,
company, place and closed-job checks, and are matched at most, never verified.

Bounds (those of J-09 stay: no crawler, no Workday leads, no new readers): this website only, its named
page and the careers pages that page or the search shows, at most ``MAX_PAGES`` requests; pages the run
already has are not asked again; one read of each job site's list, by the reader that labelled links use;
the job's own time limit and the run's pauses.
"""
from __future__ import annotations

import re
from dataclasses import replace
from urllib.parse import parse_qsl, urljoin, urlsplit

from bs4 import BeautifulSoup

from src.enrichment.named_website import _POSTING_NUMBER, organization_site

MAX_PAGES = 3
_REFUSED = (401, 403, 429)
_CAREERS_WORDS = frozenset({"career", "careers", "job", "jobs", "opening", "openings", "position", "positions", "vacancy",
                            "vacancies", "employment", "hiring"})
_CAREERS_PATHS = frozenset({"join-us", "join-our-team", "work-with-us", "work-here"})


def _careers_address(url) -> bool:
    """A careers or job page by its address: careers.acme.com, or acme.com/about/careers.html."""
    from src.enrichment.employer_careers import _site_path, is_other_kind_of_page
    if is_other_kind_of_page(url):
        return False
    path = [part.casefold() for part in _site_path(url) if part]
    words = {word for part in path for word in re.split(r"[^a-z0-9]+", part)}
    return bool(_CAREERS_WORDS & words or _CAREERS_PATHS & set(path)
                or _CAREERS_WORDS & set((urlsplit(url).hostname or "").casefold().split(".")[:-2]))


def _one_job(url) -> bool:
    """A page with a posting's number is one job, not the way to the job site."""
    return any(map(_POSTING_NUMBER.fullmatch, urlsplit(url).path.split("/")))


def _names_the_company(company, soup, url) -> bool:
    """The page's title, heading or site name is the company's, or its address carries the name: a wrong
    website in JobRight's data gives no lead, even when its text mentions the company."""
    from src.enrichment.company_pages import _GENERAL_WORDS, site_match
    from src.enrichment.other_copies import _company_words, _text
    if site_match(company, url):
        return True
    words = _company_words(company)
    if not words or _GENERAL_WORDS.issuperset(words):
        return False
    site_name = soup.find("meta", property="og:site_name")
    headings = [tag.get_text(" ", strip=True) for tag in (soup.title, *soup.find_all("h1")[:3]) if tag is not None]
    shown = f" {_text(' '.join([*headings, str(site_name.get('content') or '') if site_name else '']))} "
    return f" {' '.join(words)} " in shown


def _board(url):
    """(provider, account, region) when an address names one company's account on a known job site."""
    from src.ats_search import boards
    from src.enrichment.ats.careerplug import tenant_host
    from src.enrichment.ats.manatal import company_slug
    from src.enrichment.employer_careers import excluded_corporate_lead, lead_region, public_https_url
    from src.enrichment.retrieval_policy import classify_blocked_destination
    from src.verified_posting_identity import recruitment_scope
    if not public_https_url(url) or excluded_corporate_lead(url) or classify_blocked_destination(url):
        return None
    # ``boards.named`` knows exact board addresses, never a job site's own home page or its files.
    if not (tenant_host(url) or company_slug(url)) and (boards.named(url) is None or not boards.named(url).tenant):
        return None
    provider, account = recruitment_scope(url)
    if provider == "greenhouse" and account == "embed":
        accounts = {value.casefold() for name, value in parse_qsl(urlsplit(url).query) if name == "for"}
        account = accounts.pop() if len(accounts) == 1 else ""
    if provider in ("", "host", "shared_platform") or not account:
        return None
    region = lead_region(provider, url)
    return None if region is None else (provider, account, region)


def _read(soup, url, site):
    """This page's boards {key: address}, its own careers links, and its links to a job site not known here."""
    from src.enrichment.employer_careers import _CAREERS_LINK_LABEL, excluded_corporate_lead, is_other_kind_of_page
    careers_page = _careers_address(url)
    found, labelled, addressed, unknown = {}, [], [], []
    for element in soup.find_all(["a", "iframe", "frame", "script"]):
        target = element.get("href" if element.name == "a" else "src")
        if not target:
            continue
        try:
            address = urljoin(url, target).partition("#")[0]
            words = bool(element.name == "a" and _CAREERS_LINK_LABEL.search(element.get_text(" ", strip=True)))
            if (careers_page or words) and (key := _board(address)):
                found.setdefault(key, address)
                continue
            if element.name != "a" or not address.startswith(("https://", "http://")):
                continue
            if organization_site(address) == site:
                if not is_other_kind_of_page(address) and not _one_job(address):
                    if words:
                        labelled.append(address)
                    elif _careers_address(address):
                        addressed.append(address)
            elif words and not excluded_corporate_lead(address):
                unknown.append(address)
        except ValueError:
            continue                       # a malformed address names nothing
    return found, labelled + addressed, unknown


def _leads(job, client, website, deadline) -> dict:
    """{(provider, account, region): lead} that the website's pages name."""
    from src.enrichment import company_pages
    from src.enrichment.employer_careers import PublicPages, excluded_corporate_lead
    trace, site = job.setdefault("employer_discovery_trace", []), organization_site(website)
    pages = PublicPages(client, trace, limit=MAX_PAGES, deadline=deadline, excluded_url=excluded_corporate_lead)
    parts = urlsplit(website if "://" in website else f"https://{website}")
    start = f"https://{parts.hostname}{parts.path or '/'}" + (f"?{parts.query}" if parts.query else "")
    searched = [str(hit.get("url") or "") for hit in (job.get("public_search_trace") or {}).get("organic_results") or ()]
    # A careers page of this website that the search returned: usually read already in this run.
    queue = [url for url in searched
             if organization_site(url) == site and _careers_address(url) and not _one_job(url)][:2] + [start]
    # A page that was opened as a possible posting and refused is not requested a second time.
    seen = {str(result.final_url or "").rstrip("/") for result in job.get(company_pages._KEPT, ())} - {start.rstrip("/")}
    asked, named, unknown = 0, False, []
    while queue and asked < MAX_PAGES:
        url = queue.pop(0)
        if (key := url.rstrip("/")) in seen:
            continue
        seen.add(key)
        asked += 1
        before = len(trace)
        response = pages.get(url, allowed_url=lambda address: organization_site(address) == site)
        if response is None:
            if any(event.get("http_status") in _REFUSED for event in trace[before:]):
                break                      # the site refused: it is not asked another way
            continue
        final = str(response.url)
        soup = BeautifulSoup(response.text, "html.parser")
        named = named or _names_the_company(job.get("company_name"), soup, final)
        found, links, elsewhere = _read(soup, final, site)
        unknown += elsewhere
        if found and named:
            for (provider, account, region), address in found.items():
                trace.append(dict(url=address, reason="job_site_on_the_named_website", provider=provider,
                                  published_on=final, detail="on the website that JobRight names; only a lead, "
                                                             "never proof of the employer"))
            return {key: dict(url=address, provider=key[0], tenant=key[1], region=key[2], published_on=final,
                              pursued=True) for key, address in found.items()}
        if not _careers_address(final):    # one step from the named page; careers pages are not crawled
            queue = [link for link in dict.fromkeys(links) if link.rstrip("/") not in seen] + queue
    for address in list(dict.fromkeys(unknown))[:2]:
        trace.append(dict(url=address, reason="job_site_not_known_here",
                          detail="a careers link of the website that JobRight names; not opened"))
    return {}


def _linked_board(website, lead):
    from src.enrichment.short_company_names import LinkedBoard
    return LinkedBoard(website, lead["published_on"], lead["provider"], lead["tenant"], lead["region"])


def _refused_for_a_shorter_name(job, key) -> bool:
    """A posting of this board was read earlier in the run and refused, and it states a shorter company name."""
    from src.enrichment.company_pages import leading_name
    return any(not entry.get("accepted") and _board(entry.get("url")) == key
               and leading_name(job.get("company_name"), entry.get("resolved_company"))
               for entry in job.get("candidate_validation_trace") or ())


def matched_posting(job, client, website, *, deadline):
    """The job's posting on a job site that the website's careers page uses, matched at most, else None."""
    from src import run_journal_steps
    from src.enrichment.employer_careers import (
        MAX_UNTRUSTED_TENANTS, UNTRUSTED_ATS_LEADS_CONFLICTING, _untrusted_tenant_candidates,
    )
    from src.enrichment.host_pauses import guard_of
    from src.enrichment.official_job_resolver import (
        OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED, resolve_from_candidates,
    )
    guard = guard_of(client)
    waiting = set(guard.needed()) if guard is not None else set()
    try:
        with run_journal_steps.step(run_journal_steps.COMPANY):
            leads = _leads(job, client, website, deadline)
        known = job.setdefault("untrusted_ats_leads", [])
        read = {(lead["provider"], lead["tenant"], lead["region"]) for lead in known if lead.get("pursued")}
        # A board that the usual careers search had found and refused only for its shorter company name is
        # asked again: the website that JobRight names is what can accept that name (J-29).
        again = {key for key in read & set(leads) if _refused_for_a_shorter_name(job, key)}
        new = [lead for key, lead in leads.items() if key not in read]
        if not new and not again:
            return None
        trace, named = job["employer_discovery_trace"], {*read, *leads}
        with run_journal_steps.step(run_journal_steps.ATS):
            # The existing limit: many accounts, or one name in two regions, say nothing about the company.
            if len(named) > MAX_UNTRUSTED_TENANTS or len({key[:2] for key in named}) < len(named):
                trace.append(dict(reason=UNTRUSTED_ATS_LEADS_CONFLICTING, tenants=sorted(
                    ":".join(filter(None, key)) for key in named), detail="several ATS tenants published; none pursued"))
                return None
            known.extend(new)              # published by the company's page, so its board is not a guess
            candidates = [replace(posting, linked_board=_linked_board(website, lead))
                          for key, lead in leads.items() if key not in read or key in again
                          for posting in _untrusted_tenant_candidates(job, client, lead, trace, deadline)]
            if not candidates:
                return None
            found = resolve_from_candidates(job=job, client=client, candidates=candidates, source="ats",
                                            deadline=deadline)
    finally:
        if guard is not None:
            guard.optional(set(guard.needed()) - waiting)      # only a lead: the job does not wait for it
    if found.status not in (OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED) or found.description_result is None or (
            found.description_result.page_state in ("CLOSED", "POSSIBLY_CLOSED")):
        return None                        # a closed posting is never what the card opens for an open alert
    linked = leads.get(_board(found.description_result.final_url or ""))
    # JobRight's data led here, so whatever else is known, this link is matched at most.
    return replace(found, linked_board=linked and _linked_board(website, linked),
                   status=OFFICIAL_MATCHED_UNVERIFIED, official_job_url=None, employer_provenance=None,
                   ownership_attestation=None, ownership_record_key=None, official_url_validation_reason=(
                       f"{found.official_url_validation_reason}; found through the careers page of the website that "
                       "JobRight names"))
