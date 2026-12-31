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


def _policy_reason(kind):
    """Trace reason from the guard's protection kind (decided on the original URL)."""
    return f'protected_{kind}_not_requested' if kind else 'policy_skipped'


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

    def get(self, url, *, timeout=8, follow_redirects=True, allowed_url=None):
        from src.enrichment.ats.base import board_answers
        from src.enrichment.official_job_resolver import ats_type_for_url
        from src.enrichment.retrieval_policy import classify_blocked_destination

        for _ in range(3):
            if allowed_url is not None and not allowed_url(url):
                self.trace.append(dict(url=url, reason='careers_redirect_scope_changed'))
                return None
            if blocked := classify_blocked_destination(url):
                self.trace.append(dict(url=blocked[0], reason=_policy_reason(blocked[1])))
                return None
            if not public_https_url(url):
                self.trace.append(dict(url=url, reason='unsafe_public_url'))
                return None
            if self.excluded_url is not None and self.excluded_url(url):
                self.trace.append(dict(url=url, reason='excluded_corporate_lead'))
                return None
            boards = board_answers(self.client) if ats_type_for_url(url) else None
            if url in self.cache:
                response = self.cache[url]
            elif boards is not None and (page := boards.page(url, direct=True)) is not None:
                response = page        # this run has read the board already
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
                    response = self.client.get(url, timeout=timeout, follow_redirects=False)
                    event['http_status'] = response.status_code
                except (httpx.RequestError, httpx.InvalidURL) as error:
                    event['reason'] = type(error).__name__
                    if isinstance(error, httpx.ConnectError):
                        if len(self.failures) >= 64:
                            self.failures.pop(next(iter(self.failures)))
                        self.failures[url] = time.monotonic() + 15
                    return None
                if response.status_code == 429:
                    return None   # says nothing about the page: never reused once the host may be asked again
                if response.status_code in (301, 302, 303, 307, 308):
                    if blocked := classify_blocked_destination(urljoin(url, response.headers.get('location', ''))):
                        self.trace.append(dict(url=blocked[0], reason=_policy_reason(blocked[1])))
                        return None
                if boards is not None and response.status_code == 200:
                    boards.keep(url, response)
                else:
                    if len(self.cache) >= 128:
                        self.cache.pop(next(iter(self.cache)))
                    self.cache[url] = response
            if response.status_code in (301, 302, 303, 307, 308):
                if not follow_redirects:
                    return None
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
# The shared job-board registry (job_domains.THIRD_PARTY_DOMAINS, via
# is_aggregator_domain) is checked too. Hosts here are excluded ONLY as
# corporate-ownership leads: their postings stay discovery leads and source URLs,
# and their descriptions follow the existing retrieval policy. The second group
# are job boards and company directories that were fetched as corporate roots
# in saved run evidence (e.g. talents.vaia.com company/job pages) and can never
# carry an employer's own branding or careers link.
NON_EMPLOYER_LEAD_DOMAINS = frozenset({
    'analyticsengineeringjobs.com', 'indeed.com', 'jobgether.com',
    'linkedin.com', 'talent.com', 'tavily.com',
    'builtinla.com', 'clearancejobs.com', 'leadiq.com', 'realanalystjobs.com', 'remoterocketship.com',
    'startup.jobs', 'theorg.com', 'vaia.com', 'welcometothejungle.com', 'workinbiotech.com', 'zippia.com',
    'ziprecruiter.com',
})
OWNERSHIP_PROBE_SKIPPED = 'ownership_probe_skipped_known_aggregator'


def record_skipped_ownership_leads(job, urls):
    """One concise diagnostic per known-aggregator host withheld from ownership probing.

    Not a statement about the job or posting: the URL remains a discovery lead
    and no request was made to it for corporate ownership.
    """
    trace = job.setdefault('employer_discovery_trace', [])
    seen = {(event.get('host')) for event in trace if event.get('reason') == OWNERSHIP_PROBE_SKIPPED}
    for url in urls:
        host = (urlsplit(str(url)).hostname or '').casefold()
        if host and host not in seen:
            seen.add(host)
            trace.append(dict(url=url, host=host, reason=OWNERSHIP_PROBE_SKIPPED,
                              detail='known job aggregator or directory; not a corporate employer domain'))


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


# P10: ATS links published on an employer page that lacks organization metadata.
# Missing metadata is not a contradiction, but it is not ownership proof either:
# such a link is an UNTRUSTED discovery lead. It never creates employer
# provenance, a careers proof, a cache entry or a registry admission. Postings
# found through it are ordinary ATS candidates (at most MATCHED_UNVERIFIED after
# the existing identity and ATS-reported-company checks). Hosted tenants
# (Pinpoint, Rippling, Breezy) need an attested chain for any posting identity
# (P1c-1), so their leads are recorded but not pursued.
UNTRUSTED_ATS_LEAD_FOUND = 'untrusted_ats_link_found'
UNTRUSTED_ATS_LEADS_CONFLICTING = 'untrusted_ats_links_conflicting'
MAX_UNTRUSTED_TENANTS = 2
UNTRUSTED_ATS_LEAD_NOT_PURSUED = 'untrusted_ats_lead_not_pursued'
UNTRUSTED_ATS_LEAD_PURSUED = 'untrusted_ats_lead_pursued'
_CAREERS_LINK_LABEL = re.compile(
    r"\b(?:careers?|jobs?|join (?:our|the) team|open (?:positions|roles)|we(?:'|’)?re hiring)\b", re.I)
# Tenant inventories the existing ATS parsers already read (public JSON APIs).
# Greenhouse is regional: its endpoint comes from the published board's region
# (see lead_region / greenhouse.greenhouse_board_api_url), never a default.
_TENANT_API = {
    'greenhouse': None,
    'lever': 'https://api.lever.co/v0/postings/{slug}?mode=json',
    'ashby': 'https://api.ashbyhq.com/posting-api/job-board/{slug}',
    'smartrecruiters': 'https://api.smartrecruiters.com/v1/companies/{slug}/postings',
}


def lead_region(provider, url):
    """Recruitment region a lead is bound to: Greenhouse 'standard'/'eu', '' when not
    applicable, None when a Greenhouse host's region is not a supported one."""
    if provider != 'greenhouse':
        return ''
    from src.enrichment.ats.greenhouse import greenhouse_region
    return greenhouse_region(url)


def untrusted_ats_links(html, base_url):
    """Careers/jobs-labelled links to one recognised ATS tenant, in document order.

    Returns ``[(url, provider, tenant, region)]``, one entry per distinct
    tenant; identical slugs in different Greenhouse regions are distinct. Links
    without a careers/jobs label (news, partner logos, advertisements), job
    aggregators and protected application/sign-in destinations are ignored.
    """
    from src.enrichment.official_job_resolver import KNOWN_ATS_DOMAINS
    from src.enrichment.retrieval_policy import classify_blocked_destination
    from src.verified_posting_identity import recruitment_scope
    # Fast path: relative links stay on the employer's host, so a page that
    # never names an ATS domain has no ATS link (avoids a second HTML parse).
    lowered = (html or '').casefold()
    if not any(domain in lowered for domain in KNOWN_ATS_DOMAINS):
        return []
    found = {}
    for anchor in BeautifulSoup(html or '', 'html.parser').find_all('a', href=True):
        if not _CAREERS_LINK_LABEL.search(anchor.get_text(' ', strip=True)):
            continue
        target = urljoin(base_url, anchor['href'])
        if (not public_https_url(target) or excluded_corporate_lead(target)
                or classify_blocked_destination(target)):
            continue
        provider, tenant = recruitment_scope(target)
        if provider in ('', 'host', 'shared_platform') or not tenant:
            continue
        found.setdefault((provider, tenant, lead_region(provider, target)), target)
    return [(url, provider, tenant, region) for (provider, tenant, region), url in found.items()]


def record_untrusted_ats_leads(job, pages):
    """Record ATS links from already-fetched employer pages (no request is made)."""
    trace = job.setdefault('employer_discovery_trace', [])
    leads = job.setdefault('untrusted_ats_leads', [])
    known = {(lead['provider'], lead['tenant'], lead['region']) for lead in leads}
    for html, url in pages:
        for link, provider, tenant, region in untrusted_ats_links(html, url):
            if (provider, tenant, region) in known:
                continue
            known.add((provider, tenant, region))
            leads.append(dict(url=link, provider=provider, tenant=tenant, region=region, published_on=url,
                              pursued=False))
            trace.append(dict(url=link, reason=UNTRUSTED_ATS_LEAD_FOUND, provider=provider, region=region,
                              published_on=url,
                              detail='organization metadata missing; untrusted discovery lead, not ownership evidence'))


def too_many_or_conflicting(tenants):
    """The same name in two Greenhouse regions, or many tenants, says nothing about the employer."""
    return len(tenants) > MAX_UNTRUSTED_TENANTS or len({key[:2] for key in tenants}) < len(tenants)


def untrusted_ats_candidates(job, client, *, deadline=None):
    """Bounded pursuit of the recorded untrusted leads: one request for each tenant.

    An employer can publish more than one board (Shield AI: Lever and Ashby), so
    up to ``MAX_UNTRUSTED_TENANTS`` are read. Candidates keep their ATS
    source and carry no employer provenance, so the resolver's unchanged
    checks decide whether they can be a matched (never verified) posting.
    """
    leads = [lead for lead in job.get('untrusted_ats_leads') or [] if not lead.get('pursued')]
    if not leads:
        return []
    trace = job.setdefault('employer_discovery_trace', [])
    for lead in leads:
        lead['pursued'] = True
    tenants = {(lead['provider'], lead['tenant'], lead['region']) for lead in job['untrusted_ats_leads']}
    if too_many_or_conflicting(tenants):
        trace.append(dict(reason=UNTRUSTED_ATS_LEADS_CONFLICTING,
                          tenants=sorted(':'.join(filter(None, key)) for key in tenants),
                          detail='several ATS tenants published; none pursued'))
        return []
    return [candidate for lead in leads for candidate in _untrusted_tenant_candidates(job, client, lead, trace, deadline)]


def _untrusted_tenant_candidates(job, client, lead, trace, deadline):
    from src.enrichment.ats import ashby, greenhouse, lever, smartrecruiters
    provider, slug, region = lead['provider'], lead['tenant'], lead['region']
    if provider == 'greenhouse' and greenhouse.greenhouse_board_api_url(slug, region or '') is None:
        trace.append(dict(url=lead['url'], reason=UNTRUSTED_ATS_LEAD_NOT_PURSUED, provider=provider,
                          detail='Greenhouse region not supported'))
        return []
    if provider in ('careerplug', 'manatal'):
        # The company's job list (one read, shared by the run); same tenant only.
        from src.enrichment.ats import board_candidates
        ranked = board_candidates(job, client, lead['url'])[:5]
        trace.append(dict(url=lead['url'], reason=UNTRUSTED_ATS_LEAD_PURSUED, provider=provider, region=region,
                          candidates_found=len(ranked)))
        return ranked
    if provider not in _TENANT_API:
        trace.append(dict(url=lead['url'], reason=UNTRUSTED_ATS_LEAD_NOT_PURSUED, provider=provider,
                          detail=('hosted-tenant postings require an attested ownership chain'
                                  if provider in ('pinpoint', 'rippling', 'breezy')
                                  else 'no tenant inventory parser for this provider')))
        return []
    pages = PublicPages(client, trace, limit=1, deadline=deadline)
    endpoint = (greenhouse.greenhouse_board_api_url(slug, region) if provider == 'greenhouse'
                else _TENANT_API[provider].format(slug=slug))
    api = pages.get(endpoint, follow_redirects=False)
    found = []
    if api is not None:
        try:
            payload = api.json()
        except ValueError:
            payload = None
        company = str(job.get('company_name') or '')
        if payload is not None:
            if provider == 'lever':
                found = lever.parse_lever_jobs(payload, company)
            elif provider == 'greenhouse':
                # Parser-synthesized posting URLs stay in the board's region.
                found = greenhouse.parse_greenhouse_jobs(payload, slug, company, region)
            else:
                parser = {'ashby': ashby.parse_ashby_jobs,
                          'smartrecruiters': smartrecruiters.parse_smartrecruiters_jobs}[provider]
                found = parser(payload, slug, company)
    from src.verified_posting_identity import recruitment_scope
    # Same tenant AND same region: an identical slug on another regional board
    # (e.g. an absolute_url pointing at the other region) is a different tenant.
    found = [candidate for candidate in found
             if recruitment_scope(candidate.url) == (provider, slug)
             and lead_region(provider, candidate.url) == region and not candidate.employer_provenance]
    ranked = filter_and_rank_candidates(job, found, max_results=5)
    trace.append(dict(url=lead['url'], reason=UNTRUSTED_ATS_LEAD_PURSUED, provider=provider, region=region,
                      candidates_found=len(ranked)))
    return ranked


def untrusted_lead_region_conflict(job, candidate_url, final_url):
    """A candidate from a pursued Greenhouse lead whose fetch ended in another region.

    Applies only to candidates of the recorded untrusted lead's tenant and region;
    other Greenhouse routes are unchanged.
    """
    from src.verified_posting_identity import recruitment_scope
    for lead in job.get('untrusted_ats_leads') or []:
        if (lead.get('provider') == 'greenhouse' and lead.get('pursued')
                and recruitment_scope(candidate_url) == ('greenhouse', lead['tenant'])
                and lead_region('greenhouse', candidate_url) == lead['region']):
            final_region = lead_region('greenhouse', final_url or candidate_url)
            return final_region is not None and final_region != lead['region']
    return False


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


_ALIAS_PROPERTIES = ('name', 'legalName', 'alternateName')
_SCHEMA_PREFIXES = ('https://schema.org/', 'http://schema.org/', 'schema:')
# Explicit organization relationships (approved policy 7D). Related
# organizations do not conflict with each other; they never become aliases
# or share recruitment authority.
_RELATION_PROPERTIES = ('parentOrganization', 'subOrganization', 'brand')


class _Groups:
    """Union-find over explicitly related organization claims."""
    def __init__(self):
        self.parent = {}

    def find(self, key):
        self.parent.setdefault(key, key)
        while self.parent[key] != key:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    def union(self, left, right):
        self.parent[self.find(left)] = self.find(right)


def _as_list(value):
    return value if isinstance(value, list) else [value]


def _jsonld_claims(soup, url, groups):
    """JSON-LD organization claims attached to this page (unchanged P1c-1 selection).

    Relationship edges: a node nested under, or referenced by @id from, another
    node's parentOrganization / subOrganization / brand.
    """
    nodes = []
    for script in soup.find_all('script', type='application/ld+json'):
        try:
            nodes.extend(walk_json(json.loads(script.get_text())))
        except (ValueError, TypeError):
            continue
    posting_claims = {id(child) for node in nodes if node.get('@type') == 'JobPosting'
                      for child in walk_json(node)}
    by_id = {}
    for node in nodes:
        if isinstance(node.get('@id'), str) and len(node) > 1:
            by_id.setdefault(node['@id'], node)

    def key(node):
        ref = node.get('@id')
        return ('jsonld', ref) if isinstance(ref, str) and ref in by_id else ('jsonld-obj', id(node))
    for node in nodes:
        for prop in _RELATION_PROPERTIES:
            for target in _as_list(node.get(prop)):
                if isinstance(target, dict):
                    groups.union(key(node), key(target))
                elif isinstance(target, str) and target in by_id:
                    groups.union(key(node), ('jsonld', target))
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
            yield node, node.get('url'), 'A_jsonld', key(node)
        publisher = node.get('publisher')
        page_url = node.get('url')
        if (node.get('@type') == 'WebPage' and isinstance(publisher, dict)
                and publisher.get('@type') in _ORGANIZATION_TYPES
                and not publisher.get('url') and canonical_host == _corporate_host(url)
                and isinstance(page_url, str) and public_https_url(page_url)
                and _corporate_host(page_url) == canonical_host):
            yield publisher, node['url'], 'A_jsonld', key(publisher)


def _schema_type(value):
    """'Organization' from an itemtype/typeof value in the schema.org vocabulary, else ''."""
    for token in str(value or '').split():
        for prefix in _SCHEMA_PREFIXES:
            if token.startswith(prefix):
                return token[len(prefix):].strip('/')
    return ''


def _property_value(element, base):
    for attribute in ('content', 'href', 'src', 'resource'):
        if element.get(attribute):
            value = element[attribute]
            return urljoin(base, value) if attribute in ('href', 'src', 'resource') else value
    return element.get_text(' ', strip=True)


def _structured_items(soup, url, item_attribute, property_attribute, encoding, groups):
    """Top-level Microdata/RDFa Organization items and their OWN properties.

    Nested items (a JobPosting's hiringOrganization, a partner, a sponsor) are
    other entities' claims, not the page owner's, and are skipped. Two top-level
    items are related when one's parentOrganization / subOrganization / brand
    property references the other's itemid (Microdata) or resource/about (RDFa).
    """
    identifier_attributes = ('itemid',) if item_attribute == 'itemscope' else ('resource', 'about')
    items = []
    for element in soup.find_all(attrs={item_attribute: True}):
        if item_attribute == 'itemscope':
            kind = _schema_type(element.get('itemtype'))
        else:
            vocab = next((e.get('vocab') for e in [element, *element.parents]
                          if getattr(e, 'get', None) and e.get('vocab')), '')
            raw = str(element.get('typeof') or '')
            kind = _schema_type(raw) or (raw.split()[0] if raw and _schema_type(vocab + 'X') else '')
        if kind not in _ORGANIZATION_TYPES:
            continue
        if any(getattr(parent, 'get', None) and parent.get(item_attribute) is not None
               for parent in element.parents):
            continue   # not a top-level item
        node, relations = {'@type': kind}, []
        for prop in element.find_all(attrs={property_attribute: True}):
            owner = next((p for p in prop.parents if p.get(item_attribute) is not None), None)
            if owner is not element or (prop.get(item_attribute) is not None):
                continue   # property of a nested item, or a nested item itself
            name = prop[property_attribute].split()[0]
            name = name.split(':', 1)[1] if name.startswith('schema:') else name
            value = _property_value(prop, url)
            if name == 'alternateName':
                node.setdefault('alternateName', []).append(value)
            elif name in ('name', 'legalName', 'url') and name not in node:
                node[name] = value
            elif name in _RELATION_PROPERTIES:
                relations.append(value)
        identifiers = {urljoin(url, element[a]) for a in identifier_attributes if element.get(a)}
        items.append((element, node, relations, identifiers))
    by_identifier = {ident: id(element) for element, _, _, identifiers in items for ident in identifiers}
    for element, _, relations, _ in items:
        for target in relations:
            if target in by_identifier:
                groups.union((encoding, id(element)), (encoding, by_identifier[target]))
    for element, node, _, _ in items:
        yield node, node.get('url'), encoding, (encoding, id(element))


def _brand_claims(html, url, encodings=('A_jsonld', 'A_microdata', 'A_rdfa'), groups=None):
    """Read corporate claims attached to this page in the approved encodings."""
    soup = BeautifulSoup(html, 'html.parser')
    groups = groups if groups is not None else _Groups()
    if 'A_jsonld' in encodings:
        yield from _jsonld_claims(soup, url, groups)
    if 'A_microdata' in encodings:
        yield from _structured_items(soup, url, 'itemscope', 'itemprop', 'A_microdata', groups)
    if 'A_rdfa' in encodings:
        yield from _structured_items(soup, url, 'typeof', 'property', 'A_rdfa', groups)


def _claim_names(node):
    names = []
    for prop in _ALIAS_PROPERTIES:
        values = node.get(prop)
        for value in (values if isinstance(values, list) else [values]):
            if isinstance(value, str) and value.strip():
                names.append((prop, value.strip()))
    return names


def site_uses_first_words(names, expected, host):
    """The site shows only the first word or words of the employer's name, on the full name's own domain.

    harriscomputer.com names itself "Harris": accepted for "Harris Computer", never for
    another domain, a subdomain, part of a word or a name such as "L3Harris".
    """
    words = expected.split()
    label, _, ending = host.partition('.')
    return (label == ''.join(words) and '.' not in ending
            and any(words[:len(name.split())] == name.split() for name in names))


def stated_address(value, opened_url):
    """The full address behind a path such as "/" or "/about", which means the opened site.

    Anything else is returned as it is: "//other.com" names a host, and so may "www.other.com".
    """
    if isinstance(value, str) and re.match(r'/(?![/\\])', value):
        return urljoin(opened_url, value)
    return value


def corporate_brand_evidence(html, company, url, encodings=('A_jsonld', 'A_microdata', 'A_rdfa')):
    """(failure_reason, evidence) for structured corporate identity of ``url``'s host.

    Accepted: an organization claim (JSON-LD, top-level Microdata or RDFa) whose
    normalized name or legalName EQUALS the alert employer (or see
    ``site_uses_first_words``) and whose declared
    url host EQUALS the fetched host. Rejected: no claim, a name or host
    mismatch, or an UNRELATED host-bound organization under another name.
    Organizations explicitly linked to the matched one by parentOrganization /
    subOrganization / brand (nesting or resolved references) are related, not
    conflicting; they never become aliases. The evidence carries the basis and
    the names the matched organization itself asserts, except after a match on
    the first words: "Harris" would then stand for any company of that name.
    """
    expected = normalize_company_name(company)
    host = _corporate_host(url)
    organizations = named = False
    match = None
    groups = _Groups()
    claims = list(_brand_claims(html, url, encodings, groups))
    bound_others = []
    for node, declared_url, encoding, claim_key in claims:
        organizations = True
        declared_url = stated_address(declared_url, url)
        bound = (isinstance(declared_url, str) and public_https_url(declared_url)
                 and _corporate_host(declared_url) == host)
        identity = {normalize_company_name(str(node.get(p) or '')) for p in ('name', 'legalName')} - {''}
        full_name = expected in identity
        if not expected or not (full_name or site_uses_first_words(identity, expected, host)):
            if bound and node.get('@type') != 'WebSite':
                bound_others.append(claim_key)
            continue
        named = True
        if bound and (match is None or full_name and not match[3]):
            match = (node, encoding, claim_key, full_name)
    if match is None:
        if not organizations:
            return 'organization_data_missing', None
        return ('organization_host_mismatch' if named else 'organization_name_mismatch'), None
    node, encoding, match_key, full_name = match
    if any(groups.find(other) != groups.find(match_key) for other in bound_others):
        return 'organization_conflict', None
    aliases = [{'key': normalize_company_name(value), 'property': prop, 'display': value}
               for prop, value in _claim_names(node)] if full_name else []
    return None, {'corporate_basis': encoding, 'organization_name': node.get('name') or node.get('legalName'),
                  'organization_aliases': aliases}


def corporate_brand_failure_reason(html, company, url):
    """Explain which part of the structured corporate proof is missing."""
    return corporate_brand_evidence(html, company, url)[0]


def corporate_brand_matches(html, company, url):
    """Require matching corporate branding bound to the independently fetched page."""
    return corporate_brand_failure_reason(html, company, url) is None


# Same-host page linked from the root that may carry the organization's JSON-LD.
_ORGANIZATION_PAGE_PATH = re.compile(
    r'^/(?:[a-z]{2}(?:-[a-z]{2})?/)?(?:about(?:-us)?|company|who-we-are|our-company|legal|imprint|impressum)/?$',
    re.I)


def organization_page_link(html, root_url):
    """The FIRST same-host About/Company/legal link in document order, or None.

    Deterministic and bounded: one candidate per root, path-based selection,
    exact same host as the fetched root, https only. No crawling.
    """
    soup = BeautifulSoup(html, 'html.parser')
    host = (urlsplit(root_url).hostname or '').casefold()
    for anchor in soup.find_all('a', href=True):
        target = urljoin(root_url, anchor['href']).partition('#')[0]
        parts = urlsplit(target)
        if (public_https_url(target) and (parts.hostname or '').casefold() == host
                and not parts.query and _ORGANIZATION_PAGE_PATH.match(parts.path or '')):
            return target
    return None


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


# "open roles" and "job listings" count as whole phrases only.
_BOARD_LINK = re.compile(r'view all jobs|search jobs|open positions|job openings|\b(?:open roles|job listings)\b', re.I)
_OTHER_PAGE_KINDS = frozenset({'blog', 'blogs', 'news', 'newsroom', 'press', 'partner', 'partners',
                               'customer', 'customers', 'client', 'clients'})


def _site_path(value):
    """Path segments of an address, without a leading locale such as en-US."""
    path = urlsplit(value).path.strip('/').split('/')
    return path[1:] if path and re.fullmatch(r'[a-z]{2}-[a-z]{2}', path[0], re.I) else path


def board_address(url):
    """(host, tenant or site) naming exactly one company's known job board, else None."""
    from src.enrichment.official_job_resolver import ats_type_for_url
    from src.verified_posting_identity import recruitment_scope
    host = (urlsplit(url).hostname or '').casefold()
    provider, tenant = ats_type_for_url(url), recruitment_scope(url)[1]
    if provider == 'workday':
        # One tenant can publish several sites; myworkdaysite.com hosts many tenants.
        tenant = '' if host.endswith('myworkdaysite.com') else ''.join(_site_path(url)[:1]).casefold()
    if not provider or not tenant or tenant == 'embed':
        return None
    return host, tenant


def is_other_kind_of_page(url):
    """A blog, news, partner or customer page: a board linked there may be another company's."""
    parts = urlsplit(url)
    return not _OTHER_PAGE_KINDS.isdisjoint(re.split(r'[^a-z0-9]+', f'{parts.hostname}/{parts.path}'.casefold()))


def discover_employer_candidates(job, client, *, deadline=None, corporate_leads=(), search_postings=()):
    from src.enrichment.official_job_resolver import (
        ats_type_for_url, is_aggregator_domain, looks_like_individual_posting_url,
    )
    from src.enrichment.ats import workday, greenhouse, lever, ashby, smartrecruiters
    from src.enrichment.careers_shell import greenhouse_board_scope, published_shell_board
    from src.verified_posting_identity import hosted_tenant_posting_scope, hosted_tenant_url_matches
    trace = job.setdefault('employer_discovery_trace', [])
    pages = PublicPages(client, trace, deadline=deadline, excluded_url=excluded_corporate_lead)
    company = str(job.get('company_name') or '')
    key = normalize_company_name(company)
    if not key or not job.get('title'):
        return []
    confirmed_brands = []
    from src import employer_ownership_registry as registry
    from src.verified_posting_identity import (
        INDEPENDENT_ROOT_SOURCES, recruitment_region_covers, recruitment_scope,
    )
    now = registry.now_utc()
    snapshot = job.get('employer_registry_snapshot') or {}
    snapshot_entries = [e for e in snapshot.get('entries', []) if e.get('employer_key') == key]
    # One single-use observation per discovery call: the ONLY admission source.
    observation_id = registry.open_observation(key, company, snapshot)
    job.setdefault('employer_registry_observations', []).append(observation_id)
    admissions = []   # this call's fresh admissions (also recorded in the observation)
    context = snapshot.get('context') or registry.authority_context_empty()
    cached = CAREERS_CACHE.get(key)
    proof = dict(cached[1]) if cached and time.monotonic() - cached[0] < CACHE_TTL_SECONDS else None
    if proof is not None and (
            registry.corporate_host(proof.get('corporate_url')) in context['quarantined_hosts']
            or (key, registry.corporate_host(proof.get('corporate_url'))) in context['blocked_roots']
            or any(e.get('validity_state') == registry.CONTRADICTED
                   and e.get('relationship_kind') == registry.KIND_RECRUITMENT
                   and registry.proof_covers_relationship(
                       proof, e['corporate_host'], (e['scope_provider'], e['scope_id']))
                   for e in snapshot_entries)
            or any(registry.scope_identity(proof.get(field)) in context['quarantined_scopes']
                   for field in ('careers_url', 'published_destination') if proof.get(field))):
        # An in-process proof may not outlive contradicted registry evidence.
        CAREERS_CACHE.pop(key, None)
        trace.append(dict(url=proof.get('corporate_url'), reason='cached_proof_dropped_registry_contradiction'))
        proof = None
    # P1c-2: an authoritative registry entry (valid, current policy, unexpired)
    # authorizes its EXACT recorded scope without refetching the corporate chain.
    registry_proofs = {}
    if proof is None:
        for entry in snapshot_entries:
            if (entry.get('relationship_kind') == registry.KIND_RECRUITMENT
                    and registry.snapshot_authority(entry, snapshot, now)):
                registry_proofs[(entry['scope_provider'], entry['scope_id'])] = registry.registry_proof(entry)
        if registry_proofs:
            trace.append(dict(reason='registry_ownership_reused', scopes=sorted(registry_proofs)))
    fresh_brand = None   # corporate admission evidence of the brand that produced a fresh proof
    root_outcomes = {}
    if proof is None and not registry_proofs:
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
            record_skipped_ownership_leads(job, [lead for lead in corporate_leads
                                                 if public_https_url(lead) and excluded_corporate_lead(lead)])
            leads = [lead for lead in corporate_leads
                     if public_https_url(lead) and not excluded_corporate_lead(lead)][:2]
            domain_hint = _company_domain_root(company)
            root_sources = dict.fromkeys(leads, 'search_lead')
            # A hostname supplied as the company name is a lead that still
            # requires a published careers link and corroborating inventory.
            # Discovery only: roots guessed from the normalized search name come
            # first. They are not independent roots, so they can never attest
            # ownership or be admitted; brand confirmation keeps the stored name.
            from src.enrichment.company_search_name import search_company_name
            search_name = search_company_name(company)
            if search_name and normalize_company_name(search_name) != key:
                root_sources.update({root: 'search_name' for root in corporate_roots(search_name)
                                     if root not in root_sources})
            # Independent generation from the stored name overrides any lead or
            # search-name label for the same root.
            root_sources.update({
                root: 'company_domain_hint' if root == domain_hint else 'generated'
                for root in corporate_roots(company)
            })
            roots = list(root_sources.items())[:4]
            # Expired or superseded registry entries only GUIDE: their (already
            # generated) independent root is probed first. No new root, no authority.
            guided = [e.get('corporate_root') for e in snapshot_entries
                      if not registry.snapshot_authority(e, snapshot, now)]
            roots.sort(key=lambda item: 0 if item[0] in guided else 1)
            parents = parent_roots_from_careers_leads(
                company, [*(candidate.url for candidate in search_postings), *leads])
            roots.extend((root, 'search_parent') for root in parents if root not in root_sources)
            for root, root_source in roots:
                # The scoped transport checks both initial roots and redirects.
                response = pages.get(root)
                if response is None:
                    root_outcomes[root] = 'unavailable'
                    continue
                final_root = str(response.url)
                if excluded_corporate_lead(final_root) or looks_like_individual_posting_url(final_root):
                    root_outcomes[root] = 'unqualified_final_root'
                    continue
                failure, organization = corporate_brand_evidence(response.text, company, final_root)
                organization_page = None
                page = None
                if failure == 'organization_data_missing':
                    # Approved alternative (C): JSON-LD on ONE same-host About/
                    # Company/legal page linked from the root. One extra GET at
                    # most (plus redirects), inside the same PublicPages budget.
                    link = organization_page_link(response.text, final_root)
                    page = pages.get(link) if link else None
                    if page is not None and (page.url.host or '').casefold() == (
                            urlsplit(final_root).hostname or '').casefold():
                        linked_failure, organization = corporate_brand_evidence(
                            page.text, company, final_root, encodings=('A_jsonld',))
                        if linked_failure is None:
                            failure, organization_page = None, str(page.url)
                            organization = dict(organization, corporate_basis='A_linked_page_jsonld')
                        else:
                            trace.append(dict(url=str(page.url), reason='organization_page_unconfirmed',
                                              detail=linked_failure))
                            if linked_failure in _CONTRADICTING_ROOT_OUTCOMES:
                                # A contradiction found on the linked page is not
                                # downgraded to the root's 'data missing'.
                                failure = linked_failure
                    elif link:
                        trace.append(dict(url=link, reason='organization_page_unavailable_or_cross_host'))
                if failure == 'organization_data_missing':
                    # P10: missing metadata is not a contradiction. ATS links the
                    # already-fetched pages publish become UNTRUSTED leads only.
                    same_host_page = page is not None and (page.url.host or '').casefold() == (
                        urlsplit(final_root).hostname or '').casefold()
                    record_untrusted_ats_leads(job, [(response.text, final_root)] + (
                        [(page.text, str(page.url))] if same_host_page else []))
                    if root_source == 'search_lead':
                        # J-09: a board inside the company's own careers page. Only search supplies
                        # careers pages; the other roots are home pages, which are never used for this.
                        from src.enrichment import embedded_boards
                        embedded_boards.record(job, [(response.text, final_root)])
                if failure:
                    # Capture revalidation at the probe, before a later request
                    # or batch save can reorder this observation.
                    for outcome in _registry_revalidation_outcomes(
                            key, snapshot_entries, {root: failure}, (), now, snapshot):
                        registry.record_revalidation(observation_id, outcome)
                    trace.append(dict(url=final_root, reason='corporate_brand_unconfirmed', detail=failure))
                    continue
                root_outcomes[root] = 'confirmed'
                brand = dict(company=key, corporate_root=root, root_source=root_source,
                             corporate_url=final_root)
                confirmed_brands.append(brand)
                trace.append(dict(brand, url=final_root, reason='corporate_brand_confirmed',
                                  corporate_basis=(organization or {}).get('corporate_basis')))
                brand_admission = None
                if root_source in INDEPENDENT_ROOT_SOURCES:
                    # Fresh A evidence on an independent root: corporate identity
                    # (and the organization's own asserted names) may be admitted.
                    brand_admission = dict(brand, **organization, kind=registry.KIND_CORPORATE_ROOT,
                                           company_name=company, organization_page_url=organization_page)
                    admissions.append(brand_admission)
                    registry.record_admission(observation_id, brand_admission)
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
                    fresh_brand = brand_admission
                    trace.append(dict(url=target, reason='published_careers_link_found'))
                    break
                if not proof and brand_admission is not None:
                    shell_board = published_shell_board(soup, final_root, pages)
                    if greenhouse_board_scope(shell_board):
                        proof = dict(brand, careers_url=shell_board, rendered_careers_board=True,
                                     basis='fetched_corporate_brand_and_published_careers_link')
                        fresh_brand = brand_admission
                        trace.append(dict(url=shell_board, reason='published_careers_link_found'))
                if proof:
                    break
                trace.append(dict(url=str(response.url), reason='published_careers_link_missing'))
    queue = [proof['careers_url']] if proof else [
        p['published_destination'] for p in registry_proofs.values() if p.get('published_destination')]
    published_links = set(queue)
    careers_page_boards = {}   # link on the employer's own careers page -> the exact board it names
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
        current = proof if not registry_proofs else registry_proofs.get(recruitment_scope(url))
        scope_guard = None
        if current and current.get('rendered_careers_board'):
            rendered_tenant = greenhouse_board_scope(current['careers_url'])
            if not rendered_tenant:
                continue
            scope_guard = lambda target: greenhouse_board_scope(target) == rendered_tenant
        elif current and registry_proofs:
            scope_guard = lambda target: recruitment_region_covers(current['published_destination'], target)
        response = pages.get(url, allowed_url=scope_guard)
        if response is None:
            trace.append(dict(url=url, reason='careers_inventory_unavailable'))
            continue
        final = str(response.url)
        # Careers redirects may lead to an ATS, but never an aggregator.
        if excluded_corporate_lead(final):
            continue
        if registry_proofs:
            # Registry authority covers its exact recorded scope only.
            current = registry_proofs.get(recruitment_scope(final))
            if current is None or not recruitment_region_covers(current['published_destination'], final):
                trace.append(dict(url=final, reason='registry_scope_not_covering'))
                continue
        soup = BeautifulSoup(response.text, 'html.parser')
        # A published external careers link is not permission to trust an
        # arbitrary redirected landing page. Require employer branding or a
        # link back to the corporate site in that fetched inventory.
        corporate_host = urlsplit(current['corporate_url']).hostname
        branded = key in normalize_company_name(soup.title.get_text() if soup.title else '')
        backlink = any(urlsplit(urljoin(final, a['href'])).hostname == corporate_host
                       for a in soup.find_all('a', href=True))
        known_tenant = (ats_type_for_url(final) and urlsplit(final).hostname == urlsplit(current['careers_url']).hostname
                        and _site_path(final)[:1] == _site_path(current['careers_url'])[:1])
        linked_board = careers_page_boards.get(url)
        own_board = linked_board is not None and board_address(final) == linked_board
        # A registry-covered destination's relationship IS the recorded B chain.
        if not registry_proofs and not branded and not backlink and not known_tenant and not own_board:
            trace.append(dict(url=final, reason='careers_employer_relationship_unconfirmed'))
            continue
        final_host = urlsplit(final).hostname
        if url in published_links and urlsplit(url).hostname == final_host:
            published_inventories[final_host] = (url, final)
        if url in published_links:
            published_destinations.setdefault(recruitment_scope(final), final)
            if fresh_brand is not None and current is proof:
                # Fresh A -> B/C: the published link (or its redirect chain) from
                # the confirmed independent root reached this exact destination.
                recruitment_admission = dict(fresh_brand, kind=registry.KIND_RECRUITMENT,
                                             basis='fetched_corporate_brand_and_published_careers_link',
                                             careers_url=url, published_destination=final)
                admissions.append(recruitment_admission)
                registry.record_admission(observation_id, recruitment_admission)
        on_corporate_site = (_corporate_host(final) == _corporate_host(current['corporate_url'])
                             or _corporate_host(final).endswith('.' + _corporate_host(current['corporate_url'])))
        cache_attested_careers(key, current)
        current['platforms'] = sorted(set(current.get('platforms', [])) | set(platform_evidence(soup, final)))
        # Retain positive employer/platform evidence even when this title is
        # absent. It is not a cached negative assertion about job inventory.
        cache_attested_careers(key, current)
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
                api = pages.get(endpoints[provider],
                                follow_redirects=not current.get('rendered_careers_board'),
                                allowed_url=scope_guard if registry_proofs else None)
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
        trace.append(dict(url=final, reason='careers_inventory_extracted', candidates_found=len(found)))
        ranked = filter_and_rank_candidates(job, found, max_results=5)
        trace.append(dict(url=final, reason='careers_inventory_candidates',
                          candidates_found=len(ranked)))
        before_admission = len(candidates)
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
            if own_board and (board_address(candidate.url) or ('', ''))[1] != linked_board[1]:
                continue   # another tenant or site on the same host
            published, _ = published_inventories.get(final_host, (None, None))
            evidence = dict(current, careers_url=published or current['careers_url'],
                            inventory_url=final, posting_url=candidate.url)
            # The end of a published careers link's redirect chain, when it is
            # this inventory's recruitment scope. A tenant reached only through
            # another board's links has none and is not attested.
            destination = published_destinations.get(recruitment_scope(final))
            if destination and destination != evidence['careers_url'] and not registry_proofs:
                evidence['published_destination'] = destination
            # P1c-1: an ATS-hosted posting is employer-sourced only when this chain
            # attests ownership of its exact tenant (independent root). Otherwise
            # it may still be found and matched, never labelled 'employer'.
            from src.verified_posting_identity import employer_ownership_attested, is_ats_hosted_posting
            if is_ats_hosted_posting(candidate.url) and not employer_ownership_attested(evidence, candidate.url):
                trace.append(dict(url=candidate.url, reason='ats_tenant_ownership_not_attested'))
                continue
            candidates.append(replace(candidate, source='employer', employer_provenance=evidence))
        trace.append(dict(url=final, reason='careers_inventory_admitted',
                          candidates_found=len(candidates) - before_admission))
        if candidates:
            break
        if current.get('rendered_careers_board'):
            continue
        own_careers_page = (on_corporate_site and current is proof and url == proof['careers_url']
                            and not is_other_kind_of_page(url) and not is_other_kind_of_page(final))
        queue.extend(inventory_search_urls(soup, final, str(job['title'])))
        for a in soup.find_all('a', href=True):
            target = urljoin(final, a['href'])
            if target in visited or not public_https_url(target) or is_aggregator_domain(target):
                continue
            label = a.get_text(' ', strip=True)
            if _BOARD_LINK.search(label):
                target_host = urlsplit(target).hostname
                if target_host == final_host or ats_type_for_url(target):
                    if on_corporate_site:
                        # Published on the employer's own verified domain.
                        published_links.add(target)
                        if own_careers_page and (board := board_address(target)):
                            careers_page_boards[target] = board
                    queue.append(target)
                elif target_host in search_hosts and not excluded_corporate_lead(target) and on_corporate_site:
                    # Only a verified same-domain careers page can publish
                    # a new external board for these search candidates.
                    published_links.add(target)
                    queue.append(target)
    if candidates and proof is not None:
        cache_attested_careers(key, proof)
        job['employer_careers_provenance'] = proof
    elif search_postings and not candidates:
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
    for outcome in _registry_revalidation_outcomes(key, snapshot_entries, root_outcomes, admissions, now, snapshot):
        registry.record_revalidation(observation_id, outcome)
    return list({c.url: c for c in candidates}.values())


_CONTRADICTING_ROOT_OUTCOMES = frozenset({
    'organization_name_mismatch', 'organization_host_mismatch', 'organization_conflict'})


def _registry_revalidation_outcomes(key, entries, root_outcomes, admissions, now, snapshot=None):
    """Classify probed roots and their registry relationships.

    Only entries whose root was actually probed are classified. A success is
    recorded by the fresh admission itself. Contradiction: the root now names
    another organization, binds another host, or its published careers link now
    leads to a different recruitment scope. Anything else (unavailable, data
    missing, budget, link missing) is a failed/transient revalidation that never
    extends or restores validity.
    """
    from src import employer_ownership_registry as registry
    outcomes = []
    for entry in entries:
        observed = root_outcomes.get(entry.get('corporate_root'))
        if observed is None or entry.get('status_reason') == registry.QUARANTINE_REASON:
            continue
        base = dict(entry_id=entry['entry_id'], employer_key=key)
        if observed in _CONTRADICTING_ROOT_OUTCOMES:
            outcomes.append(dict(base, outcome=registry.OUTCOME_CONTRADICTION, reason=observed))
        elif registry.snapshot_authority(entry, snapshot or {}, now) or entry.get('validity_state') != registry.VALID:
            continue
        elif observed != 'confirmed':
            outcomes.append(dict(base, outcome=registry.OUTCOME_TRANSIENT, reason=observed))
        elif entry.get('relationship_kind') == registry.KIND_RECRUITMENT:
            fresh = {registry.scope_identity(a.get('published_destination')) for a in admissions
                     if a.get('kind') == registry.KIND_RECRUITMENT
                     and registry.corporate_host(a.get('corporate_url')) == entry.get('corporate_host')}
            if (entry.get('scope_provider'), entry.get('scope_id')) in fresh:
                continue   # refreshed by the fresh admission
            outcomes.append(dict(base, outcome=registry.OUTCOME_CONTRADICTION if fresh else registry.OUTCOME_TRANSIENT,
                                 reason='published_destination_changed' if fresh else 'published_destination_unconfirmed'))
    return outcomes
