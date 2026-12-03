"""Read-time association of independently scoped posting locators."""

from functools import lru_cache
import re
from urllib.parse import parse_qsl, urlsplit

from src.enrichment.ats.greenhouse import greenhouse_posting_scope
from src.enrichment.official_job_resolver import ats_type_for_url
from src.job_domains import is_third_party_url, posting_key_can_be_trusted
from src.verified_posting_identity import (
    JOB_ID_QUERY_PARAMETERS, breezy_posting_scope, hosted_tenant_posting_scope,
    is_shared_recruiting_platform, is_specific_job_posting_url, normalize_official_url,
    verified_key_metadata_is_trusted, verified_posting_key_from_url, workday_posting_scope,
)

_BOARD = r"[a-z0-9][a-z0-9_-]*"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_TOKEN = r"[a-z0-9][a-z0-9_.~-]*"
_WORKDAY_ID = r"((?:JR|REQ|R|J)[-_]?\d+(?:-\d+)?)$"


def _ats_location(provider, host, path, url):
    """Parse specific posting routes exposed by the supported ATS adapters."""
    if provider == "greenhouse":
        scope = greenhouse_posting_scope(url)
        if scope:
            region, board, posting_id = scope
            return f"{region}/{board.casefold()}", posting_id
        return None
    if provider == "workday":
        scope = workday_posting_scope(url)
        if scope:
            tenant, site, slug = scope
            posting_id = re.search(r"(?:^|_)" + _WORKDAY_ID, slug, re.I)
            if re.fullmatch(_BOARD, site, re.I) and posting_id:
                return f"{tenant}/{site}", posting_id[1].casefold()
        return None
    match = None
    if provider == "lever" and host in ("jobs.lever.co", "jobs.eu.lever.co"):
        match = re.fullmatch(rf"/({_BOARD})/({_UUID})", path, re.I)
        if match:
            return f"{host}/{match[1]}", match[2].casefold()
    elif provider == "ashby" and host == "jobs.ashbyhq.com":
        match = re.fullmatch(rf"/({_BOARD})/({_UUID})", path, re.I)
        if match:
            return match[1], match[2].casefold()
    elif provider == "smartrecruiters" and host == "jobs.smartrecruiters.com":
        # Keep the existing specific posting token, including its suffix.
        match = re.fullmatch(rf"/({_BOARD})/((?:\d+|{_UUID})(?:-[a-z0-9_-]+)?)", path, re.I)
        if match:
            return match[1], match[2]
    elif provider == "icims" and host.endswith(".icims.com") and host not in ("www.icims.com", "api.icims.com"):
        match = re.fullmatch(rf"/jobs/(\d+)(?:/{_TOKEN}){{0,3}}", path, re.I)
        if match:
            return host, match[1]
    elif provider == "breezy":
        return breezy_posting_scope(url)
    elif provider in ("pinpoint", "rippling"):
        scope = hosted_tenant_posting_scope(url)
        if scope:
            return scope[1:]
    return None


@lru_cache(maxsize=32768)
def scoped_posting_key(stored_key: str | None, url: str | None) -> str:
    """Derived comparison key. No association is evidence of employer ownership."""
    if not stored_key or not url or not posting_key_can_be_trusted(stored_key):
        return ""
    try:
        raw = urlsplit(url)
        host = (raw.hostname or "").casefold()
        if (raw.scheme != "https" or not host or raw.username is not None
                or raw.password is not None or raw.port not in (None, 443)
                or any(char.isspace() for char in url) or "\\" in url
                or any(part in (".", "..") for part in raw.path.split("/"))
                or re.search(r"%2f|%5c|%2e", raw.path, re.I)
                or "//" in raw.path or is_third_party_url(url)
                or is_shared_recruiting_platform(url)
                or not is_specific_job_posting_url(url)
                or verified_posting_key_from_url(url) != stored_key):
            return ""
        ids = {value.casefold() for name, value in parse_qsl(raw.query, keep_blank_values=True)
               if name.casefold() in JOB_ID_QUERY_PARAMETERS}
        if len(ids) > 1 or "" in ids:
            return ""
        provider = ats_type_for_url(url)
        if not provider:
            # Exact specific non-ATS URLs only. A purported ATS key may never
            # pass through this branch via a substring/lookalike hostname.
            normalized = normalize_official_url(url)
            if stored_key == "official-url:" + normalized or stored_key.startswith(host + ":"):
                return "url:" + normalized
            return ""
        location = _ats_location(provider, host, raw.path.rstrip("/"), url)
        if not location:
            return ""
        tenant, posting_id = location
        # SmartRecruiters uses the concrete posting token, which can include
        # a title suffix. If supplied, the explicit numeric ID must agree.
        accepted_ids = {posting_id.casefold()}
        if provider == "smartrecruiters" and not re.match(_UUID, posting_id, re.I):
            numeric = re.match(r"\d+(?=-|$)", posting_id)
            if numeric:
                accepted_ids.add(numeric[0])
        if provider == "workday":
            accepted_ids.add(re.sub(r"-\d+$", "", posting_id)
                             if re.search(r"\d-\d+$", posting_id) else posting_id)
        if not ids <= accepted_ids:
            return ""
        return f"{provider}:{posting_id}|tenant:{tenant}"
    except (TypeError, ValueError):
        return ""


def posting_association_scope(key, url, source, trust, status):
    if status != "FOUND_VERIFIED" or not verified_key_metadata_is_trusted(source, trust):
        return ""
    return scoped_posting_key(key, url)


def association_scope(job):
    return posting_association_scope(
        job.get("verified_posting_key"), job.get("official_job_url"),
        job.get("verified_posting_key_source"), job.get("verified_posting_key_trust"),
        job.get("official_url_status"),
    )


def historical_verified_scope(key, url):
    """Read a pre-P5 identity format only when recovering its original pointer."""
    if not key:
        return ""
    if key.startswith("workday:"):
        host = (urlsplit(url or "").hostname or "").casefold()
        return key + "|tenant:" + host if host else ""
    return key
