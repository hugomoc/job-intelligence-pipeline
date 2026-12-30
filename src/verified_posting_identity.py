"""Verified cross-source posting identity helpers.

Exact posting identity stays source-specific. The helpers here support a second
identity layer that can link records from different sources only after an
official employer/ATS posting has been verified.
"""

from __future__ import annotations

from src.job_domains import is_third_party_url

import hashlib
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


TRACKING_QUERY_PARAMETERS = {
    "ao",
    "campaign",
    "cb",
    "clickid",
    "cs",
    "fbclid",
    "gclid",
    "guid",
    "igshid",
    "imp_id",
    "mc_cid",
    "mc_eid",
    "mkt_tok",
    "ref",
    "ref_src",
    "referrer",
    "s",
    "src",
    "t",
    "tr",
    "uid",
    "uido",
    "utm_campaign",
    "utm_content",
    "utm_id",
    "utm_medium",
    "utm_source",
    "utm_term",
    "vt",
}

JOB_ID_QUERY_PARAMETERS = {
    "gh_jid",
    "jid",
    "job_id",
    "jobid",
    "postingid",
    "requisitionid",
    "reqid",
}

KNOWN_OFFICIAL_HOST_MARKERS = (
    "ashbyhq.com",
    "greenhouse.io",
    "icims.com",
    "lever.co",
    "myworkdayjobs.com",
    "smartrecruiters.com",
    "workdayjobs.com",
)

VERIFIED_KEY_TRUST_TRUSTED = "trusted"
VERIFIED_KEY_TRUST_UNTRUSTED = "untrusted"
VERIFIED_KEY_TRUST_CONFLICT = "conflict"

VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED = "official_found_verified"
VERIFIED_KEY_SOURCE_DIRECT_ATS_SOURCE = "direct_ats_source"
VERIFIED_KEY_SOURCE_SOURCE_REDIRECT_VERIFIED = "source_redirect_verified"
VERIFIED_KEY_SOURCE_EMBEDDED_OFFICIAL_DESTINATION = (
    "embedded_official_destination"
)
VERIFIED_KEY_SOURCE_ACCEPTED_DIRECT_CANDIDATE = "accepted_direct_candidate"
VERIFIED_KEY_SOURCE_EXPLICIT_REQUISITION_ID = "explicit_requisition_id"
VERIFIED_KEY_SOURCE_VERIFIED_REUSE = "verified_reuse"
# P1c-1: the only ownership-grade key provenance. Written forward-only when the
# employer's ownership of the recruitment destination was independently attested
# (A -> B/C chain from an independent corporate root). Historical labels above
# remain trusted posting identity, never ownership evidence.
VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP = "employer_ownership_verified"

TRUSTED_VERIFIED_KEY_SOURCES = {
    VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP,
    VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED,
    VERIFIED_KEY_SOURCE_DIRECT_ATS_SOURCE,
    VERIFIED_KEY_SOURCE_SOURCE_REDIRECT_VERIFIED,
    VERIFIED_KEY_SOURCE_EMBEDDED_OFFICIAL_DESTINATION,
    VERIFIED_KEY_SOURCE_ACCEPTED_DIRECT_CANDIDATE,
    VERIFIED_KEY_SOURCE_EXPLICIT_REQUISITION_ID,
    VERIFIED_KEY_SOURCE_VERIFIED_REUSE,
}

TITLE_REPLACEMENTS = (
    (r"\bsr\.?\b", "senior"),
    (r"\bjr\.?\b", "junior"),
    (r"\bbi\b", "business intelligence"),
    (r"\beng\b", "engineer"),
)

COMPANY_SUFFIXES = {
    "co",
    "company",
    "corp",
    "corporation",
    "inc",
    "incorporated",
    "llc",
    "ltd",
}


def normalize_verified_key_source(value: object) -> str:
    """Normalize a stored verified-key provenance label."""
    return str(value or "").strip().casefold()


def normalize_verified_key_trust(value: object) -> str:
    """Normalize a stored verified-key trust state."""
    return str(value or "").strip().casefold()


def verified_key_metadata_is_trusted(
    source: object,
    trust: object,
) -> bool:
    """Return true only for explicitly trusted provenance metadata."""
    return (
        normalize_verified_key_trust(trust) == VERIFIED_KEY_TRUST_TRUSTED
        and normalize_verified_key_source(source)
        in TRUSTED_VERIFIED_KEY_SOURCES
    )


def normalize_verified_source(value: object) -> str:
    """Normalize a source label for source-independent metadata display."""
    return normalize_loose_text(str(value or ""))


def normalize_loose_text(value: str | None) -> str:
    if not value:
        return ""

    normalized = unicodedata.normalize("NFKD", value)
    normalized = normalized.casefold()
    normalized = normalized.replace("&", " and ")
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def normalize_candidate_title(value: str | None) -> str:
    """Normalize titles for likely-duplicate candidate discovery only."""
    normalized = normalize_loose_text(value)

    for pattern, replacement in TITLE_REPLACEMENTS:
        normalized = re.sub(pattern, replacement, normalized)

    return re.sub(r"\s+", " ", normalized).strip()


def normalize_candidate_company(value: str | None) -> str:
    """Normalize company names for candidate discovery, not proof."""
    tokens = [
        token
        for token in normalize_loose_text(value).split()
        if token not in COMPANY_SUFFIXES
    ]

    return " ".join(tokens)


def normalize_candidate_location(value: str | None) -> str:
    """Normalize common remote-US location variants for duplicate discovery."""
    normalized = normalize_loose_text(value)

    if not normalized:
        return ""

    has_remote = bool(re.search(r"\b(remote|remote only|work from home)\b", normalized))
    has_us = bool(
        re.search(
            r"\b(united states|usa|u s|us|america|remote us|us remote)\b",
            normalized,
        )
    )

    if has_remote and has_us:
        return "remote-us"

    if has_remote:
        return "remote"

    normalized = re.sub(r"\bunited states\b", "us", normalized)
    normalized = re.sub(r"\busa\b", "us", normalized)
    return re.sub(r"\s+", " ", normalized).strip()


def candidate_duplicate_fingerprint(
    title: str | None,
    company: str | None,
    location: str | None,
) -> str:
    """Return a fuzzy candidate key for discovery, never status propagation."""
    return "|".join(
        (
            normalize_candidate_title(title),
            normalize_candidate_company(company),
            normalize_candidate_location(location),
        )
    )


def normalize_official_url(value: str | None) -> str:
    """Normalize official URLs while preserving identity-bearing parameters."""
    if not value:
        return ""

    raw_url = str(value).strip()
    if not raw_url:
        return ""

    parsed = urlsplit(raw_url)
    scheme = parsed.scheme.casefold() or "https"
    hostname = (parsed.hostname or "").casefold()
    netloc = f"{hostname}:{parsed.port}" if parsed.port else hostname
    path = re.sub(r"/+", "/", parsed.path or "/")

    if path != "/":
        path = path.rstrip("/")

    kept_query_parameters = [
        (key, query_value)
        for key, query_value in parse_qsl(
            parsed.query,
            keep_blank_values=True,
        )
        if key.casefold() not in TRACKING_QUERY_PARAMETERS
        and not key.casefold().startswith("utm_")
    ]
    kept_query_parameters.sort(key=lambda item: (item[0].casefold(), item[1]))

    return urlunsplit(
        (
            scheme,
            netloc,
            path,
            urlencode(kept_query_parameters, doseq=True),
            "",
        )
    )


def _path_match(pattern: str, url: str) -> str:
    match = re.search(pattern, url, flags=re.IGNORECASE)
    return match.group(1) if match else ""


def workday_posting_scope(url: str) -> tuple[str, str, str] | None:
    """Parse tenant/site/posting, without granting fetched identity trust."""
    p = urlsplit(url)
    host = (p.hostname or '').casefold()
    if p.scheme != 'https' or p.username or p.password or p.port not in (None, 443):
        return None
    if not host.endswith(('.myworkdayjobs.com', '.myworkdaysite.com', '.workdayjobs.com')):
        return None
    parts = p.path.strip('/').split('/')
    if parts and re.fullmatch(r'[a-z]{2}(?:-[a-z]{2})?', parts[0], re.I):
        parts = parts[1:]
    if len(parts) not in (3, 4) or parts[1] != 'job' or not all(parts):
        return None
    return host, parts[0], parts[-1]


def is_short_workday_posting(url: str) -> bool:
    scope = workday_posting_scope(url)
    if not scope:
        return False
    parts = urlsplit(url).path.strip('/').split('/')
    return len(parts[parts.index('job') + 1:]) == 1


def breezy_posting_scope(url: str) -> tuple[str, str] | None:
    p = urlsplit(url)
    host = (p.hostname or '').casefold()
    if (p.scheme != 'https' or p.username or p.password or p.port not in (None, 443)
            or not re.fullmatch(r'[a-z0-9][a-z0-9-]*\.breezy\.hr', host)):
        return None
    match = re.fullmatch(r'/p/([a-f0-9]{12})(?:-[a-zA-Z0-9_-]+)?(?:/apply)?/?', p.path)
    return (host, match.group(1)) if match else None


_UUID = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
# Pinpoint product hosts that are not employer tenants.
_PINPOINT_RESERVED_SUBDOMAINS = frozenset({'www', 'app', 'api', 'help', 'support', 'status', 'blog', 'developers'})
RIPPLING_ATS_HOST = 'ats.rippling.com'


def _plain_https(url: str):
    p = urlsplit(url)
    if p.scheme != 'https' or p.username or p.password or p.port not in (None, 443):
        return None
    return p


def pinpoint_posting_scope(url: str) -> tuple[str, str] | None:
    """https://{tenant}.pinpointhq.com/postings/{uuid}; the tenant is the host."""
    p = _plain_https(url)
    if p is None:
        return None
    host = (p.hostname or '').casefold()
    tenant = re.fullmatch(r'([a-z0-9][a-z0-9-]*)\.pinpointhq\.com', host)
    if not tenant or tenant.group(1) in _PINPOINT_RESERVED_SUBDOMAINS:
        return None
    match = re.fullmatch(rf'/postings/({_UUID})/?', p.path, re.I)
    return (host, match.group(1).lower()) if match else None


def rippling_posting_scope(url: str) -> tuple[str, str] | None:
    """https://ats.rippling.com/{tenant}/jobs/{uuid}; the tenant is the path slug."""
    p = _plain_https(url)
    if p is None or (p.hostname or '').casefold() != RIPPLING_ATS_HOST:
        return None
    match = re.fullmatch(rf'/([a-z0-9][a-z0-9-]*)/jobs/({_UUID})/?', p.path, re.I)
    return (match.group(1).casefold(), match.group(2).lower()) if match else None


_WORKABLE_HOST = 'apply.workable.com'
_MANATAL_HOST = 'www.careers-page.com'
_TENANT_LABEL = r'[a-z0-9][a-z0-9-]*'
_RESERVED_TENANT_LABELS = frozenset({'www', 'app', 'api', 'help', 'support', 'status', 'blog'})


def additive_ats_posting_scope(url: str) -> tuple[str, str, str] | None:
    """(platform, tenant, posting id) for Workable, JazzHR, Avature, CareerPlug and
    careers-page.com (Manatal) postings.

    Tenant-qualified, like the Lever/Ashby path rules: Workable's tenant is the
    account path slug on apply.workable.com; JazzHR's and Avature's tenant is
    the exact subdomain host. Listing pages and tenantless short links return None.
    """
    p = _plain_https(str(url or ''))
    if p is None:
        return None
    host = (p.hostname or '').casefold().rstrip('.')
    segments = [s for s in p.path.split('/') if s]
    if host == _WORKABLE_HOST:
        if (len(segments) in (3, 4) and segments[1] == 'j'
                and re.fullmatch(_TENANT_LABEL, segments[0], re.I)
                and re.fullmatch(r'[A-Za-z0-9]{6,16}', segments[2])
                and segments[3:] in ([], ['apply'])):
            return ('workable', segments[0].casefold(), segments[2].upper())
        return None
    tenant = re.fullmatch(rf'({_TENANT_LABEL})\.applytojob\.com', host)
    if tenant:
        if (tenant.group(1) not in _RESERVED_TENANT_LABELS and len(segments) >= 2
                and segments[0] == 'apply' and re.fullmatch(r'[A-Za-z0-9]{6,24}', segments[1])):
            return ('jazzhr', host, segments[1])
        return None
    tenant = re.fullmatch(rf'({_TENANT_LABEL})\.careerplug\.com', host)
    if tenant:
        # /jobs/{id} only; its /apps/new application form is never a posting.
        if (tenant.group(1) not in _RESERVED_TENANT_LABELS | {'login'} and len(segments) == 2
                and segments[0] == 'jobs' and re.fullmatch(r'[0-9]{3,12}', segments[1])):
            return ('careerplug', host, segments[1])
        return None
    if host == _MANATAL_HOST:
        # www.careers-page.com/{company}/job/{code}; not /apply or /refer.
        if (len(segments) == 3 and segments[1] == 'job' and segments[0] != 'api'
                and re.fullmatch(_TENANT_LABEL, segments[0], re.I) and re.fullmatch(r'[A-Za-z0-9]{6,12}', segments[2])):
            return ('manatal', segments[0].casefold(), segments[2].upper())
        return None
    tenant = re.fullmatch(rf'({_TENANT_LABEL})\.avature\.net', host)
    if tenant:
        if tenant.group(1) in _RESERVED_TENANT_LABELS:
            return None
        lowered = [s.casefold() for s in segments]
        ids = {v for k, v in parse_qsl(p.query) if k.casefold() == 'jobid' and re.fullmatch(r'[0-9]+', v)}
        if 'jobdetail' in lowered and segments and re.fullmatch(r'[0-9]+', segments[-1]):
            ids.add(segments[-1])
        if 'jobdetail' in lowered and len(ids) == 1:
            return ('avature', host, ids.pop())
        return None
    return None


def is_additive_ats_host(host: str) -> bool:
    host = (host or '').casefold().rstrip('.')
    return (host == _WORKABLE_HOST or host.endswith('.applytojob.com')
            or host.endswith('.avature.net') or host.endswith('.careerplug.com')
            or host == 'careers-page.com' or host.endswith('.careers-page.com'))


def hosted_tenant_posting_scope(url: str) -> tuple[str, str, str] | None:
    """(platform, tenant, posting id) for tenant-hosted Pinpoint/Rippling postings.

    Like Breezy, these URLs only locate a posting. The ATS tenant name and the
    posting's self-declared employer never establish employer ownership.
    """
    scope = pinpoint_posting_scope(url)
    if scope:
        return ('pinpoint', scope[0], scope[1])
    scope = rippling_posting_scope(url)
    if scope:
        return ('rippling', scope[0], scope[1])
    return None


def is_hosted_tenant_board_host(host: str) -> bool:
    host = (host or '').casefold()
    return (host == 'pinpointhq.com' or host.endswith('.pinpointhq.com')
            or host == RIPPLING_ATS_HOST or host.endswith('.' + RIPPLING_ATS_HOST))


def hosted_tenant_url_matches(url: str | None, platform: str, tenant: str) -> bool:
    """True when a careers/inventory URL belongs to exactly this ATS tenant."""
    p = _plain_https(str(url or ''))
    if p is None:
        return False
    host = (p.hostname or '').casefold()
    if platform == 'pinpoint':
        return host == tenant
    if platform == 'rippling':
        segments = [s for s in p.path.split('/') if s]
        return host == RIPPLING_ATS_HOST and bool(segments) and segments[0].casefold() == tenant
    return False


# P1c-1: hosted tenants (Pinpoint, Rippling, Breezy) require an independently
# attested chain. Reciprocal links from a posting-declared website and proofs
# reconstructed from stored records are discovery evidence only.
OWNERSHIP_CHAIN_BASIS = 'fetched_corporate_brand_and_published_careers_link'
# P1c-2: an authoritative entry of the persistent ownership registry, i.e. an
# A -> B/C chain proven earlier and still valid. Never cached in process; the
# save boundary re-reads the stored entry (src/employer_ownership_registry.py).
REGISTRY_BASIS = 'employer_ownership_registry_entry'
HOSTED_TENANT_PROVENANCE_BASES = frozenset({OWNERSHIP_CHAIN_BASIS, REGISTRY_BASIS})


EMPLOYER_POSTING_HOST_BASIS = 'fetched_employer_posting_host'

# Roots established without a search result, posting or stored record.
INDEPENDENT_ROOT_SOURCES = frozenset({'generated', 'company_domain_hint'})

# Company evidence reported by the ATS itself for the exact fetched posting.
# Posting text (e.g. an EEO statement) and values copied from the alert onto a
# discovery candidate are not company evidence.
ATS_COMPANY_EVIDENCE_SOURCES = frozenset({
    'jobposting_json_ld',          # ATS-hosted JobPosting.hiringOrganization
    'greenhouse_remix_jobPost',    # Greenhouse page data bound to the posting URL
    'greenhouse_job_board_api',    # Greenhouse Job Board API detail
    # The job site's own data for the exact posting (J-08; src/enrichment/ats/board_postings.py).
    'oracle_requisition_api',      # Oracle Recruiting Cloud requisition detail: LegalEmployer
    'bamboohr_careers_api',        # BambooHR account's careers data
    'gem_job_board_api',           # Gem job board API: company_name
})


class OwnershipEvidenceError(ValueError):
    """A save or verification claimed employer ownership without qualified proof."""


# Multi-tenant recruiting platforms without a supported tenant parser. Their
# hostname is shared by every customer, so host scope proves nothing about which
# employer owns a posting. Classification only: no adapter, no employer list.
SHARED_RECRUITING_PLATFORM_DOMAINS = ('ultipro.com',)


def is_shared_recruiting_platform(url):
    """Hostname-boundary match (``ultipro.com`` or ``*.ultipro.com`` only)."""
    try:
        host = (urlsplit(str(url or '')).hostname or '').casefold()
    except ValueError:
        return False
    return any(host == domain or host.endswith('.' + domain) for domain in SHARED_RECRUITING_PLATFORM_DOMAINS)


def is_ats_hosted_posting(url):
    """ATS or hosted-tenant posting URL, whose host says nothing about the employer."""
    from src.enrichment.official_job_resolver import ats_type_for_url
    text = str(url or '')
    host = (urlsplit(text).hostname or '').casefold() if text else ''
    return bool(ats_type_for_url(text) or hosted_tenant_posting_scope(text)
                or breezy_posting_scope(text) or host == 'breezy.hr' or host.endswith('.breezy.hr')
                or is_hosted_tenant_board_host(host) or is_shared_recruiting_platform(text))


def recruitment_scope(url):
    """(provider, tenant) for ATS/hosted URLs, else ('host', hostname)."""
    from src.enrichment.official_job_resolver import ats_type_for_url
    text = str(url or '')
    try:
        parts = urlsplit(text)
    except ValueError:
        return ('', '')
    host = (parts.hostname or '').casefold()
    segments = [s for s in parts.path.split('/') if s]
    if is_shared_recruiting_platform(text):
        # Unvalidatable: no supported tenant boundary on a shared host.
        return ('shared_platform', '')
    hosted = hosted_tenant_posting_scope(text)
    if hosted:
        return (hosted[0], hosted[1].casefold())
    if host == _WORKABLE_HOST:
        # The account slug is the tenant; the shared host alone is never a scope.
        account = segments[0].casefold() if segments else ''
        return ('workable', '' if account in {'j', 'api'} else account)
    if host.endswith('.applytojob.com') or host.endswith('.avature.net'):
        return ('jazzhr' if host.endswith('.applytojob.com') else 'avature', host)
    if host.endswith('.careerplug.com'):
        from src.enrichment.ats.careerplug import tenant_host
        return ('careerplug', tenant_host(text) or '')
    if host == 'careers-page.com' or host.endswith('.careers-page.com'):
        from src.enrichment.ats.manatal import company_slug
        return ('manatal', company_slug(text) or '')
    if host == RIPPLING_ATS_HOST and segments:
        return ('rippling', segments[0].casefold())
    if host.endswith('.pinpointhq.com'):
        return ('pinpoint', host)
    if host.endswith('.breezy.hr'):
        return ('breezy', host)
    provider = ats_type_for_url(text)
    from src.enrichment.official_job_resolver import BOARD_READER_SITES
    if provider in BOARD_READER_SITES:
        # The company's account as the site's address names it; "" when it names none (Paylocity).
        from src.enrichment.ats.board_postings import account
        return (provider, account(text))
    if provider == 'greenhouse':
        if host.startswith('boards-api') and len(segments) >= 3 and segments[:2] == ['v1', 'boards']:
            return ('greenhouse', segments[2].casefold())
        return ('greenhouse', segments[0].casefold() if segments else '')
    if provider in ('lever', 'ashby', 'smartrecruiters'):
        return (provider, segments[0].casefold() if segments else '')
    if provider:
        return (provider, host)  # Workday, iCIMS and other host-scoped tenants
    return ('host', host)


def recruitment_region_covers(destination, url):
    """Bind known Greenhouse regions without changing stored registry keys."""
    from src.enrichment.ats.greenhouse import greenhouse_region
    region = greenhouse_region(destination)
    return region is None or region == greenhouse_region(url)


def employer_ownership_attested(proof, url):
    """True only for an A -> B/C chain from an independent root covering ``url``.

    A: structured organization evidence on an independently established root
    (generated or company-domain hint; redirects keep the root's class).
    B/C: the published careers link (or its redirect chain) led to the exact
    recruitment destination that hosts ``url``. Search-dependent roots, records
    and posting-declared websites never qualify.
    """
    proof = proof or {}
    if proof.get('basis') not in (OWNERSHIP_CHAIN_BASIS, EMPLOYER_POSTING_HOST_BASIS, REGISTRY_BASIS):
        return False
    if proof.get('root_source') not in INDEPENDENT_ROOT_SOURCES or not proof.get('company'):
        return False
    scope = recruitment_scope(url)
    if not scope[1]:
        return False
    if proof.get('basis') == REGISTRY_BASIS:
        return registry_claim_covers(proof, url)
    if proof.get('basis') == EMPLOYER_POSTING_HOST_BASIS:
        return not is_ats_hosted_posting(url) and employer_posting_host_in_scope(url, proof)
    # Only the published careers link or the end of its redirect chain
    # (published_destination) binds a tenant. An inventory page reached by
    # following links from another tenant's board is not published by the employer.
    destinations = [proof.get(field) for field in ('careers_url', 'published_destination') if proof.get(field)]
    return any(recruitment_scope(link) == scope and recruitment_region_covers(link, url)
               for link in destinations)


def same_specific_posting(left, right):
    """Same stored posting key AND the same exact recruitment scope.

    Stored keys (e.g. ``icims:5774``, ``greenhouse:101``) carry no tenant, so a
    key match alone can join postings of different employers. Supported URL
    aliases of one tenant (boards.greenhouse.io vs job-boards.greenhouse.io)
    keep the same scope and still match.
    """
    left_key, right_key = verified_posting_key_from_url(left), verified_posting_key_from_url(right)
    scope = recruitment_scope(left)
    return bool(left_key and left_key == right_key and scope[1] and scope == recruitment_scope(right)
                and recruitment_region_covers(left, right) and recruitment_region_covers(right, left))


def registry_claim_covers(proof, url):
    """Structural claim of a registry-derived proof: exact recorded scope, unexpired, current policy.

    Selection-time only. The save boundary re-reads the stored entry itself
    (enrich_jobs.ownership_validated_for_save); a claim is never authority.
    """
    from datetime import datetime
    from src import employer_ownership_registry as registry
    scope = registry.scope_identity(url)
    try:
        expires = datetime.fromisoformat(str(proof.get('registry_expires_at')))
    except (TypeError, ValueError):
        return False
    return bool(scope and list(scope) == list(proof.get('registry_scope') or [])
                and recruitment_region_covers(proof.get('published_destination'), url)
                and proof.get('registry_policy_version') == registry.POLICY_VERSION
                and registry.now_utc() < expires and proof.get('registry_entry_id'))


def ownership_claim_supports(proof, url, company):
    """SELECTION-TIME structural check of an ownership claim (chain or registry).

    Never save-time authority: the save boundary validates a registry claim
    against the persisted entry and a chain against its admitted registry entry
    (enrich_jobs.ownership_registry_entry_for_save).
    """
    if (proof or {}).get('basis') == REGISTRY_BASIS:
        return _ownership_proof_binds(proof, url, company)
    return ownership_chain_supports(proof, url, company)


def ownership_chain_supports(proof, url, company):
    """Structural check of an in-process A -> B/C CHAIN for this exact posting.

    Registry-derived proofs are not chains: they are rejected here and must be
    validated against the persisted registry entry.

    The chain must belong to this employer (exact normalized name; a generated
    or domain-hint root derived from that name), its published destination must
    cover the posting's recruitment scope, and the posting it was attached to
    must be this same specific posting.
    """
    proof = proof or {}
    if proof.get('basis') not in (OWNERSHIP_CHAIN_BASIS, EMPLOYER_POSTING_HOST_BASIS):
        return False
    return _ownership_proof_binds(proof, url, company)


def _ownership_proof_binds(proof, url, company):
    from src.enrichment.job_identity import normalize_company_name
    from src.enrichment.employer_careers import corporate_roots
    proof = proof or {}
    expected = normalize_company_name(company)
    if not expected or proof.get('company') != expected:
        return False
    if not employer_ownership_attested(proof, url):
        return False
    if proof.get('corporate_root') not in corporate_roots(company):
        return False
    posting = proof.get('posting_url') or ''
    return bool(posting and (same_specific_posting(posting, url)
                             or (proof.get('basis') == EMPLOYER_POSTING_HOST_BASIS
                                 and posting_urls_equivalent(posting, url))))


def ats_company_agrees(alert_company, result, aliases=()):
    """Exact normalized agreement with the company reported by the ATS itself.

    ``aliases`` are alias keys independently established for the alert's
    employer (registry, P1c-2): names asserted by the same controlling
    organization on its confirmed corporate host. Never fuzzy similarity.
    """
    from src.enrichment.job_identity import employer_names_equivalent, normalize_company_name
    expected = normalize_company_name(alert_company)
    reported_company = getattr(result, 'resolved_company', None)
    reported = normalize_company_name(reported_company)
    # Exact after case, legal-suffix and diacritic normalization ("ŌURA" == "Oura").
    return bool(expected and reported
                and (expected == reported or employer_names_equivalent(alert_company, reported_company)
                     or reported in set(aliases or ()))
                and not getattr(result, 'company_evidence_conflict', False)
                and getattr(result, 'resolved_company_source', None) in ATS_COMPANY_EVIDENCE_SOURCES)


_PHENOM_EMPLOYER_POSTING = re.compile(r'/[a-z]{2}/[a-z]{2}/job/([0-9]+)/[^/]+/?', re.I)
_EMPLOYER_ID_PATHS = (
    re.compile(r'/careers/([0-9a-f]{10})/?', re.I),
    _PHENOM_EMPLOYER_POSTING,
    re.compile(r'/[a-z]{2}(?:[-_][a-z]{2})?/careers?/jobdetail/(?:[^/]+/)?([0-9]+)/?', re.I),
)


def employer_posting_path_id(url):
    """Extract a concrete ID on the employer URL forms supported by host proof."""
    try:
        path = urlsplit(url).path
    except (TypeError, ValueError):
        return ''
    for pattern in _EMPLOYER_ID_PATHS:
        match = pattern.fullmatch(path)
        if match:
            return match[1]
    return ''


def is_localized_employer_posting(url):
    """Recognize the ID-before-title employer form without granting trust."""
    try:
        return bool(_PHENOM_EMPLOYER_POSTING.fullmatch(urlsplit(url).path))
    except (TypeError, ValueError):
        return False


def employer_posting_host_in_scope(url, proof):
    """Require a generated/trusted root or a complete published careers chain."""
    from src.enrichment.employer_careers import corporate_roots, excluded_corporate_lead, public_https_url

    if not public_https_url(url) or excluded_corporate_lead(url) or not employer_posting_path_id(url):
        return False
    root = proof.get('corporate_root') or ''
    corporate = proof.get('corporate_url') or ''
    if not all(public_https_url(link) and not excluded_corporate_lead(link) for link in (root, corporate)):
        return False
    source = proof.get('root_source')
    if source == 'generated':
        if root not in corporate_roots(proof.get('company')):
            return False
    elif source == 'verified_record':
        if (root != corporate or not proof.get('verified_root_key')
                or proof['verified_root_key'] != verified_posting_key_from_url(root)):
            return False
    elif source not in ('search_lead', 'search_parent', 'company_domain_hint'):
        return False
    host = urlsplit(url).hostname
    parent = urlsplit(corporate).hostname.removeprefix('www.')
    if source in ('generated', 'verified_record') and (host == parent or host.endswith('.' + parent)):
        return True
    careers, inventory = (proof.get(field) or '' for field in ('careers_url', 'inventory_url'))
    return all(public_https_url(link) and not excluded_corporate_lead(link)
               and urlsplit(link).hostname == host for link in (careers, inventory))


# Structured identifier sources the posting page or ATS API reports for itself.
_FETCHED_POSTING_ID_SOURCES = frozenset({'jobposting_json_ld', 'greenhouse_job_board_api'})


def fetched_posting_identifier_conflict(url, result):
    """P10: the fetched Greenhouse posting's own identifier names ANOTHER posting.

    Greenhouse posting URLs carry the numeric job-post ID. When the page's
    structured JobPosting identifier (or the Job Board API ``id``) is a
    different numeric post ID, the URL and the fetched posting disagree about
    which posting this is, so neither can identify it. Non-numeric internal
    requisition codes are a different namespace and are not compared.
    """
    from src.enrichment.ats.greenhouse import greenhouse_posting_scope
    try:
        scope = greenhouse_posting_scope(url)
    except ValueError:
        return False
    fetched = str(getattr(result, 'resolved_job_id', None) or '').strip()
    return bool(scope and fetched.isdigit()
                and getattr(result, 'resolved_job_id_source', None) in _FETCHED_POSTING_ID_SOURCES
                and fetched != scope[2])


def fetched_posting_scope_valid(url, result, employer_provenance=None):
    """Additional fetched evidence required by the newly supported URL forms.

    URL-derived identifiers and discovery hints cannot license new trust.
    Existing long-form Workday keys retain their historical representation.
    """
    if fetched_posting_identifier_conflict(url, result):
        return False
    proof = employer_provenance or {}
    if is_shared_recruiting_platform(url):
        return False   # no tenant boundary can be validated on a shared host
    if (proof.get('basis') == EMPLOYER_POSTING_HOST_BASIS
            or (is_localized_employer_posting(url) and not is_known_official_or_ats_url(url))):
        from src.enrichment.job_identity import normalize_company_name
        posting_url = proof.get('posting_url') or ''
        expected_id = employer_posting_path_id(url).casefold()
        resolved_id = str(result.resolved_job_id or '').casefold()
        return bool(
            expected_id and employer_posting_host_in_scope(url, proof)
            and employer_posting_host_in_scope(posting_url, proof)
            and result.final_url
            and posting_urls_equivalent(posting_url, result.final_url, result.resolved_job_id)
            and posting_urls_equivalent(url, result.final_url, result.resolved_job_id)
            and (not result.canonical_url or posting_urls_equivalent(
                url, result.canonical_url, result.resolved_job_id))
            and (not resolved_id or resolved_id == expected_id)
            and url_requisition_ids(url) <= {expected_id}
            and proof.get('company')
            and proof['company'] == normalize_company_name(result.resolved_company)
        )
    host = (urlsplit(url).hostname or '').casefold()
    if (host == 'breezy.hr' or host.endswith('.breezy.hr')) and not breezy_posting_scope(url):
        return False
    if is_short_workday_posting(url) or breezy_posting_scope(url):
        explicit_ids = {v.casefold() for k, v in parse_qsl(urlsplit(url).query)
                        if k.casefold() in JOB_ID_QUERY_PARAMETERS and v}
        if explicit_ids and explicit_ids != {str(result.resolved_job_id or '').casefold()}:
            return False
    if is_short_workday_posting(url):
        scope = workday_posting_scope(url)
        req = str(result.resolved_job_id or '')
        return bool(req and result.resolved_job_id_source in {
            'jobposting_json_ld', 'workday_posting_api',
        } and re.search(r'_' + re.escape(req) + r'(?:-\d+)?$', scope[2], re.I))
    scope = breezy_posting_scope(url)
    if scope:
        from src.enrichment.job_identity import normalize_company_name
        proof = employer_provenance or {}
        return bool(result.resolved_job_id == scope[1]
                    and result.resolved_job_id_source == 'breezy_embedded_position'
                    and proof.get('company') == normalize_company_name(result.resolved_company)
                    and urlsplit(proof.get('careers_url', '')).hostname == scope[0]
                    and employer_ownership_attested(proof, url))
    if is_hosted_tenant_board_host(host) and not hosted_tenant_posting_scope(url):
        return False
    hosted = hosted_tenant_posting_scope(url)
    if hosted:
        platform, tenant, posting_id = hosted
        explicit_ids = {v.casefold() for k, v in parse_qsl(urlsplit(url).query)
                        if k.casefold() in JOB_ID_QUERY_PARAMETERS and v}
        if explicit_ids and explicit_ids != {posting_id}:
            return False
        from src.enrichment.job_identity import normalize_company_name
        proof = employer_provenance or {}
        # The fetched structured posting must be bound to this posting: its own
        # identifier or its declared canonical URL. Neither may be borrowed from
        # the discovery URL or a search result.
        bound = (str(result.resolved_job_id or '').casefold() == posting_id
                 or bool(result.canonical_url and posting_urls_equivalent(url, result.canonical_url)))
        return bool(bound
                    and result.resolved_title_source == 'jobposting_json_ld'
                    and result.resolved_company_source == 'jobposting_json_ld'
                    and proof.get('company')
                    and proof.get('company') == normalize_company_name(result.resolved_company)
                    and (hosted_tenant_url_matches(proof.get('careers_url'), platform, tenant)
                         or hosted_tenant_url_matches(proof.get('inventory_url'), platform, tenant))
                    and proof.get('basis') in HOSTED_TENANT_PROVENANCE_BASES
                    and employer_ownership_attested(proof, url))
    return True


def is_specific_job_posting_url(value: str | None) -> bool:
    """Return true only when a URL appears to identify one posting."""
    normalized_url = normalize_official_url(value)

    if not normalized_url:
        return False

    parsed = urlsplit(normalized_url)
    hostname = (parsed.hostname or "").casefold()
    path = parsed.path or "/"
    if hostname == 'breezy.hr' or hostname.endswith('.breezy.hr'):
        return breezy_posting_scope(normalized_url) is not None
    if is_hosted_tenant_board_host(hostname):
        return hosted_tenant_posting_scope(normalized_url) is not None
    if is_additive_ats_host(hostname):
        return additive_ats_posting_scope(normalized_url) is not None
    if is_short_workday_posting(normalized_url):
        return bool(re.search(r'_(?:JR|REQ|R|J)[-_]?\d+(?:-\d+)?$', path, re.I))
    query = {
        key.casefold(): query_value
        for key, query_value in parse_qsl(parsed.query, keep_blank_values=True)
        if query_value
    }

    if any(query.get(key) for key in JOB_ID_QUERY_PARAMETERS):
        return True

    if "greenhouse.io" in hostname:
        return bool(re.search(r"/jobs/[0-9]+(?:/|$)", path))

    if "lever.co" in hostname:
        path_parts = [part for part in path.split("/") if part]
        return len(path_parts) >= 2

    if hostname == "ashbyhq.com" or hostname.endswith(".ashbyhq.com"):
        return bool(re.search(r"/(?:job|jobs)/[^/]+(?:/|$)", path)
                    or re.fullmatch(r"/[^/]+/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/?", path, re.I))

    if "smartrecruiters.com" in hostname:
        path_parts = [part for part in path.split("/") if part]
        return len(path_parts) >= 2

    if "icims.com" in hostname:
        return bool(re.search(r"/jobs/[0-9]+(?:/|$)", path))

    if "workday" in hostname or "myworkdayjobs.com" in hostname:
        return bool(re.search(r"/(?:job|jobs)/[^/]+/[^/]+(?:/|$)", path))

    if hostname == "recruiting.paylocity.com" and re.match(r"/recruiting/jobs/details(?:/|$)", path, re.I):
        # /Recruiting/Jobs/Details/<posting ID>, optionally followed by the company's and the
        # title's names: one numeric posting ID only (J-18, user approval, December 30, 2026).
        return bool(re.fullmatch(r"/recruiting/jobs/details/\d+(?:/(?!\d+(?:/|$))[^/]+){0,2}/?", path, re.I))

    # Phenom-style localized employer pages put the numeric ID before the slug.
    if _PHENOM_EMPLOYER_POSTING.fullmatch(path):
        return True

    generic_paths = {
        "",
        "/",
        "/career",
        "/careers",
        "/careers/jobs",
        "/job",
        "/jobs",
        "/openings",
    }

    if path.casefold().rstrip("/") in generic_paths:
        return False

    path_parts = [part for part in path.split("/") if part]
    if len(path_parts) < 2:
        return False

    return bool(
        re.search(r"[0-9]", path_parts[-1])
        or re.search(r"\b(req|job|jr|id)[-_]?[0-9a-z]+", path_parts[-1], re.I)
    )


def verified_posting_key_from_url(value: str | None) -> str:
    """Create a source-independent key from verified official URL evidence."""
    if is_third_party_url(value):
        return ""
    normalized_url = normalize_official_url(value)
    if not normalized_url:
        return ""

    parsed = urlsplit(normalized_url)
    hostname = (parsed.hostname or "").casefold()
    breezy = breezy_posting_scope(normalized_url)
    if breezy:
        return f"breezy:{breezy[0]}:{breezy[1]}"
    if hostname == 'breezy.hr' or hostname.endswith('.breezy.hr'):
        return ''
    hosted = hosted_tenant_posting_scope(normalized_url)
    if hosted:
        return f"{hosted[0]}:{hosted[1]}:{hosted[2]}"
    if is_hosted_tenant_board_host(hostname):
        return ''
    if is_additive_ats_host(hostname):
        additive = additive_ats_posting_scope(normalized_url)
        return f"{additive[0]}:{additive[1]}:{additive[2]}" if additive else ''
    if is_short_workday_posting(normalized_url):
        scope = workday_posting_scope(normalized_url)
        return (f"workday:{scope[0]}:{scope[1]}:{scope[2]}"
                if is_specific_job_posting_url(normalized_url) else '')
    query = {
        key.casefold(): query_value
        for key, query_value in parse_qsl(parsed.query, keep_blank_values=True)
        if query_value
    }

    if "greenhouse.io" in hostname:
        job_id = query.get("gh_jid") or _path_match(r"/jobs/([0-9]+)", normalized_url)
        if job_id:
            return f"greenhouse:{job_id}"

    if "lever.co" in hostname:
        job_id = _path_match(r"/([^/?#]+)$", normalized_url)
        if job_id and is_specific_job_posting_url(normalized_url):
            return f"lever:{job_id}"

    if hostname == "ashbyhq.com" or hostname.endswith(".ashbyhq.com"):
        job_id = _path_match(r"/(?:job|jobs)/([^/?#]+)$", normalized_url)
        if not job_id:
            match = re.fullmatch(r"/[^/]+/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/?", parsed.path, re.I)
            job_id = match.group(1).lower() if match else ""
        if job_id:
            return f"ashby:{job_id}"

    if "smartrecruiters.com" in hostname:
        job_id = _path_match(r"/(?:[^/?#]+/)?([^/?#]+)$", normalized_url)
        if job_id and is_specific_job_posting_url(normalized_url):
            return f"smartrecruiters:{job_id}"

    if "icims.com" in hostname:
        job_id = _path_match(r"/jobs/([0-9]+)", normalized_url)
        if job_id:
            return f"icims:{job_id}"

    if "workday" in hostname or "myworkdayjobs.com" in hostname:
        for key in JOB_ID_QUERY_PARAMETERS:
            if query.get(key):
                return f"workday:{query[key]}"

        job_id = _path_match(r"/(?:job|jobs)/[^/?#]*/([^/?#]+)", normalized_url)
        if job_id:
            return f"workday:{job_id}"

    for key in JOB_ID_QUERY_PARAMETERS:
        if query.get(key):
            return f"{hostname}:{key}:{query[key]}"

    if not is_specific_job_posting_url(normalized_url):
        return ""

    return f"official-url:{normalized_url}"


def is_known_official_or_ats_url(value: str | None) -> bool:
    """Return true for URLs that can safely produce verified posting keys."""
    if is_third_party_url(value):
        return False
    normalized_url = normalize_official_url(value)
    if not normalized_url:
        return False
    if (is_short_workday_posting(normalized_url) or breezy_posting_scope(normalized_url)
            or hosted_tenant_posting_scope(normalized_url)):
        # These forms require fresh fetched identity, not URL-only admission.
        return False

    hostname = (urlsplit(normalized_url).hostname or "").casefold()
    if is_localized_employer_posting(normalized_url):
        return any(hostname == domain or hostname.endswith("." + domain)
                   for domain in KNOWN_OFFICIAL_HOST_MARKERS)
    return any(marker in hostname for marker in KNOWN_OFFICIAL_HOST_MARKERS)


def description_hash(value: str | None) -> str:
    """Hash normalized description content for safe AI score reuse."""
    normalized = normalize_loose_text(value)

    if not normalized:
        return ""

    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def route_fragment(value: str | None) -> str:
    """Client-side route carried in a URL fragment (``#/jobs/1``, ``#!/job/1``), else ''.

    The server never receives the fragment, so on hash-routed portals it is
    the only part of the URL that names the posting. Plain anchors
    (``#apply``) are not routes.
    """
    try:
        fragment = urlsplit(str(value or '')).fragment
    except ValueError:
        return ''
    return fragment if fragment.startswith(('/', '!/')) else ''


def posting_urls_equivalent(left: str, right: str, requisition: str | None = None) -> bool:
    """Reconcile explicit URL identity/locale aliases without changing old keys.

    An identical title or requisition number on an unrelated host is not proof.
    Workday may omit its location segment, but tenant/site and JR suffix must
    still agree. Different UUIDs on employer pages remain conflicting.
    """
    a, b = urlsplit(normalize_official_url(left)), urlsplit(normalize_official_url(right))
    if not a.hostname or a.hostname != b.hostname:
        return False
    if route_fragment(left) != route_fragment(right):
        # P10: hash-routed portals (JobDiva ``#/jobs/<id>``) identify the
        # posting only in the fragment, which normalization drops.
        return False
    def parts(p):
        values = p.path.strip('/').split('/')
        if values and re.fullmatch(r'[a-z]{2}(?:-[a-z]{2})?', values[0], re.I):
            values = values[1:]
        return values
    ap, bp = parts(a), parts(b)
    if ap == bp and a.query == b.query:
        return True
    host = a.hostname
    if host.endswith(('.myworkdayjobs.com', '.myworkdaysite.com', '.workdayjobs.com')):
        return bool(requisition and len(ap) >= 3 and len(bp) >= 3
                    and ap[:2] == bp[:2] and ap[1] == 'job'
                    and ap[-1] == bp[-1]
                    and re.search(r'_' + re.escape(requisition) + r'(?:-\d+)?$', ap[-1], re.I)
                    and a.query == b.query)
    ka, kb = verified_posting_key_from_url(left), verified_posting_key_from_url(right)
    return bool(ka and ka == kb)


def url_requisition_ids(url: str) -> set[str]:
    """Only explicit requisition/job parameters and JR suffixes, not content IDs."""
    p = urlsplit(url)
    ids = {v.strip().casefold() for k, v in parse_qsl(p.query)
           if k.casefold() in JOB_ID_QUERY_PARAMETERS and v.strip()}
    ids.update(m.casefold() for m in re.findall(r'(?:_|/)(JR[-_]\d+)(?:/|$)', p.path, re.I))
    return ids
