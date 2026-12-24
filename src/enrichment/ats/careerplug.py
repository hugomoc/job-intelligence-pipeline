"""CareerPlug: a company's public job list at https://{company}.careerplug.com/jobs.

The list page carries every posting as JobPosting JSON-LD (title, full description, company,
location and the CareerPlug job ID). A posting's own address, /jobs/{id}, only redirects to
the application form (/jobs/{id}/apps/new), so it is never opened: the posting is read from
the list. Application forms are never opened or submitted.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from src.enrichment.ats.base import (
    OfficialJobCandidate,
    company_slug_candidates,
    filter_and_rank_candidates,
    make_candidate,
    safe_get,
)

SOURCE = "careerplug"
DOMAIN = "careerplug.com"
# Bounded guessing: an unknown employer costs at most this many probes here.
MAX_SLUG_GUESSES = 2
_RESERVED = frozenset({"www", "app", "api", "login", "help", "support", "status", "blog", "go", "info"})
_TENANT_HOST = re.compile(r"([a-z0-9][a-z0-9-]*)\.careerplug\.com")


def tenant_host(url) -> str | None:
    """The company's own CareerPlug host, e.g. softthink-solutions-inc.careerplug.com."""
    host = (urlsplit(str(url or "")).hostname or "").casefold().rstrip(".")
    match = _TENANT_HOST.fullmatch(host)
    return host if match and match.group(1) not in _RESERVED else None


def list_url(host: str) -> str:
    return f"https://{host}/jobs"


def posting_url(host: str, job_id: str) -> str:
    return f"https://{host}/jobs/{job_id}"


def _postings(html: str):
    """Every JobPosting node of the list page's JSON-LD."""
    soup = BeautifulSoup(html or "", "html.parser")
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            payload = json.loads(script.string or script.get_text() or "")
        except (TypeError, ValueError):
            continue
        stack = [payload]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                kinds = node.get("@type")
                if "JobPosting" in (kinds if isinstance(kinds, list) else [kinds]):
                    yield node
                else:
                    stack.extend(value for value in node.values() if isinstance(value, (dict, list)))


def _job_id(node) -> str | None:
    identifier = node.get("identifier")
    value = identifier.get("value") if isinstance(identifier, dict) else identifier
    return str(value) if value and re.fullmatch(r"[0-9]{3,12}", str(value)) else None


def _location(node) -> str | None:
    places = node.get("jobLocation")
    places = places if isinstance(places, list) else [places]
    texts = []
    for place in places:
        address = (place or {}).get("address") if isinstance(place, dict) else None
        if isinstance(address, dict):
            parts = [address.get(key) for key in ("addressLocality", "addressRegion", "addressCountry")]
            text = ", ".join(str(part).strip() for part in parts if part and str(part).strip())
            if text:
                texts.append(text)
    return " / ".join(dict.fromkeys(texts)) or None


def _company(node) -> str | None:
    organization = node.get("hiringOrganization")
    name = organization.get("name") if isinstance(organization, dict) else None
    return str(name).strip() if name else None


def parse_careerplug_jobs(html: str, host: str) -> list[OfficialJobCandidate]:
    candidates = []
    for node in _postings(html):
        job_id = _job_id(node)
        if not job_id:
            continue
        candidate = make_candidate(url=posting_url(host, job_id), title=node.get("title"), company=_company(node),
                                   location=_location(node), source=SOURCE, job_id=job_id)
        if candidate:
            candidates.append(candidate)
    return candidates


def discover_tenant(job: dict, client: httpx.Client, host: str) -> list[OfficialJobCandidate]:
    """The company's job list, ranked for this job (one request, shared by the run)."""
    response = safe_get(client, list_url(host))
    if response is None:
        return []
    return filter_and_rank_candidates(job=job, candidates=parse_careerplug_jobs(response.text, host))


def discover_candidates(job: dict, client: httpx.Client) -> list[OfficialJobCandidate]:
    for slug in company_slug_candidates(str(job.get("company_name") or ""))[:MAX_SLUG_GUESSES]:
        host = tenant_host(f"https://{slug}.{DOMAIN}/")
        if host:
            found = discover_tenant(job, client, host)
            if found:
                return found
    return []


def fetch_posting(url: str, client: httpx.Client):
    """The posting read from its company's job list; None when ``url`` is not a CareerPlug posting.

    The posting's own address is never requested: it redirects to the application form.
    """
    from src.enrichment.job_description import JobDescriptionResult, count_words, html_fragment_to_text
    from src.verified_posting_identity import additive_ats_posting_scope
    scope = additive_ats_posting_scope(url)
    if not scope or scope[0] != SOURCE:
        return None
    _, host, job_id = scope
    source = "jobposting_json_ld"

    def result(status, http_status=None, error=None, **fields):
        return JobDescriptionResult(requested_url=url, final_url=url, status=status, http_status=http_status,
                                    extraction_method=fields.pop("method", None),
                                    description=fields.pop("description", ""), word_count=fields.pop("word_count", 0),
                                    error_message=error, **fields)

    response = safe_get(client, list_url(host))
    if response is None:
        return result("fetch_error", error="The company's CareerPlug job list was not available.")
    node = next((node for node in _postings(response.text) if _job_id(node) == job_id), None)
    if node is None:
        return result("no_description", 200, "The posting is not on the company's CareerPlug job list.")
    text = html_fragment_to_text(str(node.get("description") or ""))
    words = count_words(text)
    company, location = _company(node), _location(node)
    return result(
        "enriched" if words else "no_description", 200, None if words else "The listed posting has no description.",
        method="careerplug_job_list", description=text, word_count=words,
        resolved_title=str(node.get("title") or "").strip() or None, resolved_company=company,
        resolved_location=location, resolved_job_id=job_id, resolved_title_source=source,
        resolved_company_source=source if company else None, resolved_location_source=source if location else None,
        resolved_job_id_source=source)
