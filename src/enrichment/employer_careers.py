"""Bounded employer-homepage -> careers inventory discovery, without search/AI.

Domain probes are leads, never provenance. Fetched corporate branding can
confirm the employer's own domain. An external board needs a published
careers link and a verified inventory. The resolver checks posting metadata. Positive careers evidence is reusable, not a cached
negative assertion about an employer. No database access or writes.
"""
from __future__ import annotations

import ipaddress
import json
import re
import time
from dataclasses import replace
from urllib.parse import urlencode, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from src.enrichment.ats.base import (
    anchors_from_html, company_slug_candidates, filter_and_rank_candidates, walk_json,
)
from src.enrichment.job_identity import normalize_company_name

CAREERS_CACHE: dict[str, tuple[float, dict]] = {}
CACHE_TTL_SECONDS = 6 * 60 * 60


def public_https_url(url):
    try:
        p = urlsplit(url)
        host = (p.hostname or '').rstrip('.').lower()
        if (p.scheme != 'https' or not host or '.' not in host or p.username
                or p.password or p.port not in (None, 443)
                or host.endswith(('.local', '.localhost', '.internal'))):
            return False
        # Use the transport's IDNA parsing, then the existing ATS DNS-label rule.
        host = httpx.URL(url).raw_host.decode('ascii').rstrip('.').lower()
        if any(not re.fullmatch(r'[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?', label)
               for label in host.split('.')):
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return True
    except (ValueError, httpx.InvalidURL):
        return False


class PublicPages:
    """Explicit GET/redirect budget; cached responses cost no new requests."""
    def __init__(self, client, trace, *, limit=12, deadline=None, excluded_url=None):
        self.client, self.trace, self.limit, self.deadline = client, trace, limit, deadline
        self.excluded_url = excluded_url
        self.attempts = 0
        self.cache = getattr(client, '_employer_public_pages', {})
        client._employer_public_pages = self.cache
        self.failures = getattr(client, '_employer_failed_probes', {})
        client._employer_failed_probes = self.failures

    def get(self, url):
        from src.enrichment.retrieval_policy import blocked_destination

        for _ in range(3):
            if destination := blocked_destination(url):
                self.trace.append(dict(url=destination, reason='policy_skipped'))
                return None
            if not public_https_url(url):
                self.trace.append(dict(url=url, reason='unsafe_public_url'))
                return None
            if self.excluded_url is not None and self.excluded_url(url):
                self.trace.append(dict(url=url, reason='excluded_corporate_lead'))
                return None
            if url in self.cache:
                response = self.cache[url]
            else:
                for key in list(self.failures):
                    if self.failures[key] <= time.monotonic():
                        del self.failures[key]
                if url in self.failures:
                    self.trace.append(dict(url=url, reason='recent_exact_url_connection_failure_deferred'))
                    return None
                if self.attempts >= self.limit or (self.deadline and time.monotonic() >= self.deadline):
                    self.trace.append(dict(url=url, reason='public_request_budget_exhausted'))
                    return None
                self.attempts += 1
                event = dict(url=url, method='GET')
                self.trace.append(event)
                try:
                    response = self.client.get(url, timeout=8, follow_redirects=False)
                    event['http_status'] = response.status_code
                except (httpx.RequestError, httpx.InvalidURL) as error:
                    event['reason'] = type(error).__name__
                    if isinstance(error, httpx.ConnectError):
                        if len(self.failures) >= 64:
                            self.failures.pop(next(iter(self.failures)))
                        self.failures[url] = time.monotonic() + 15
                    return None
                if response.status_code in (301, 302, 303, 307, 308):
                    if destination := blocked_destination(urljoin(url, response.headers.get('location', ''))):
                        self.trace.append(dict(url=destination, reason='policy_skipped'))
                        return None
                if len(self.cache) >= 128:
                    self.cache.pop(next(iter(self.cache)))
                self.cache[url] = response
            if response.status_code in (301, 302, 303, 307, 308):
                url = urljoin(url, response.headers.get('location', ''))
                continue
            return response if response.status_code == 200 else None
        return None


def _company_domain_root(company):
    host = (company or '').strip().replace('\u2024', '.').removesuffix('.')
    if re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}',
                    host, re.IGNORECASE | re.ASCII):
        return f'https://{host.lower()}/'
    return None


def corporate_roots(company):
    domain_root = _company_domain_root(company)
    if domain_root:
        return [domain_root] if public_https_url(domain_root) else []
    tokens = normalize_company_name(company).split()
    slugs = company_slug_candidates(company)[:1]
    # A shortened two-word brand is a probe, subject to the same fetched proof.
    if len(tokens) > 2:
        slugs.append(''.join(tokens[:2]))
    roots = ['https://' + s + '.com/' for s in dict.fromkeys(slugs)]
    return [url for url in roots if public_https_url(url)]


# These are search-result intermediaries, not an employer's corporate home.
# Check hostname label boundaries; similarly named corporate sites remain eligible.
NON_EMPLOYER_LEAD_DOMAINS = frozenset({
    'analyticsengineeringjobs.com', 'indeed.com', 'jobgether.com',
    'linkedin.com', 'talent.com', 'tavily.com',
})


def excluded_corporate_lead(url):
    from src.enrichment.official_job_resolver import is_aggregator_domain
    try:
        parsed = httpx.URL(url)
        host = parsed.raw_host.decode('ascii').casefold().rstrip('.')
    except (ValueError, TypeError, httpx.InvalidURL):
        return True
    return (is_aggregator_domain(str(parsed)) or any(
        host == domain or host.endswith('.' + domain)
        for domain in NON_EMPLOYER_LEAD_DOMAINS
    ))


# Generic leading words never identify an employer's domain on their own.
PARENT_PROBE_STOP_WORDS = frozenset({
    'a', 'an', 'the', 'and', 'of', 'at', 'for', 'in', 'on', 'by', 'to', 'with',
})


def parent_probe_token(company):
    """First significant company token (>= 3 chars), or None: no probe."""
    tokens = [t for t in normalize_company_name(company).split() if t not in PARENT_PROBE_STOP_WORDS]
    return tokens[0] if tokens and len(tokens[0]) >= 3 else None


def parent_roots_from_careers_leads(company, leads):
    """Generate bounded, untrusted apex probes from company-token subdomains.

    A search hit never establishes ownership. The derived site still needs
    independent JSON-LD corporate branding before any host can be trusted.
    The parent's first label must start with the first significant company
    token (``bask`` -> ``bask.health``, ``sevita`` -> ``sevitahealth.com``).
    """
    first = parent_probe_token(company)
    if not first:
        return []
    roots = []
    for lead in leads[:2]:
        if not public_https_url(lead) or excluded_corporate_lead(lead):
            continue
        labels = (urlsplit(lead).hostname or '').casefold().split('.')
        if len(labels) < 3:
            continue
        parent = '.'.join(labels[1:])
        if not labels[1].startswith(first):
            continue
        root = 'https://' + parent + '/'
        if public_https_url(root) and root not in roots:
            roots.append(root)
    return roots


_ORGANIZATION_TYPES = ('Organization', 'Corporation', 'WebSite')


def _corporate_host(url):
    return (urlsplit(url).hostname or '').casefold().removeprefix('www.')


def _brand_claims(html, url):
    """Read corporate claims attached to this page, including a WebPage publisher."""
    soup = BeautifulSoup(html, 'html.parser')
    nodes = []
    for script in soup.find_all('script', type='application/ld+json'):
        try:
            nodes.extend(walk_json(json.loads(script.get_text())))
        except (ValueError, TypeError):
            continue
    posting_claims = {id(child) for node in nodes if node.get('@type') == 'JobPosting'
                      for child in walk_json(node)}
    canonical = soup.find('link', rel='canonical', href=True)
    try:
        canonical_url = urljoin(url, canonical['href']) if canonical else ''
    except ValueError:
        canonical_url = ''
    canonical_host = _corporate_host(canonical_url) if public_https_url(canonical_url) else ''
    for node in nodes:
        if id(node) in posting_claims:
            continue
        if node.get('@type') in _ORGANIZATION_TYPES:
            yield node, node.get('url')
        publisher = node.get('publisher')
        page_url = node.get('url')
        if (node.get('@type') == 'WebPage' and isinstance(publisher, dict)
                and publisher.get('@type') in _ORGANIZATION_TYPES
                and not publisher.get('url') and canonical_host == _corporate_host(url)
                and isinstance(page_url, str) and public_https_url(page_url)
                and _corporate_host(page_url) == canonical_host):
            yield publisher, node['url']


def corporate_brand_failure_reason(html, company, url):
    """Explain which part of the structured corporate proof is missing."""
    expected = normalize_company_name(company)
    organizations = named = False
    for node, declared_url in _brand_claims(html, url):
        organizations = True
        if not expected or normalize_company_name(str(node.get('legalName') or node.get('name') or '')) != expected:
            continue
        named = True
        if (isinstance(declared_url, str) and public_https_url(declared_url)
                and _corporate_host(declared_url) == _corporate_host(url)):
            return None
    if not organizations:
        return 'organization_data_missing'
    return 'organization_host_mismatch' if named else 'organization_name_mismatch'


def corporate_brand_matches(html, company, url):
    """Require matching corporate branding bound to the independently fetched page."""
    return corporate_brand_failure_reason(html, company, url) is None


def platform_evidence(soup, url):
    from src.enrichment.official_job_resolver import ats_type_for_url
    names = set(filter(None, [ats_type_for_url(url)]))
    # Identify the published technology, not a guessed employer tenant.
    for el in soup.find_all(['a', 'script', 'iframe'], href=True) + soup.find_all(['script', 'iframe'], src=True):
        target = str(el.get('href') or el.get('src') or '')
        provider = ats_type_for_url(target)
        if provider:
            names.add(provider)
        host = urlsplit(urljoin(url, target)).hostname or ''
        for domain, name in [('avature.net', 'avature'), ('talentbrew.com', 'talentbrew')]:
            if host == domain or host.endswith('.' + domain):
                names.add(name)
    return sorted(names)


def inventory_search_urls(soup, base, title):
    """Use published GET keyword forms; never submit applicant/alert forms."""
    for form in soup.find_all('form'):
        if str(form.get('method', 'get')).lower() != 'get':
            continue
        action = urljoin(base, form.get('action') or base)
        if urlsplit(action).netloc != urlsplit(base).netloc:
            continue
        inputs = form.find_all('input', attrs={'name': True})
        keyword = next((i for i in inputs if i.get('type') == 'search'
                        or re.search(r'keyword|searchkeyword|searchtext', i.get('name', ''), re.I)), None)
        if keyword is None:
            continue
        values = {keyword['name']: title}
        values.update({i['name']: i.get('value', '') for i in inputs if i.get('type') == 'hidden'})
        yield action + ('&' if '?' in action else '?') + urlencode(values)


def cache_attested_careers(key, proof):
    """Cache only independently attested A -> B/C chains proven in this process.

    Posting verifications, stored FOUND_VERIFIED records, inherited 'employer'
    labels, search-dependent roots and reciprocal links never enter the cache.
    Lifetime (CACHE_TTL_SECONDS) and per-company scope are unchanged.
    """
    from src.verified_posting_identity import INDEPENDENT_ROOT_SOURCES, OWNERSHIP_CHAIN_BASIS
    if (key and proof and proof.get('basis') == OWNERSHIP_CHAIN_BASIS
            and proof.get('root_source') in INDEPENDENT_ROOT_SOURCES and proof.get('careers_url')):
        CAREERS_CACHE[key] = (time.monotonic(), dict(proof))
        return True
    return False


def cached_attested_careers(key):
    cached = CAREERS_CACHE.get(key)
    if cached and time.monotonic() - cached[0] < CACHE_TTL_SECONDS:
        return dict(cached[1])
    return None


def remember_verified_careers(job):
    """Return this process's attested careers chain for the job's employer, if any.

    P1c-1: a stored record (FOUND_VERIFIED, trusted key or 'employer' label) is
    never ownership evidence and no longer creates careers proof. Only a chain
    attested earlier in this process (see cache_attested_careers) is reused.
    """
    return cached_attested_careers(normalize_company_name(job.get('company_name')))


def discover_employer_candidates(job, client, *, deadline=None, corporate_leads=(), search_postings=()):
    from src.enrichment.official_job_resolver import (
        ats_type_for_url, is_aggregator_domain, looks_like_individual_posting_url,
    )
    from src.enrichment.ats import workday, greenhouse, lever, ashby, smartrecruiters
    from src.verified_posting_identity import hosted_tenant_posting_scope, hosted_tenant_url_matches
    trace = job.setdefault('employer_discovery_trace', [])
    pages = PublicPages(client, trace, deadline=deadline, excluded_url=excluded_corporate_lead)
    company = str(job.get('company_name') or '')
    key = normalize_company_name(company)
    if not key or not job.get('title'):
        return []
    confirmed_brands = []
    cached = CAREERS_CACHE.get(key)
    proof = dict(cached[1]) if cached and time.monotonic() - cached[0] < CACHE_TTL_SECONDS else None
    if proof is None:
        # Existing trusted employer evidence may seed careers discovery. It is
        # not borrowed from another unverified record or a search result.
        proof = remember_verified_careers(job)
        if proof is None:
            # Up to four primary roots (search leads, then company-name probes)
            # plus up to two supplemental derived parents (one per lead). All
            # share this call's 12-GET PublicPages budget; redirects count.
            # The resolver makes at most two calls per job (24 counted GETs).
            # ATS discovery, public search and candidate fetches are bounded
            # by their own separate controls, not by this budget.
            # Discard known job aggregators *before* they occupy lead slots.
            leads = [lead for lead in corporate_leads
                     if public_https_url(lead) and not excluded_corporate_lead(lead)][:2]
            domain_hint = _company_domain_root(company)
            root_sources = dict.fromkeys(leads, 'search_lead')
            # A hostname supplied as the company name is a lead that still
            # requires a published careers link and corroborating inventory.
            root_sources.update({
                root: 'company_domain_hint' if root == domain_hint else 'generated'
                for root in corporate_roots(company)
            })
            roots = list(root_sources.items())[:4]
            parents = parent_roots_from_careers_leads(
                company, [*(candidate.url for candidate in search_postings), *leads])
            roots.extend((root, 'search_parent') for root in parents if root not in root_sources)
            for root, root_source in roots:
                # The scoped transport checks both initial roots and redirects.
                response = pages.get(root)
                if response is None:
                    continue
                final_root = str(response.url)
                if excluded_corporate_lead(final_root) or looks_like_individual_posting_url(final_root):
                    continue
                failure = corporate_brand_failure_reason(response.text, company, final_root)
                if failure:
                    trace.append(dict(url=final_root, reason='corporate_brand_unconfirmed', detail=failure))
                    continue
                brand = dict(company=key, corporate_root=root, root_source=root_source,
                             corporate_url=final_root)
                confirmed_brands.append(brand)
                trace.append(dict(brand, url=final_root, reason='corporate_brand_confirmed'))
                soup = BeautifulSoup(response.text, 'html.parser')
                for a in soup.find_all('a', href=True):
                    if not re.search(r'\b(careers?|jobs?|join (?:our|the) team)\b', a.get_text(' ', strip=True), re.I):
                        continue
                    target = urljoin(final_root, a['href'])
                    if (target.partition('#')[0] == final_root.partition('#')[0]
                            or not public_https_url(target) or excluded_corporate_lead(target)):
                        continue
                    proof = dict(brand, careers_url=target,
                                 basis='fetched_corporate_brand_and_published_careers_link')
                    trace.append(dict(url=target, reason='published_careers_link_found'))
                    break
                if proof:
                    break
                trace.append(dict(url=str(response.url), reason='published_careers_link_missing'))
    queue = [proof['careers_url']] if proof else []
    published_links = set(queue)
    published_inventories = {}
    # recruitment scope -> fetched destination of a published careers link
    # (after redirects). Only these destinations bind an ATS tenant.
    published_destinations = {}
    search_hosts = {urlsplit(candidate.url).hostname for candidate in search_postings}
    visited, candidates = set(), []
    while queue and len(visited) < 5:
        url = queue.pop(0)
        if url in visited:
            continue
        visited.add(url)
        response = pages.get(url)
        if response is None:
            trace.append(dict(url=url, reason='careers_inventory_unavailable'))
            continue
        final = str(response.url)
        # Careers redirects may lead to an ATS, but never an aggregator.
        if excluded_corporate_lead(final):
            continue
        soup = BeautifulSoup(response.text, 'html.parser')
        # A published external careers link is not permission to trust an
        # arbitrary redirected landing page. Require employer branding or a
        # link back to the corporate site in that fetched inventory.
        corporate_host = urlsplit(proof['corporate_url']).hostname
        branded = key in normalize_company_name(soup.title.get_text() if soup.title else '')
        backlink = any(urlsplit(urljoin(final, a['href'])).hostname == corporate_host
                       for a in soup.find_all('a', href=True))
        def site_path(value):
            path = urlsplit(value).path.strip('/').split('/')
            return path[1:] if path and re.fullmatch(r'[a-z]{2}-[a-z]{2}', path[0], re.I) else path
        known_tenant = (ats_type_for_url(final) and urlsplit(final).hostname == urlsplit(proof['careers_url']).hostname
                        and site_path(final)[:1] == site_path(proof['careers_url'])[:1])
        if not branded and not backlink and not known_tenant:
            trace.append(dict(url=final, reason='careers_employer_relationship_unconfirmed'))
            continue
        final_host = urlsplit(final).hostname
        if url in published_links and urlsplit(url).hostname == final_host:
            published_inventories[final_host] = (url, final)
        from src.verified_posting_identity import recruitment_scope
        if url in published_links:
            published_destinations.setdefault(recruitment_scope(final), final)
        on_corporate_site = (_corporate_host(final) == _corporate_host(proof['corporate_url'])
                             or _corporate_host(final).endswith('.' + _corporate_host(proof['corporate_url'])))
        cache_attested_careers(key, proof)
        proof['platforms'] = sorted(set(proof.get('platforms', [])) | set(platform_evidence(soup, final)))
        # Retain positive employer/platform evidence even when this title is
        # absent. It is not a cached negative assertion about job inventory.
        cache_attested_careers(key, proof)
        found = anchors_from_html(response.text, final, 'employer', company)
        provider = ats_type_for_url(final)
        # Reuse existing tenant payload parsers rather than a second JD parser.
        if provider == 'workday':
            found += workday.parse_workday_jobs(workday.parse_embedded_json_payloads(response.text), final, company)
            if not found:
                found += workday.discover_from_search_homepage(job, client, final)
        elif provider in ('greenhouse', 'lever', 'ashby', 'smartrecruiters'):
            slug = urlsplit(final).path.strip('/').split('/')[0]
            endpoints = {
                'greenhouse': f'https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true',
                'lever': f'https://api.lever.co/v0/postings/{slug}?mode=json',
                'ashby': f'https://api.ashbyhq.com/posting-api/job-board/{slug}',
                'smartrecruiters': f'https://api.smartrecruiters.com/v1/companies/{slug}/postings',
            }
            if not found:
                api = pages.get(endpoints[provider])
                if api is not None:
                    try:
                        payload = api.json()
                        if provider == 'lever':
                            found += lever.parse_lever_jobs(payload, company)
                        else:
                            parser = {'greenhouse': greenhouse.parse_greenhouse_jobs,
                                      'ashby': ashby.parse_ashby_jobs,
                                      'smartrecruiters': smartrecruiters.parse_smartrecruiters_jobs}[provider]
                            found += parser(payload, slug, company)
                    except ValueError:
                        pass
        ranked = filter_and_rank_candidates(job, found, max_results=5)
        trace.append(dict(url=final, reason='careers_inventory_candidates',
                          candidates_found=len(ranked)))
        for candidate in ranked:
            # An arbitrary external link must not inherit employer provenance.
            same_host = urlsplit(candidate.url).hostname == urlsplit(final).hostname
            # Existing ATS APIs may return another provider-owned hostname,
            # but only the explicitly discovered tenant may inherit the chain.
            cp = urlsplit(candidate.url)
            tenant_path = cp.path.strip('/').split('/')[0]
            api_tenant_bound = bool(provider in ('greenhouse', 'lever', 'ashby', 'smartrecruiters')
                                    and ats_type_for_url(candidate.url) == provider and tenant_path == slug)
            if (not public_https_url(candidate.url) or is_aggregator_domain(candidate.url)
                    or not looks_like_individual_posting_url(candidate.url) or not (same_host or api_tenant_bound)):
                continue
            # Rippling tenants share one host: inherit provenance only within the
            # discovered tenant's own inventory (Pinpoint: same host already).
            hosted = hosted_tenant_posting_scope(candidate.url)
            if hosted and not hosted_tenant_url_matches(final, hosted[0], hosted[1]):
                continue
            published, _ = published_inventories.get(final_host, (None, None))
            evidence = dict(proof, careers_url=published or proof['careers_url'],
                            inventory_url=final, posting_url=candidate.url)
            # The end of a published careers link's redirect chain, when it is
            # this inventory's recruitment scope. A tenant reached only through
            # another board's links has none and is not attested.
            destination = published_destinations.get(recruitment_scope(final))
            if destination and destination != evidence['careers_url']:
                evidence['published_destination'] = destination
            # P1c-1: an ATS-hosted posting is employer-sourced only when this chain
            # attests ownership of its exact tenant (independent root). Otherwise
            # it may still be found and matched, never labelled 'employer'.
            from src.verified_posting_identity import employer_ownership_attested, is_ats_hosted_posting
            if is_ats_hosted_posting(candidate.url) and not employer_ownership_attested(evidence, candidate.url):
                trace.append(dict(url=candidate.url, reason='ats_tenant_ownership_not_attested'))
                continue
            candidates.append(replace(candidate, source='employer', employer_provenance=evidence))
        if candidates:
            break
        queue.extend(inventory_search_urls(soup, final, str(job['title'])))
        for a in soup.find_all('a', href=True):
            target = urljoin(final, a['href'])
            if target in visited or not public_https_url(target) or is_aggregator_domain(target):
                continue
            label = a.get_text(' ', strip=True)
            if re.search(r'view all jobs|search jobs|open positions|job openings', label, re.I):
                target_host = urlsplit(target).hostname
                if target_host == final_host or ats_type_for_url(target):
                    if on_corporate_site:
                        # Published on the employer's own verified domain.
                        published_links.add(target)
                    queue.append(target)
                elif target_host in search_hosts and not excluded_corporate_lead(target) and on_corporate_site:
                    # Only a verified same-domain careers page can publish
                    # a new external board for these search candidates.
                    published_links.add(target)
                    queue.append(target)
    if candidates:
        cache_attested_careers(key, proof)
        job['employer_careers_provenance'] = proof
    elif search_postings:
        # Inventory remains preferred. When it did not supply a candidate, a
        # search hit can inherit independently confirmed host scope, never a URL
        # or identity from a competing posting.
        from src.verified_posting_identity import EMPLOYER_POSTING_HOST_BASIS, employer_posting_host_in_scope
        for candidate in search_postings:
            published, inventory = published_inventories.get(urlsplit(candidate.url).hostname, (None, None))
            for brand in (proof, *confirmed_brands):
                if not brand:
                    continue
                evidence = dict(brand, basis=EMPLOYER_POSTING_HOST_BASIS, posting_url=candidate.url)
                if brand is proof:
                    evidence.update(careers_url=published or brand.get('careers_url'), inventory_url=inventory)
                if employer_posting_host_in_scope(candidate.url, evidence):
                    trace.append(dict(evidence, url=candidate.url, reason='search_posting_host_confirmed'))
                    candidates.append(replace(candidate, source='employer', employer_provenance=evidence))
                    break
    return list({c.url: c for c in candidates}.values())
