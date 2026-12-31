"""Find verified employer/ATS postings when source URLs are unusable.

The resolver is intentionally bounded and deterministic. It starts with a small
public search for the title/company, prefers known ATS or official company
career URLs, fetches only a handful of candidates, and accepts a URL only after
the existing job-identity validator confirms that it is the same posting.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterable
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse

import httpx

from src.workflow_observability import observe_recording
from bs4 import BeautifulSoup

from src.enrichment.public_search import (
    PublicSearchError, selected_provider, available_providers, serper_search, tavily_search, metric,
    cached_response, reserve_search_request, SearchBudgetExhausted,
)
from src.browser.playwright_client import PlaywrightClient
from src.enrichment.ats import (
    OfficialJobCandidate,
    discover_ats_candidates,
    workday,
)
from src.enrichment.job_description import (
    JobDescriptionResult,
    extract_job_description_from_html,
    fetch_job_description,
    is_valid_http_url,
    policy_skipped_result,
)
from src.enrichment.retrieval_policy import (
    POLICY_SKIPPED, blocked_destination, classify_blocked_destination, protect_http_client, protected_alert_url,
    protected_ziprecruiter_url, redact_protected_url,
    skipped_destination_may_be_posting,
)
from src.verified_posting_identity import REGISTRY_BASIS, same_specific_posting
from src.enrichment.job_identity import (
    AUTHORITATIVE_CITY_MATCH,
    JobIdentityValidation,
    normalize_company_name,
    validate_job_identity,
)
from src.resolvers.job_matching import (
    score_candidate,
)


OFFICIAL_FOUND_VERIFIED = "FOUND_VERIFIED"
OFFICIAL_NOT_FOUND = "OFFICIAL_NOT_FOUND"
OFFICIAL_INSUFFICIENT_IDENTITY = "INSUFFICIENT_IDENTITY"
OFFICIAL_AMBIGUOUS = "AMBIGUOUS"
OFFICIAL_BLOCKED = "BLOCKED"
OFFICIAL_ERROR = "ERROR"
OFFICIAL_SEARCH_DEFERRED = "SEARCH_DEFERRED"
# P1c-1: the posting is the same job (identity, exact ATS-reported company,
# location, requisition, canonical URL and description quality all passed), but
# the employer's ownership of the ATS tenant is not independently attested.
OFFICIAL_MATCHED_UNVERIFIED = "MATCHED_UNVERIFIED"


class SearchDeferredError(RuntimeError):
    pass


# P16: the paid-search budget ran out before this job's search ran. This is an
# incomplete workflow, not a retrieval outcome: no cooldown, no failed attempt.
# The existing persisted reason text is the marker; stage notes may follow it.
PAID_SEARCH_BUDGET_DEFERRAL = "public search deferred: request budget exhausted"


def paid_search_budget_deferral(status, reason) -> bool:
    return (str(status or "").strip() == OFFICIAL_SEARCH_DEFERRED
            and str(reason or "").startswith(PAID_SEARCH_BUDGET_DEFERRAL))


# A guessed job board was rate-limited, so the job went on without it (host_pauses). The
# lookup is finished except for that board: stored as this reason, with the time of the
# finished search, and never as "not found". The board is checked in a later run, and the
# search is not paid for again before its ordinary retry.
GUESSED_BOARD_OWED = "guessed job board not checked, rate-limited"


def guessed_board_owed(job) -> bool:
    return (str(job.get("official_url_validation_reason") or "").startswith(GUESSED_BOARD_OWED)
            and str(job.get("official_url_status") or "").strip() not in {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED})


def with_guessed_board_owed(resolution, hosts):
    """This finished, unsuccessful lookup, with the guessed boards that could not be asked."""
    from dataclasses import replace
    reason = GUESSED_BOARD_OWED + ": " + ", ".join(hosts)
    if resolution.status == OFFICIAL_NOT_FOUND:
        return replace(resolution, status=OFFICIAL_SEARCH_DEFERRED, official_url_validation_reason=reason)
    return replace(resolution, official_url_validation_reason=f"{reason}; {resolution.official_url_validation_reason}")


def _utc(value):
    from datetime import datetime, timezone
    if value is None:
        return None
    if not isinstance(value, datetime):
        try:
            value = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def paid_search_pending(job) -> bool:
    """Paid search is OWED to this record because the budget ran out (P16).

    Outstanding work only, not whether it may run now (``paid_search_due``).
    The ``pending_paid_search`` row (loaded as ``pending_paid_search_*``) owns
    the state and is cleared only by completion; the official columns are
    never written by a deferral. Rows written before this table existed carry
    the legacy official marker instead; a genuine resolution replaces it.
    """
    if job.get("pending_paid_search_since") is not None:
        return True
    return paid_search_budget_deferral(job.get("official_url_status"), job.get("official_url_validation_reason"))


def paid_search_due(job, now=None, cooldown_days=7) -> bool:
    """Owed paid search that may run now.

    A non-completing official outcome recorded AFTER the last deferral (a
    circuit-open or deadline deferral, an ambiguous employer result, ...)
    keeps its existing cooldown, so a pending row never bypasses it or loops.
    Once that cooldown has expired the owed search resumes on its own, without
    the ordinary retry toggle. ``cooldown_days`` is the caller's existing
    official retry cooldown.
    """
    if not paid_search_pending(job):
        return False
    if job.get("pending_paid_search_since") is None:
        return True   # legacy marker: the marker itself is the latest official outcome
    resolved = _utc(job.get("official_url_resolved_at"))
    deferred = _utc(job.get("pending_paid_search_last_deferred_at") or job.get("pending_paid_search_since"))
    if resolved is None or deferred is None or resolved <= deferred:
        return True
    from datetime import datetime, timedelta, timezone
    reference = _utc(now) or datetime.now(timezone.utc)
    return resolved <= reference - timedelta(days=cooldown_days)


class PublicSearchCircuit:
    """Try Tavily, then Serper; independently disable unhealthy providers."""
    def __init__(self, threshold: int = 5):
        self.threshold = threshold
        self.states = {}
        self.calls = 0
        self.errors = 0
        self.deferred = 0
        self.budget_deferred = 0

    def state(self, provider=None):
        return self.states.setdefault(provider or selected_provider(),
                                     {"open": False, "consecutive_errors": 0, "calls": 0, "errors": 0})

    @property
    def open(self):
        configured = available_providers()
        return not configured or all(self.state(provider)["open"] for provider in configured)

    @open.setter
    def open(self, value):
        self.state()["open"] = value

    def search(self, job, client):
        attempted = False
        last_error = None
        for provider in available_providers():
            state = self.state(provider)
            if state["open"]:
                continue
            attempted = True
            self.calls += 1
            state["calls"] += 1
            try:
                candidates = search_candidates(job, client, provider=provider)
            except SearchBudgetExhausted:
                self.deferred += 1
                self.budget_deferred += 1
                raise SearchDeferredError(PAID_SEARCH_BUDGET_DEFERRAL) from None
            except Exception as error:
                self.errors += 1
                state["errors"] += 1
                state["consecutive_errors"] += 1
                state["open"] = (getattr(error, "stop_provider", False)
                                 or state["consecutive_errors"] >= self.threshold)
                if not isinstance(error, PublicSearchError):
                    raise
                last_error = error
                continue
            state["consecutive_errors"] = 0
            return candidates
        if not attempted:
            self.deferred += 1
            raise SearchDeferredError("public search deferred: no available configured providers")
        # No provider succeeded. Avoid masking an actual provider error.
        if last_error is not None:
            raise last_error
        self.deferred += 1
        raise SearchDeferredError("public search deferred: all providers unavailable")

    def summary(self):
        return {"opened": self.open, "calls_attempted": self.calls,
                "errors": self.errors, "jobs_deferred": self.deferred}


from src.job_domains import THIRD_PARTY_DOMAINS

AGGREGATOR_SOURCES = {
    "builtin",
    "bebee",
    "glassdoor",
    "jobleads",
    "joblookup",
    "jobright",
    "lensa",
}

AGGREGATOR_DOMAINS = THIRD_PARTY_DOMAINS

# Domains controlled by each ATS. Matches require a hostname label boundary.
KNOWN_ATS_DOMAINS = {
    "breezy.hr": "breezy",
    "pinpointhq.com": "pinpoint",
    # Only Rippling's hosted job-board host, not its corporate rippling.com site.
    "ats.rippling.com": "rippling",
    "ashbyhq.com": "ashby",
    "greenhouse.io": "greenhouse",
    "icims.com": "icims",
    "lever.co": "lever",
    "smartrecruiters.com": "smartrecruiters",
    "myworkdayjobs.com": "workday",
    "myworkdaysite.com": "workday",
    "workdayjobs.com": "workday",
    # Tenant-scoped (verified_posting_identity.additive_ats_posting_scope).
    "apply.workable.com": "workable",
    "applytojob.com": "jazzhr",
    "avature.net": "avature",
    "careerplug.com": "careerplug",
    "careers-page.com": "manatal",
    # Read with the job board search's readers (src/ats_search/boards.py; J-08, December 29, 2026).
    # Postings only (src/enrichment/ats/board_postings.py); a job list or careers home never counts.
    "oraclecloud.com": "oracle",
    "recruiting.paylocity.com": "paylocity",
    "jobs.dayforcehcm.com": "dayforce",
    "bamboohr.com": "bamboohr",
    "jobs.jobvite.com": "jobvite",
    "eightfold.ai": "eightfold",
    "teamtailor.com": "teamtailor",
    "jobs.gem.com": "gem",
}
# The sites above that boards.py reads. Job grouping keeps their exact-link identity, as before.
BOARD_READER_SITES = frozenset({"oracle", "paylocity", "dayforce", "bamboohr", "jobvite", "eightfold", "teamtailor", "gem"})

CAREER_PATH_WORDS = {
    "career",
    "careers",
    "job",
    "jobs",
    "openings",
    "opportunities",
    "positions",
    "recruiting",
    "workday",
}

MAX_SEARCH_RESULTS = 12
MAX_CANDIDATE_FETCHES = 5
OFFICIAL_RESOLUTION_BUDGET_SECONDS = 60.0
CANDIDATE_HTTP_TIMEOUT_SECONDS = 8.0
AMBIGUOUS_CONFIDENCE_MARGIN = 0.05
DYNAMIC_RENDER_WAIT_MS = 1_500


@dataclass(frozen=True)
class VerifiedOfficialJob:
    candidate: OfficialJobCandidate
    result: JobDescriptionResult
    validation: JobIdentityValidation
    # True when the posting may become an official verification: the employer's
    # ownership of its ATS tenant is attested, or it is not ATS-hosted (existing
    # R2 employer-host rules then apply unchanged). Otherwise it is only matched.
    official_eligible: bool = True
    # The candidate's chain is bound to this employer and this exact posting.
    ownership_attested: bool = False
    exact_original_posting: bool = False


@dataclass(frozen=True)
class OfficialJobResolutionResult:
    status: str
    official_job_url: str | None
    official_url_source: str | None
    official_url_resolved_at: datetime
    official_url_confidence: float | None
    official_url_validation_reason: str | None
    resolved_title: str | None
    resolved_company: str | None
    resolved_location: str | None
    description_result: JobDescriptionResult | None = None
    identity_validation: JobIdentityValidation | None = None
    error_message: str | None = None
    posting_identity_evidence: dict | None = None
    employer_provenance: dict | None = None
    # P1c-1: 'chain' when the employer's ownership of this ATS destination was
    # attested in this process; 'persisted_record' only for reuse of a stored
    # ownership-grade verification. None means no ownership claim. Either value
    # is only a claim: the save boundary re-checks the chain or the persisted
    # record (ownership_record_key) before any ownership label is written.
    ownership_attestation: str | None = None
    ownership_record_key: str | None = None
    # R-01: the ATS tier's own outcome, when it continued only for the description
    # because the careers posting above it had none that is complete. It never
    # replaces this resolution's link, identity or ownership evidence.
    ats_continuation: OfficialJobResolutionResult | None = None
    stated_location: str | None = None      # as in JobDescriptionResult: saved instead of resolved_location
    # J-22: the posting is on the company website that JobRight's page names. At most matched; the
    # save guard checks the fetched page against this website again.
    named_website: str | None = None
    # J-29: the job board of the posting, linked from that website (short_company_names.LinkedBoard).
    # The save guard needs it to accept a shorter company name, and checks it against the fetched page.
    linked_board: object | None = None


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def normalized_source(value: object) -> str:
    return str(value or "").strip().casefold()


def hostname(value: str | None) -> str:
    if not value:
        return ""

    try:
        return (urlparse(value).hostname or "").casefold().removeprefix("www.").rstrip(".")
    except ValueError:
        return ""


def is_aggregator_domain(url: str | None) -> bool:
    host = hostname(url)

    return any(
        host == domain or host.endswith(f".{domain}")
        for domain in AGGREGATOR_DOMAINS
    )


def is_aggregator_job(job: dict) -> bool:
    source = normalized_source(job.get("source"))

    return source in AGGREGATOR_SOURCES or is_aggregator_domain(
        str(job.get("apply_url") or "")
    )


def should_attempt_official_resolution(
    job: dict,
    enrichment_result: JobDescriptionResult,
    identity_validation: JobIdentityValidation | None,
) -> bool:
    """Decide whether a job needs official-site discovery.

    Source type is a strategy signal, not an eligibility gate: any source with
    a missing, blocked, rejected, or incomplete description can fall back to an
    official employer/ATS search. Aggregator sources still keep their stricter
    preference for verified official URLs.
    """
    official_status = str(
        job.get("official_url_status") or ""
    ).strip()

    # Explicit daily selection separates missing identity from JD completeness.
    # False also prevents a fresh source fetch from bypassing an official cooldown.
    if job.get("needs_official_resolution") is False:
        return False
    if job.get("needs_official_resolution") and job.get("requires_trusted_posting_key"):
        return True

    if official_status == OFFICIAL_FOUND_VERIFIED:
        return False

    if (
        enrichment_result.status == "enriched"
        and identity_validation is not None
        and identity_validation.accepted
    ):
        return (
            is_aggregator_job(job)
            or is_aggregator_domain(enrichment_result.final_url)
            or not (
                enrichment_result.resolved_title
                and enrichment_result.resolved_company
            )
        )

    if identity_validation is not None and not identity_validation.accepted:
        return True

    if is_aggregator_job(job):
        return True

    if enrichment_result.status != "enriched":
        return True

    if is_aggregator_domain(enrichment_result.final_url):
        return True

    return not (
        enrichment_result.resolved_title
        and enrichment_result.resolved_company
    )


def ats_type_for_url(url: str) -> str | None:
    host = hostname(url)

    host = host.rstrip(".")
    for domain, ats_type in KNOWN_ATS_DOMAINS.items():
        if host == domain or host.endswith("." + domain):
            return ats_type

    return None


def discovery_company_name(job: dict) -> str:
    """The normalized search name for guesses and queries; the stored name is unchanged."""
    from src.enrichment.company_search_name import search_company_name
    stored = str(job.get("company_name") or "").strip()
    return search_company_name(stored) or stored


def company_domain_tokens(company_name: str | None) -> set[str]:
    normalized = normalize_company_name(company_name)

    return {
        token
        for token in normalized.split()
        if len(token) >= 3
    }


def company_initials(company_name: str | None) -> set[str]:
    """The company's initials: "gm" for General Motors, also when the name repeats them ("General Motors GM")."""
    tokens = normalize_company_name(company_name).split()
    variants = [tokens, [token for token in tokens if token not in {"and", "of", "the", "for", "at", "in"}]]
    found = {"".join(token[0] for token in words) for words in variants if len(words) > 1}
    for words in variants:
        for index, token in enumerate(words):
            others = words[:index] + words[index + 1:]
            if len(others) > 1 and token == "".join(other[0] for other in others):
                found.add(token)
    return {initials for initials in found if len(initials) >= 2}


def host_uses_company_initials(host: str, company_name: str | None) -> bool:
    """search-careers.gm.com for General Motors: the site's whole own name, never a part of it.

    Discovery only, like the name's words above: ownership and identity are proven later.
    """
    labels = host.split(".")
    return len(labels) >= 2 and labels[-2] in company_initials(company_name)


_LOCALE_SEGMENT = re.compile(r"[a-z]{2}(?:[-_][a-z]{2})?")


def _is_locale_career_job_detail(segments: list[str]) -> bool:
    """/<locale>/careers/JobDetail/[<slug>/]<numeric id>, e.g. en_US or en-US.

    Narrow: the locale, careers root, JobDetail marker and numeric requisition
    ID are all required, so locale-prefixed home/search pages stay rejected.
    """
    return (len(segments) in {4, 5}
            and _LOCALE_SEGMENT.fullmatch(segments[0]) is not None
            and segments[1] in {"career", "careers"}
            and segments[2] == "jobdetail"
            and re.fullmatch(r"[0-9]+", segments[-1]) is not None)


def looks_like_individual_posting_url(url: str) -> bool:
    """Require an individual job URL, not an ATS root or generic career page.

    This is discovery filtering only, not independent identity evidence.
    """
    parsed = urlparse(url)
    segments = [part.casefold() for part in parsed.path.strip("/").split("/") if part]
    if not segments:
        return False
    path = parsed.path.casefold()
    # Corporate careers navigation is not an individual requisition, even
    # when its final slug contains words such as "join our team".
    if any(part in {"join-our-team", "join-us", "work-with-us",
                    "our-team", "life-at", "career-opportunities"}
           for part in segments):
        return False
    if (
        re.search(r"/jobs?/(?:q[-_/]|search|category|categories|browse|filter)", path)
        or any(part in {"job-search", "search-jobs", "jobsearch", "job-listings",
                        "all-jobs", "search-results"} for part in segments)
    ):
        return False

    ats = ats_type_for_url(url)
    if ats == 'breezy':
        from src.verified_posting_identity import breezy_posting_scope
        return breezy_posting_scope(url) is not None
    if ats in {'pinpoint', 'rippling'}:
        from src.verified_posting_identity import hosted_tenant_posting_scope
        return hosted_tenant_posting_scope(url) is not None
    if ats in BOARD_READER_SITES:
        from src.enrichment.ats.board_postings import posting_scope
        return posting_scope(url) is not None
    if ats in {'workable', 'jazzhr', 'avature', 'careerplug', 'manatal'}:
        from src.verified_posting_identity import additive_ats_posting_scope
        return additive_ats_posting_scope(url) is not None
    if ats in {"workday", "greenhouse", "icims"}:
        return any(part in {"job", "jobs", "job-detail", "details"}
                   and i + 1 < len(segments) for i, part in enumerate(segments))
    if ats in {"lever", "ashby", "smartrecruiters"}:
        return len(segments) >= 2 and segments[-1] not in {
            "jobs", "job", "careers", "openings", "search"
        }

    if re.search(r"/(?:job|jobs|job-detail|requisition|posting|positions?)/[^/]+", path):
        return True
    if _is_locale_career_job_detail(segments):
        return True
    # /search/jobdetails/<title>/<id> (MD Anderson): the page of one job when an ID follows.
    if "jobdetails" in segments[:-1] and re.search(r"[0-9]", segments[-1]):
        return True
    # Support employer /careers/specific-opening paths, not /about/careers.
    return (len(segments) >= 2 and segments[0] in {"career", "careers"}
            and segments[-1] not in {
                "jobs", "openings", "teams", "digital", "engineering", "all"
            })


def discovery_url_decision(url: str, company_name: str | None) -> tuple[bool, str]:
    """Explain the existing discovery gate; acceptance/verification is unchanged."""
    if not is_valid_http_url(url):
        return False, "invalid_http_url"
    if protected_ziprecruiter_url(url):
        return False, "policy_skipped"
    if is_aggregator_domain(url):
        return False, "third_party_domain"
    host = hostname(url)
    if host == "dice.com" or host.endswith(".dice.com"):
        return False, "third_party_domain"
    if not looks_like_individual_posting_url(url):
        return False, "unsupported_posting_path"
    if ats_type_for_url(url):
        return True, "known_ats_discovery_only"
    if (any(token in host for token in company_domain_tokens(company_name))
            or host_uses_company_initials(host, company_name)):
        return True, "employer_hostname_token_discovery_only"
    return False, "unrecognized_ats_or_employer_domain"


def looks_like_official_or_ats_url(url: str, company_name: str | None) -> bool:
    return discovery_url_decision(url, company_name)[0]


def record_search_diagnostic(job, *, provider, query, urls=(), selected_urls=(),
                             result_count=0, cache_hit=False, error_category=None):
    """Safe structured discovery trace, never identity evidence or DB content.

    Batch processing copies these events into its existing operational log;
    direct callers can also capture the logger. No headers or response bodies.
    """
    from src.enrich_jobs import safe_enrichment_log_message, safe_posting_url_diagnostic
    selected = set(selected_urls)
    seen = set()
    decisions = []
    for url in urls:
        accepted, reason = discovery_url_decision(url, discovery_company_name(job))
        if url in seen:
            reason = 'duplicate_result'
        elif accepted and url not in selected:
            reason = 'candidate_limit'
        elif (not accepted and ats_type_for_url(url) == 'workday'
              and not looks_like_individual_posting_url(url)):
            reason = 'workday_listing_lead_not_individual_posting'
        # Decode reflected credentials before the existing URL/log redactors.
        decoded = str(url or '')
        for _ in range(3):
            decoded = unquote(decoded)
        decisions.append(dict(url=safe_posting_url_diagnostic(decoded),
                              reason=reason, selected_for_verification=url in selected))
        seen.add(url)
    event = dict(provider=provider, query=safe_enrichment_log_message(query),
                 search_results=result_count, cache_hit=cache_hit,
                 error_category=error_category, returned_urls=decisions)
    job.setdefault('public_search_diagnostics', []).append(event)
    logging.getLogger(__name__).info('Employer search diagnostic: %s', json.dumps(event))
    # CLI/server logs retain diagnostics even when a caller discards the job
    # object or has not enabled INFO logging. No raw URL/header/body is printed.
    print('Employer search diagnostic: ' + json.dumps({k: v for k, v in event.items() if k != 'returned_urls'}))
    for decision in decisions:
        print('Employer search URL decision: ' + json.dumps(decision))
    return event


def unwrap_search_url(url: str) -> str:
    parsed = urlparse(url)
    parameters = parse_qs(parsed.query)

    for key in ("uddg", "url", "u", "q"):
        values = parameters.get(key)

        if not values:
            continue

        candidate = unquote(values[0])

        if is_valid_http_url(candidate):
            return candidate

    return url


def extract_search_result_candidates(
    html: str,
    company_name: str | None,
) -> list[OfficialJobCandidate]:
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[OfficialJobCandidate] = []
    seen_urls: set[str] = set()

    for anchor in soup.find_all("a", href=True):
        url = unwrap_search_url(urljoin("https://duckduckgo.com", anchor["href"]))

        if not looks_like_official_or_ats_url(url, company_name):
            continue

        if url in seen_urls:
            continue

        seen_urls.add(url)
        label = anchor.get_text(" ", strip=True)
        candidates.append(
            OfficialJobCandidate(
                url=url,
                label=label,
                source=ats_type_for_url(url) or "search",
                title=label,
                company=company_name,
            )
        )

        if len(candidates) >= MAX_SEARCH_RESULTS:
            break

    return candidates


def duckduckgo_candidates(
    job: dict,
    client: httpx.Client,
) -> list[OfficialJobCandidate]:
    title = str(job.get("title") or "").strip()
    company = discovery_company_name(job)

    if not title or not company:
        return []

    query = quote_plus(f'"{title}" "{company}" careers jobs')
    search_url = f"https://duckduckgo.com/html/?q={query}"

    reserve_search_request(client, "duckduckgo")
    metric(client, "duckduckgo", "search_requests")
    response = client.get(search_url, follow_redirects=False)

    if response.status_code in {401, 403, 429}:
        raise PermissionError(f"search blocked with HTTP {response.status_code}")

    if response.status_code >= 300:
        raise RuntimeError(f"search failed with HTTP {response.status_code}")

    if any(marker in response.text.lower() for marker in (
        'id="challenge-form"', 'class="anomaly-modal', 'bots use duckduckgo too'
    )):
        raise PermissionError("public search returned a bot challenge")

    metric(client, "duckduckgo", "successful_responses")
    if "no-results" in response.text:
        metric(client, "duckduckgo", "no_result_searches")
    job["public_search_trace"] = {"provider": "duckduckgo", "healthy": bool(
        BeautifulSoup(response.text, "html.parser").select(".result__a, .no-results, .no-results__message"))}
    candidates = extract_search_result_candidates(response.text, company_name=company)
    soup = BeautifulSoup(response.text, "html.parser")
    anchors = soup.select(".result__a") or soup.find_all("a", href=True)
    returned_urls = [unwrap_search_url(urljoin("https://duckduckgo.com", a.get("href", ""))) for a in anchors]
    record_search_diagnostic(job, provider="duckduckgo",
        query=f'"{title}" "{company}" careers jobs', urls=returned_urls,
        selected_urls=[c.url for c in candidates], result_count=len(returned_urls))
    return candidates


def search_candidates(
    job: dict, client: httpx.Client, provider: str | None = None
) -> list[OfficialJobCandidate]:
    """Only official/ATS URLs become untrusted candidates, never inferred identity.

    Direct callers use Serper then Tavily. A shared circuit supplies one provider
    at a time and prevents repeated attempts against unavailable providers.
    """
    if provider is None:
        previous_error = None
        for name in available_providers():
            try:
                return search_candidates(job, client, provider=name)
            except SearchBudgetExhausted:
                raise
            except PublicSearchError as error:
                previous_error = error
        if previous_error:
            raise previous_error
        raise SearchDeferredError("public search unavailable: configure TAVILY_API_KEY or SERPER_API_KEY")

    trace = job.get("public_search_trace") or {}
    attempted = [*trace.get("attempted_providers", []), provider]
    job["public_search_trace"] = {
        "provider": provider, "attempted_providers": attempted,
        "healthy": False, "candidates": 0,
    }
    title = str(job.get("title") or "").strip()
    # Discovery only: queries and result filtering use the normalized search name.
    company = discovery_company_name(job)
    if not title or not company:
        return []
    if provider == "duckduckgo":
        candidates = duckduckgo_candidates(job, client)
    elif provider in {"serper", "tavily"}:
        # Strip alert-card separators only; never rewrite stored identity.
        query_title = re.sub(r"\s*\|\s*$", "", title).strip() or title
        query = f'{company} {query_title} jobs'
        job["public_search_trace"]["query"] = query
        job["public_search_trace"]["cache_hit"] = cached_response(
            client, provider, query
        ) is not None
        search_started = time.monotonic()
        try:
            response = (
                tavily_search(query, client) if provider == "tavily"
                else serper_search(query, client)
            )
        except PublicSearchError as error:
            job["public_search_trace"]["error_category"] = error.category
            record_search_diagnostic(job, provider=provider, query=query,
                                     error_category=error.category)
            raise
        finally:
            timing = job.setdefault("enrichment_timing", {})
            timing["public_search_ms"] = round(
                timing.get("public_search_ms", 0)
                + 1000 * (time.monotonic() - search_started), 1
            )
        # Search titles are untrusted ranking hints only; fetched posting
        # metadata is still required by validate_candidate_result().
        hints = {hit["url"]: str(hit.get("title") or "") for hit in response.untrusted_results}
        candidates = [
            OfficialJobCandidate(
                url=url, label=hints.get(url, ""),
                source=ats_type_for_url(url) or "search"
            )
            for url in response.urls if looks_like_official_or_ats_url(url, company)
        ][:MAX_SEARCH_RESULTS]
        audit = []
        for hit in response.untrusted_results:
            url = hit["url"]
            eligible = looks_like_official_or_ats_url(url, company)
            protected = protected_alert_url(url)
            audit.append({"title": "" if protected else hit["title"],
                          "domain": hostname(url), "url": protected or url,
                          "candidate": eligible,
                          "discovery_reason": "candidate-only; requires fetched posting identity" if eligible
                          else "non-official/non-ATS domain or no employer careers/job path"})
        job["public_search_trace"].update(
            healthy=True, search_results=response.result_count,
            organic_results=audit,
        )
        # Diagnostics list every result, including sanitized protected destinations.
        returned = tuple(dict.fromkeys(hit["url"] for hit in response.untrusted_results
                                       if isinstance(hit["url"], str) and hit["url"]))
        record_search_diagnostic(job, provider=provider, query=query, urls=returned,
            selected_urls=[c.url for c in candidates], result_count=response.result_count,
            cache_hit=job['public_search_trace']['cache_hit'])
    else:
        raise ValueError("Unknown configured search provider")
    job["public_search_trace"]["candidates"] = len(candidates)
    return candidates


async def fetch_dynamic_job_description_async(
    url: str,
) -> JobDescriptionResult:
    if blocked := classify_blocked_destination(url):
        return policy_skipped_result(url, *blocked)
    async with PlaywrightClient(timeout_ms=20_000) as browser:
        page = await browser.new_page()
        try:
            response = await page.goto(
                url,
                wait_until="domcontentloaded",
                timeout=30_000,
            )
        except Exception:
            if browser.blocked_document_url:
                return policy_skipped_result(url, browser.blocked_document_url,
                                             getattr(browser, "blocked_document_kind", None))
            raise

        try:
            await page.wait_for_load_state(
                "networkidle",
                timeout=8_000,
            )
        except Exception:
            pass

        await page.wait_for_timeout(
            DYNAMIC_RENDER_WAIT_MS
        )

        html = await page.content()
        http_status = response.status if response else None

        return extract_job_description_from_html(
            requested_url=url,
            final_url=page.url,
            http_status=http_status,
            html_text=html,
            extraction_method_prefix="playwright",
        )


def fetch_dynamic_job_description(
    url: str,
) -> JobDescriptionResult | None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass
    else:
        return None

    try:
        return asyncio.run(
            fetch_dynamic_job_description_async(url)
        )
    except Exception:
        return None


def incomplete_description(result: JobDescriptionResult) -> bool:
    from src.repositories.recommendation_repository import (
        MINIMUM_FULL_DESCRIPTION_WORDS, description_has_quality_signals,
    )
    return (result.word_count < MINIMUM_FULL_DESCRIPTION_WORDS
            or not description_has_quality_signals(result.description))


def _icims_iframe_url(url: str) -> str:
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "in_iframe"] + [("in_iframe", "1")]
    return urlunsplit(parts._replace(query=urlencode(query)))


def _ats_posting_detail_fallback(candidate, client, result, incomplete):
    """One bounded request to the SAME posting's public ATS representation.

    - Greenhouse: Job Board API detail when the posting page has no usable
      Greenhouse-hosted description (e.g. redirected to an employer mirror).
    - iCIMS: the posting's ``in_iframe=1`` view when the page has no description.
    Never after an explicit refusal (401/403/429, bot check) or an HTTP error,
    and never for a different posting: the posting key must stay identical.
    Identity, requisition and JD-quality checks still run on the result.
    """
    from dataclasses import replace as _with
    if result.status in {"blocked", "invalid_url", POLICY_SKIPPED} or (result.status == "fetch_error" and result.http_status):
        return result
    from src.enrichment.ats.greenhouse import fetch_job_board_api_posting, greenhouse_posting_scope
    from src.verified_posting_identity import verified_posting_key_from_url
    if greenhouse_posting_scope(candidate.url) and (
            result.status == "no_description" or incomplete
            or (result.status == "enriched" and greenhouse_posting_scope(result.final_url or "") is None)):
        api = fetch_job_board_api_posting(candidate.url, client,
                                          timeout_seconds=CANDIDATE_HTTP_TIMEOUT_SECONDS)
        note = f"greenhouse job board API {api.status}" + (f" (HTTP {api.http_status})" if api.http_status else "")
        if api.status == "enriched":
            # Prefer the API's company, subject to the conflict rule: a company
            # the page already reported for this posting must agree with it.
            from src.enrichment.job_identity import normalize_company_name
            from src.verified_posting_identity import ATS_COMPANY_EVIDENCE_SOURCES
            page_company = (normalize_company_name(result.resolved_company or "")
                            if result.resolved_company_source in ATS_COMPANY_EVIDENCE_SOURCES else "")
            conflict = bool(api.company_evidence_conflict or result.company_evidence_conflict or (
                page_company and api.resolved_company
                and normalize_company_name(api.resolved_company) != page_company))
            return _with(api, posting_detail="used: " + note, company_evidence_conflict=conflict)
        return _with(result, posting_detail="attempted: " + note)
    if ats_type_for_url(candidate.url) == "icims" and (result.status == "no_description" or incomplete):
        framed = fetch_job_description(_icims_iframe_url(candidate.url), client,
                                       timeout_seconds=CANDIDATE_HTTP_TIMEOUT_SECONDS)
        from src.verified_posting_identity import same_specific_posting
        expected = verified_posting_key_from_url(candidate.url)
        # Same key AND same iCIMS host (tenant): icims:<id> carries no tenant.
        same = bool(expected) and same_specific_posting(framed.final_url or "", candidate.url)
        note = f"icims in_iframe view {framed.status}" + (f" (HTTP {framed.http_status})" if framed.http_status else "")
        if framed.status == "enriched" and same:
            return _with(framed, posting_detail="used: " + note)
        return _with(result, posting_detail="attempted: " + note + ("" if same else "; different posting, ignored"))
    return result


def fetch_candidate_description(
    candidate: OfficialJobCandidate,
    client: httpx.Client,
    *,
    require_full_jd: bool = False,
) -> JobDescriptionResult:
    from dataclasses import replace as _with
    # A CareerPlug posting is read from its company's job list: its own address only
    # redirects to the application form, which is never opened.
    from src.enrichment.ats.careerplug import fetch_posting as careerplug_posting
    listed = careerplug_posting(candidate.url, client)
    if listed is not None:
        return _with(listed, browser_fallback="not needed (posting read from the company's job list)")
    # Oracle, BambooHR, Teamtailor and Gem postings are read by the job site's own reader (J-08).
    from src.enrichment.ats.board_postings import fetch_posting as job_site_posting
    listed = job_site_posting(candidate.url, client)
    if listed is not None:
        return _with(listed, browser_fallback="not needed (posting read from the job site's data)")
    result = fetch_job_description(
        candidate.url, client, timeout_seconds=CANDIDATE_HTTP_TIMEOUT_SECONDS
    )

    incomplete = False
    if require_full_jd and result.status == "enriched":
        from src.repositories.recommendation_repository import (
            MINIMUM_FULL_DESCRIPTION_WORDS, description_has_quality_signals,
        )
        incomplete = (result.word_count < MINIMUM_FULL_DESCRIPTION_WORDS
                      or not description_has_quality_signals(result.description))
    from src.enrichment.job_description import keep_page_state
    result = keep_page_state(_ats_posting_detail_fallback(candidate, client, result, incomplete), result)
    if result.status == "enriched" and require_full_jd:
        incomplete = incomplete_description(result)
    elif result.status == "enriched":
        incomplete = False
    if result.status != "no_description" and not incomplete:
        # Diagnostics only; the existing decision is unchanged.
        reason = {"enriched": "not needed (description extracted)",
                  "blocked": "skipped: access refused or bot check; browser is not used to bypass it",
                  }.get(result.status, f"skipped: fetch status {result.status}")
        return _with(result, browser_fallback=reason)

    if result.page_state == "CLOSED":
        # The page already said that this job is closed: nothing is left to render.
        return _with(result, browser_fallback="skipped: the page says the job is closed")

    from src.enrichment.host_pauses import guard_of, host_of
    if (guard := guard_of(client)) is not None:
        guard.space(host_of(candidate.url))     # the browser asks the site that just answered
    dynamic_result = keep_page_state(fetch_dynamic_job_description(
        candidate.url
    ), result)

    if dynamic_result is None:
        return _with(result, browser_fallback="attempted: browser unavailable or failed")

    if dynamic_result.status == POLICY_SKIPPED:
        return _with(dynamic_result, browser_fallback="stopped: destination skipped by policy")

    if dynamic_result.status == "enriched":
        return _with(dynamic_result, browser_fallback="attempted: rendered description used")

    if dynamic_result.word_count > result.word_count:
        return _with(dynamic_result, browser_fallback="attempted: rendered page used (no full description)")

    return _with(keep_page_state(result, dynamic_result),
                 browser_fallback=f"attempted: rendered result not better ({dynamic_result.status})")


def candidate_order_key(
    job: dict,
    candidate: OfficialJobCandidate,
) -> tuple[int, int]:
    expected_title = str(job.get("title") or "")
    expected_company = str(job.get("company_name") or "")
    match = score_candidate(
        expected_title=expected_title,
        expected_company=expected_company,
        candidate_title=candidate.title or candidate.label or candidate.url,
        candidate_company=candidate.company or expected_company,
    )

    ats_bonus = 10 if ats_type_for_url(candidate.url) else 0
    metadata_bonus = sum(
        1
        for value in (
            candidate.title,
            candidate.company,
            candidate.location,
            candidate.job_id,
        )
        if value
    )

    return (
        match.title_score + ats_bonus,
        metadata_bonus,
    )


def ranked_candidates(
    job: dict,
    candidates: Iterable[OfficialJobCandidate],
) -> list[OfficialJobCandidate]:
    origin = _trusted_origin_url(job)
    return sorted(
        candidates,
        key=lambda candidate: (
            bool(origin and same_specific_posting(origin, candidate.url)),
            *candidate_order_key(job, candidate),
        ),
        reverse=True,
    )


def _trusted_origin_url(job):
    from src.enrich_jobs import authoritative_key_url, trusted_original_identity_key
    return authoritative_key_url(job, trusted_original_identity_key(job))



def candidate_specific_posting_key(
    job: dict, candidate: OfficialJobCandidate, result: JobDescriptionResult,
) -> str:
    """Use the persistence URL policy before claiming verified resolution.

    Discovery source labels and matching fetched metadata cannot establish a
    posting-specific URL or upgrade search provenance to employer provenance.
    Check the final URL, so redirects cannot borrow the candidate URL's ID.
    """
    from src.enrichment.verified_identity_recovery import supported_specific_posting_key
    from src.verified_posting_identity import fetched_posting_scope_valid
    if not fetched_posting_scope_valid(result.final_url or candidate.url, result, candidate.employer_provenance):
        return ''
    from src.enrich_jobs import official_status_value, stored_verified_key_is_trusted
    from src.verified_posting_identity import verified_posting_key_from_url
    # A stored verification may only re-confirm its OWN posting; it never
    # licenses a different employer URL (legacy trust does not propagate).
    allow_employer = (candidate.source == "employer" and bool(candidate.employer_provenance)) or (
        official_status_value(job) == OFFICIAL_FOUND_VERIFIED and stored_verified_key_is_trusted(job)
        and verified_posting_key_from_url(result.final_url or candidate.url)
        == str(job.get("verified_posting_key") or "").strip()
    )
    if candidate.employer_provenance:
        from src.verified_posting_identity import posting_urls_equivalent
        if not posting_urls_equivalent(candidate.url, result.final_url or candidate.url, result.resolved_job_id):
            return ''
    return supported_specific_posting_key(
        result.final_url or candidate.url, allow_employer=allow_employer,
    )


def _record_exact_id(diagnostic, evidence):
    original, current = evidence["original_requisition_id"], evidence["current_requisition_id"]
    diagnostic.update(original_id=original, exact_id=(
        "failed" if evidence["requisition_conflict"] else "passed" if original and current
        else "not evaluated" if original or current else "unavailable"))


def _record_match_details(diagnostic, validation):
    from src.workflow_diagnostics import match_details
    diagnostic.update(stage="validate_job_identity", **match_details(validation))


def _candidate_diagnostic(candidate, result):
    deferred = ("not evaluated" if any((result.resolved_title, result.resolved_company,
                                       result.resolved_location)) else "unavailable")
    return dict(url=candidate.url, final_url=result.final_url,
                platform=ats_type_for_url(result.final_url or candidate.url) or candidate.source,
                discovery=candidate.source, fetch_status=result.status, http_status=result.http_status,
                word_count=result.word_count, resolved_title=result.resolved_title,
                resolved_company=result.resolved_company, resolved_location=result.resolved_location,
                posting_id=result.resolved_job_id, id_source=result.resolved_job_id_source,
                posting_integrity="unavailable", match_to_original=deferred, employer_ownership=deferred,
                canonical="not evaluated", exact_id="not evaluated", accepted=False)


def validate_candidate_result(
    job: dict,
    candidate: OfficialJobCandidate,
    result: JobDescriptionResult,
    *,
    diagnostic: dict | None = None,
) -> VerifiedOfficialJob | None:
    """``_validate_candidate_result``; while a run is recorded, one line says which rules decided (J-07)."""
    from src import run_journal_steps
    if not run_journal_steps.active():
        return _validate_candidate_result(job, candidate, result, diagnostic=diagnostic)
    seen = diagnostic if diagnostic is not None else {}       # only ever updated, never read for a decision
    token = run_journal_steps.CHECK.set({})
    try:
        verified = _validate_candidate_result(job, candidate, result, diagnostic=seen)
        check = run_journal_steps.CHECK.get()
    finally:
        run_journal_steps.CHECK.reset(token)
    run_journal_steps.posting_checked(job, candidate, result, seen, check, verified)
    return verified


def _validate_candidate_result(
    job: dict,
    candidate: OfficialJobCandidate,
    result: JobDescriptionResult,
    *,
    diagnostic: dict | None = None,
) -> VerifiedOfficialJob | None:
    if result.status != "enriched":
        if diagnostic is not None:
            diagnostic.update(stage="fetch_candidate_description", reason="retrieval did not return usable posting evidence")
        return None
    from src.enrichment.employer_careers import untrusted_lead_region_conflict
    if untrusted_lead_region_conflict(job, candidate.url, result.final_url):
        if diagnostic is not None:
            diagnostic.update(stage="untrusted_lead_region", posting_integrity="failed",
                              reason="fetched posting left the published Greenhouse region")
        return None
    from src.verified_posting_identity import fetched_posting_identifier_conflict
    if fetched_posting_identifier_conflict(result.final_url or candidate.url, result):
        if diagnostic is not None:
            diagnostic.update(stage="fetched_posting_identifier", posting_integrity="failed",
                              reason="conflicting fetched posting identity: URL and structured posting ID disagree")
        return None
    posting_key = candidate_specific_posting_key(job, candidate, result)
    if not posting_key:
        if diagnostic is not None:
            diagnostic.update(stage="candidate_specific_posting_key",
                              reason="supported specific posting identity or scope unavailable")
        return None
    if diagnostic is not None:
        diagnostic.update(posting_key=posting_key, posting_integrity="passed")

    from src.enrichment.job_identity import compare_posting_evidence
    evidence = compare_posting_evidence(job, result)
    if diagnostic is not None:
        observe_recording(_record_exact_id, diagnostic, evidence)
    if evidence['requisition_conflict']:
        if diagnostic is not None:
            diagnostic.update(stage="compare_posting_evidence", match_to_original="failed",
                              reason="explicit employer requisition conflict")
        return None
    from src.verified_posting_identity import posting_urls_equivalent
    if result.canonical_url:
        consistent = posting_urls_equivalent(
            result.final_url or candidate.url, result.canonical_url, result.resolved_job_id)
        if diagnostic is not None:
            diagnostic["canonical"] = "passed" if consistent else "failed"
        if not consistent:
            if diagnostic is not None:
                diagnostic.update(stage="posting_urls_equivalent", posting_integrity="failed",
                                  reason="conflicting fetched canonical posting identity")
            return None

    # Candidate fields are discovery/ranking hints, including expected-company
    # values supplied by ATS adapters. Only fetched posting metadata is evidence.
    from src.enrich_jobs import trusted_identity_proof
    identity_proof = trusted_identity_proof(job, result)
    from src.enrichment.guessed_boards import alert_own_description
    validation = validate_job_identity(
        original_title=job.get("title"),
        original_company=job.get("company_name"),
        original_location=job.get("location"),
        resolved_title=result.resolved_title,
        resolved_company=result.resolved_company,
        resolved_location=result.resolved_location,
        resolved_location_source=result.resolved_location_source,
        resolved_description=result.description,
        company_aliases=snapshot_aliases(job),
        original_description=alert_own_description(job),
        **identity_proof,
    )
    # J-03: a Workday posting that states a legal or internal name of the alert's company.
    # J-29: a shorter company name, on the board that the company's named website links to.
    from src.enrichment import short_company_names, workday_names
    validation = workday_names.accept(job, result, validation)
    validation = short_company_names.accept(job, result, validation, candidate.linked_board)
    from src import run_journal_steps
    run_journal_steps.note_validation(validation)          # reporting only (J-07)
    if diagnostic is not None:
        observe_recording(_record_match_details, diagnostic, validation)

    if not validation.accepted:
        return None

    if candidate.guessed_board:
        # Guessed boards stay "not verified": the board belongs to no proven employer.
        from src.enrichment.guessed_boards import alert_own_description
        from src.enrichment.job_identity import guessed_board_decision
        from src.verified_posting_identity import ats_company_agrees
        rejection, saved_location = guessed_board_decision(
            original_title=job.get("title"), original_company=job.get("company_name"),
            original_location=job.get("location"), original_description=alert_own_description(job),
            resolved_title=result.resolved_title,
            resolved_company_agrees=(ats_company_agrees(job.get("company_name"), result, snapshot_aliases(job))
                                     or workday_names.agrees(job, result)),
            resolved_location=result.resolved_location,
            resolved_location_source=result.resolved_location_source,
            resolved_description=result.description)
        if rejection:
            if diagnostic is not None:
                diagnostic.update(stage="guessed_board_rejection", match_to_original="failed", reason=rejection)
            return None
        if saved_location and saved_location != result.resolved_location:
            # The posting is abroad for an alert of only "Remote": keep its real place and countries.
            from dataclasses import replace as _replace
            _, separator, countries = saved_location.partition(" (countries: ")
            result = _replace(result, resolved_location=saved_location, stated_location=(
                result.stated_location and result.stated_location + separator + countries))

    # Posting identity is not employer ownership. An ATS-hosted posting whose
    # tenant ownership is not attested needs exact agreement with the company
    # the ATS itself reports; it can then only be a matched posting.
    ownership_rejection = ownership_unverified_company_reason(job, candidate, result)
    if ownership_rejection:
        if diagnostic is not None:
            diagnostic.update(stage="ownership_unverified_company_reason", reason=ownership_rejection,
                              employer_ownership="unavailable")
        return None

    company = job.get("company_name")
    # J-03 and J-29 give a match only: verification needs the company check that this posting did not
    # pass, even when the employer's own site links to the account (chain or registry).
    matched_only = validation.reason in (workday_names.ACCEPTED, short_company_names.ACCEPTED)
    verified = VerifiedOfficialJob(
        candidate=candidate,
        result=result,
        validation=validation,
        official_eligible=not matched_only and official_verification_eligible(candidate, result, company),
        ownership_attested=not matched_only and candidate_ownership_attested(candidate, result, company),
        exact_original_posting=bool(identity_proof["resolved_posting_key"]
                                    and identity_proof["trusted_original_posting_key"]
                                    == identity_proof["resolved_posting_key"]),
    )
    if diagnostic is not None:
        observe_recording(lambda: diagnostic.update(
            stage="accepted", accepted=True, official_eligible=verified.official_eligible,
            employer_ownership="passed" if verified.ownership_attested else "unavailable",
            basis=(candidate.employer_provenance or {}).get("basis"),
        ))
    return verified


def candidate_ownership_attested(candidate: OfficialJobCandidate, result: JobDescriptionResult,
                                 company: str | None) -> bool:
    """An attested A -> B/C chain of THIS employer covering this exact posting."""
    # Selection only: a structural claim (chain or registry). The save boundary
    # re-validates against the persisted registry entry.
    from src.verified_posting_identity import ownership_claim_supports
    return candidate.source == "employer" and ownership_claim_supports(
        candidate.employer_provenance, result.final_url or candidate.url, company)


def official_verification_eligible(candidate: OfficialJobCandidate, result: JobDescriptionResult,
                                   company: str | None) -> bool:
    from src.verified_posting_identity import is_ats_hosted_posting
    return (not is_ats_hosted_posting(result.final_url or candidate.url)
            or candidate_ownership_attested(candidate, result, company))


def ownership_unverified_company_reason(job: dict, candidate: OfficialJobCandidate,
                                        result: JobDescriptionResult) -> str:
    """Why an ownership-unverified ATS posting fails the company rule ('' if it passes/applies not)."""
    from src.enrichment import short_company_names, workday_names
    from src.verified_posting_identity import ATS_COMPANY_EVIDENCE_SOURCES, ats_company_agrees
    if (official_verification_eligible(candidate, result, job.get("company_name"))
            or ats_company_agrees(job.get("company_name"), result, snapshot_aliases(job))
            or workday_names.agrees(job, result)
            or short_company_names.agrees(job, result, candidate.linked_board)):
        return ""
    if not result.resolved_company or result.resolved_company_source not in ATS_COMPANY_EVIDENCE_SOURCES:
        return "ownership unverified: ATS-reported company evidence missing"
    return "ownership unverified: ATS-reported company does not exactly match"


def snapshot_aliases(job: dict) -> set[str]:
    """Independently established aliases from the job's registry snapshot (selection only).

    The save boundary re-reads aliases from the registry itself.
    """
    snapshot = job.get("employer_registry_snapshot")
    if not snapshot:
        return set()
    from src import employer_ownership_registry as registry
    from src.enrichment.job_identity import normalize_company_name
    return registry.authoritative_aliases(normalize_company_name(job.get("company_name")), snapshot=snapshot)


def _has_corroborated_city_match(item):
    return (item.validation.title_similarity == 1.0
            and item.validation.location_reason == AUTHORITATIVE_CITY_MATCH)


def _posting_match_rank(item):
    return (item.exact_original_posting, item.validation.confidence, _has_corroborated_city_match(item))


def _rank_distinct_postings(verified_jobs):
    # Ownership can select a representative of the same posting, never decide
    # which of two distinct postings the original alert described.
    distinct = []
    for item in sorted(verified_jobs, key=_posting_match_rank, reverse=True):
        url = item.result.final_url or item.candidate.url
        for index, prior in enumerate(distinct):
            prior_url = prior.result.final_url or prior.candidate.url
            if url == prior_url or same_specific_posting(url, prior_url):
                if item.official_eligible and not prior.official_eligible:
                    distinct[index] = item
                break
        else:
            distinct.append(item)
    return sorted(distinct, key=_posting_match_rank, reverse=True)


def choose_verified_candidate(
    verified_jobs: list[VerifiedOfficialJob],
    *,
    job: dict | None = None,
    route: str | None = None,
) -> OfficialJobResolutionResult:
    ranked = _rank_distinct_postings(verified_jobs)
    best = ranked[0]
    gap = None
    comparison = "not evaluated"
    if len(ranked) > 1:
        second = ranked[1]
        gap = best.validation.confidence - second.validation.confidence
        close = [item for item in ranked[1:]
                 if item.exact_original_posting == best.exact_original_posting
                 and best.validation.confidence - item.validation.confidence < AMBIGUOUS_CONFIDENCE_MARGIN]
        if best.exact_original_posting and not second.exact_original_posting:
            comparison = "exact original posting"
        elif not close:
            comparison = "met threshold"
        # A competing exact-title posting can still be the right job when its
        # location is missing, broader, or unresolved.
        elif _has_corroborated_city_match(best) and all(
                item.validation.title_similarity != 1.0 for item in close):
            comparison = "exact title and authoritative city"
        else:
            observe_recording(_record_ranking, job, route, ranked, gap, OFFICIAL_AMBIGUOUS, "below threshold")
            return OfficialJobResolutionResult(
                status=OFFICIAL_AMBIGUOUS,
                official_job_url=None,
                official_url_source=best.candidate.source,
                official_url_resolved_at=now_utc(),
                official_url_confidence=best.validation.confidence,
                official_url_validation_reason=_ambiguity_reason([best, *close]),
                resolved_title=best.result.resolved_title,
                resolved_company=best.result.resolved_company,
                resolved_location=best.result.resolved_location,
                stated_location=best.result.stated_location,
            )

    if not best.official_eligible:
        observe_recording(_record_ranking, job, route, ranked, gap, OFFICIAL_MATCHED_UNVERIFIED, comparison)
        # Same posting, ownership unverified: keep the description evidence,
        # never an official URL, verification or ownership claim.
        return OfficialJobResolutionResult(
            status=OFFICIAL_MATCHED_UNVERIFIED,
            official_job_url=None,
            official_url_source=best.candidate.source,
            official_url_resolved_at=now_utc(),
            official_url_confidence=best.validation.confidence,
            official_url_validation_reason=(
                best.validation.reason + "; employer ownership of the ATS tenant not independently established"),
            resolved_title=best.result.resolved_title,
            resolved_company=best.result.resolved_company,
            resolved_location=best.result.resolved_location,
            stated_location=best.result.stated_location,
            description_result=best.result,
            identity_validation=best.validation,
        )

    observe_recording(_record_ranking, job, route, ranked, gap, OFFICIAL_FOUND_VERIFIED, comparison)
    return OfficialJobResolutionResult(
        status=OFFICIAL_FOUND_VERIFIED,
        official_job_url=best.result.final_url or best.candidate.url,
        official_url_source=best.candidate.source,
        official_url_resolved_at=now_utc(),
        official_url_confidence=best.validation.confidence,
        official_url_validation_reason=best.validation.reason,
        resolved_title=best.result.resolved_title,
        resolved_company=best.result.resolved_company,
        resolved_location=best.result.resolved_location,
        stated_location=best.result.stated_location,
        description_result=best.result,
        identity_validation=best.validation,
        # 'registry': an authoritative registry entry's recorded chain (P1c-2);
        # the save boundary re-reads that entry. 'chain': proven in this process.
        ownership_attestation=(None if not best.ownership_attested else
                               "registry" if (best.candidate.employer_provenance or {}).get("basis")
                               == REGISTRY_BASIS else "chain"),
    )


def _ambiguity_reason(contenders):
    """Describe tied candidates by what they established: a matched posting
    without attested employer ownership is not a verified official candidate."""
    eligible = sum(1 for item in contenders if item.official_eligible)
    if eligible == len(contenders):
        return "multiple verified official candidates were too close to choose safely"
    if not eligible:
        return ("multiple matched postings were too close to choose safely; "
                "employer ownership not independently established for any of them")
    return ("multiple identity-matched candidates were too close to choose safely; "
            "not all are verified official postings")


def _record_ranking(job, route, ranked, gap, outcome, comparison):
    if job is None:
        return
    from src.workflow_diagnostics import emit

    for rank, item in enumerate(ranked, 1):
        emit(job, kind="Ranking", route=route, url=item.result.final_url or item.candidate.url,
             posting_key=next((trace.get("diagnostic", {}).get("posting_key")
                               for trace in reversed(job.get("candidate_validation_trace", []))
                               if trace.get("url") == item.candidate.url), None),
             rank=rank, confidence=item.validation.confidence, official_eligible=item.official_eligible,
             comparison="exact original posting" if item.exact_original_posting else None,
             word_count=item.result.word_count)
    emit(job, kind="Selection", route=route, outcome=outcome,
         comparison=comparison, confidence_difference=gap, ambiguity_threshold=AMBIGUOUS_CONFIDENCE_MARGIN,
         reason=("top identity-matched candidates too close" if outcome == OFFICIAL_AMBIGUOUS else
                 "highest ranked match; employer ownership unavailable" if outcome == OFFICIAL_MATCHED_UNVERIFIED else
                 "highest ranked eligible candidate"))


def _record_resolution(job, source, result):
    from src.workflow_diagnostics import emit
    reason = result.official_url_validation_reason
    if result.status == OFFICIAL_AMBIGUOUS:
        reason = "Multiple candidates passed posting identity checks and were too close to choose safely"
    emit(job, kind="Resolution", route=source, outcome=result.status,
         reason=reason, url=result.official_job_url)


def _emit_candidate_diagnostic(job, source, diagnostic):
    from src.workflow_diagnostics import emit
    emit(job, kind="Candidate", route=source, **diagnostic)


def _emit_ownership_diagnostic(job, url, method, proof):
    from src.workflow_diagnostics import emit_ownership_attempt
    emit_ownership_attempt(job, url, method, proof)


def resolve_from_candidates(
    job: dict,
    client: httpx.Client,
    candidates: Iterable[OfficialJobCandidate],
    source: str,
    *,
    deadline: float | None = None,
) -> OfficialJobResolutionResult:
    """Fetch and validate candidates; one retrieval diagnostic per attempt."""
    attempts: list[tuple[str, JobDescriptionResult | None, int]] = []
    try:
        result = _resolve_from_candidates(job, client, candidates, source,
                                          deadline=deadline, attempts=attempts)
        observe_recording(_record_resolution, job, source, result)
        return result
    finally:
        _record_candidate_diagnostics(job, source, attempts)


def _record_candidate_diagnostics(job, source, attempts):
    """Diagnostics use the final per-candidate trace reason; no behaviour change."""
    from src.enrichment import retrieval_diagnostics as diagnostics
    traces = job.get("candidate_validation_trace", [])
    for url, result, index in attempts:
        trace = traces[index] if index < len(traces) else {}
        if "diagnostic" in trace:
            observe_recording(_emit_candidate_diagnostic, job, source, trace["diagnostic"])
        if result is None:
            job.setdefault("retrieval_diagnostics", []).append({
                "record_key": job.get("record_key"), "stage": f"candidate:{source}",
                "candidate_url": diagnostics.sanitize_url(url), "method": "none",
                "fetch_status": trace.get("fetch_status", "skipped"),
                "note": trace.get("reason")})
            continue
        reason = str(trace.get("reason") or "")
        if trace.get("accepted"):
            identity = "accepted: " + reason
        elif reason.startswith("identity not evaluated"):
            identity = "not evaluated: fetch did not return a page"
        else:
            identity = "rejected: " + (reason or "unknown")
        diagnostics.record(job, stage=f"candidate:{source}", url=url, result=result,
                           method="http_get" + ("+browser" if str(getattr(result, "browser_fallback", "") or "")
                                               .startswith("attempted") else ""),
                           identity=identity)


def _resolve_from_candidates(
    job: dict,
    client: httpx.Client,
    candidates: Iterable[OfficialJobCandidate],
    source: str,
    *,
    deadline: float | None = None,
    attempts: list,
) -> OfficialJobResolutionResult:
    job.setdefault("candidate_validation_trace", [])
    timing = job.setdefault("enrichment_timing", {})
    ranked = ranked_candidates(
        job,
        candidates,
    )[:MAX_CANDIDATE_FETCHES]
    # R-01: equally good employer/ATS postings found before public search. Search
    # evidence joins them; it can never settle the tie by repeating one of them.
    # The ATS tier weighs equally good careers postings the same way.
    contenders = tuple(job.get("ambiguous_direct_candidates") or ()) if source in {"search", "ats"} else ()

    if not ranked and not contenders:
        return OfficialJobResolutionResult(
            status=OFFICIAL_NOT_FOUND,
            official_job_url=None,
            official_url_source=source,
            official_url_resolved_at=now_utc(),
            official_url_confidence=None,
            official_url_validation_reason="no official or known ATS candidates found",
            resolved_title=None,
            resolved_company=None,
            resolved_location=None,
        )

    verified_jobs: list[VerifiedOfficialJob] = []
    blocked_count = 0
    skipped_count = 0
    policy_skips = 0
    unchecked_postings = 0
    blocked_hosts: set[str] = set()
    last_rejection_reason: str | None = None

    for candidate in ranked:
        # A partially checked candidate set cannot establish a unique match:
        # defer and retry rather than select an unchecked competitor.
        if deadline is not None and time.monotonic() >= deadline:
            return OfficialJobResolutionResult(
                status=OFFICIAL_SEARCH_DEFERRED, official_job_url=None,
                official_url_source=source, official_url_resolved_at=now_utc(),
                official_url_confidence=None,
                official_url_validation_reason="official resolution time budget exceeded; retry safely",
                resolved_title=None, resolved_company=None, resolved_location=None,
            )
        host = hostname(candidate.url)
        if host and host in blocked_hosts and not ats_type_for_url(candidate.url):
            attempts.append((candidate.url, None, len(job["candidate_validation_trace"])))
            blocked_count += 1
            skipped_count += 1
            timing["blocked_host_skips"] = timing.get("blocked_host_skips", 0) + 1
            job["candidate_validation_trace"].append({
                "url": redact_protected_url(candidate.url), "accepted": False,
                "fetch_status": "skipped_blocked_host",
                "reason": "another URL on this host was blocked for this job",
                "elapsed_ms": 0,
                "diagnostic": {"url": candidate.url, "stage": "blocked_host",
                               "reason": "another URL on the host was blocked",
                               "posting_integrity": "not evaluated", "match_to_original": "not evaluated",
                               "employer_ownership": "not evaluated"},
            })
            continue

        fetch_started = time.monotonic()
        result = fetch_candidate_description(candidate, client)
        diagnostic = observe_recording(_candidate_diagnostic, candidate, result)
        extra = {"diagnostic": diagnostic} if diagnostic is not None else {}
        attempts.append((candidate.url, result, len(job["candidate_validation_trace"])))
        from src.verified_posting_identity import breezy_posting_scope
        if breezy_posting_scope(result.final_url or '') and result.status == 'enriched':
            from dataclasses import replace
            from src.enrichment.ats.breezy import employer_provenance
            proof = employer_provenance(job, result, client)
            if diagnostic is not None:
                observe_recording(_emit_ownership_diagnostic, job, candidate.url, "breezy", proof)
            if proof:
                candidate = replace(candidate, source='employer', employer_provenance=proof)
        from src.verified_posting_identity import hosted_tenant_posting_scope
        if (hosted_tenant_posting_scope(result.final_url or '') and result.status == 'enriched'
                and not candidate.employer_provenance):
            # Search-found Pinpoint/Rippling postings still need the employer's
            # own site to publish this exact tenant; the posting cannot vouch.
            from dataclasses import replace
            from src.enrichment.ats.hosted_tenants import employer_provenance as hosted_provenance
            proof = hosted_provenance(job, result, client)
            if diagnostic is not None:
                observe_recording(_emit_ownership_diagnostic, job, candidate.url, "hosted_tenant", proof)
            if proof:
                candidate = replace(candidate, source='employer', employer_provenance=proof)
        elapsed_ms = round(1000 * (time.monotonic() - fetch_started), 1)
        timing["candidate_fetch_ms"] = round(
            timing.get("candidate_fetch_ms", 0) + elapsed_ms, 1
        )
        timing["candidate_fetches"] = timing.get("candidate_fetches", 0) + 1
        if result.status == POLICY_SKIPPED:
            policy_skips += 1
            possible_posting = skipped_destination_may_be_posting(result.final_url)
            unchecked_postings += possible_posting
            job["candidate_validation_trace"].append({
                "url": redact_protected_url(candidate.url), "final_url": result.final_url,
                "accepted": False, "fetch_status": POLICY_SKIPPED, "elapsed_ms": elapsed_ms,
                "reason": result.error_message, "potential_posting": possible_posting,
                **extra,
            })
            if diagnostic is not None:
                diagnostic.update(stage="retrieval_policy", reason="retrieval skipped by policy")
            continue
        if result.status == "blocked":
            job["candidate_validation_trace"].append({"url": candidate.url, "accepted": False,
                "fetch_status": result.status, "elapsed_ms": elapsed_ms,
                "reason": "identity not evaluated: posting fetch blocked", **extra})
            if diagnostic is not None:
                diagnostic.update(stage="fetch_candidate_description", reason="posting fetch blocked")
            blocked_count += 1
            if host:
                blocked_hosts.add(host)
            continue

        verified = validate_candidate_result(
            job=job,
            candidate=candidate,
            result=result,
            **extra,
        )

        job["candidate_validation_trace"].append({"url": candidate.url,
            "accepted": verified is not None, "fetch_status": result.status,
            "final_url": result.final_url, "official_url_source": candidate.source,
            "elapsed_ms": elapsed_ms,
            "reason": verified.validation.reason if verified else "fetched posting did not pass existing identity validation",
            "http_status": result.http_status, "word_count": result.word_count,
            "resolved_title": result.resolved_title, "resolved_company": result.resolved_company, **extra})
        if verified is None:
            from src.enrichment import company_pages
            company_pages.keep(job, result)
            from src.enrichment.job_identity import compare_posting_evidence
            from src.verified_posting_identity import posting_urls_equivalent
            if compare_posting_evidence(job, result)['requisition_conflict']:
                last_rejection_reason = 'explicit employer requisition conflict'
                job['candidate_validation_trace'][-1]['reason'] = last_rejection_reason
                continue
            if result.canonical_url and not posting_urls_equivalent(
                    result.final_url or candidate.url, result.canonical_url, result.resolved_job_id):
                last_rejection_reason = 'conflicting fetched canonical posting identity'
                job['candidate_validation_trace'][-1]['reason'] = last_rejection_reason
                continue
            from src.enrichment.employer_careers import untrusted_lead_region_conflict
            if untrusted_lead_region_conflict(job, candidate.url, result.final_url):
                last_rejection_reason = 'fetched posting left the published Greenhouse region'
                job['candidate_validation_trace'][-1]['reason'] = last_rejection_reason
                continue
            from src.verified_posting_identity import fetched_posting_identifier_conflict
            if fetched_posting_identifier_conflict(result.final_url or candidate.url, result):
                last_rejection_reason = 'conflicting fetched posting identity: URL and structured posting ID disagree'
                job['candidate_validation_trace'][-1]['reason'] = last_rejection_reason
                continue
            if result.status == "enriched" and not candidate_specific_posting_key(job, candidate, result):
                last_rejection_reason = "fetched URL lacks supported specific posting identity/provenance"
                job["candidate_validation_trace"][-1]["reason"] = last_rejection_reason
                continue
            if result.status == "enriched" or result.resolved_title or result.resolved_company:
                from src.enrich_jobs import trusted_identity_proof
                validation = validate_job_identity(
                    original_title=job.get("title"),
                    original_company=job.get("company_name"),
                    original_location=job.get("location"),
                    resolved_title=result.resolved_title,
                    resolved_company=result.resolved_company,
                    resolved_location=result.resolved_location,
                    resolved_location_source=result.resolved_location_source,
                    resolved_description=result.description,
                    **trusted_identity_proof(job, result),
                )
                last_rejection_reason = validation.reason
                if validation.accepted and result.status == "enriched":
                    # Identity alone passed; the ownership company rule rejected it.
                    last_rejection_reason = (ownership_unverified_company_reason(job, candidate, result)
                                             or validation.reason)
                job["candidate_validation_trace"][-1]["reason"] = last_rejection_reason
            continue

        verified_jobs.append(verified)

    # Do not return even a seemingly valid match if there are unchecked
    # candidates due to deadline expiry; ambiguity must remain detectable.
    if deadline is not None and time.monotonic() >= deadline:
        return OfficialJobResolutionResult(
            status=OFFICIAL_SEARCH_DEFERRED, official_job_url=None,
            official_url_source=source, official_url_resolved_at=now_utc(),
            official_url_confidence=None,
            official_url_validation_reason="official resolution time budget exceeded; retry safely",
            resolved_title=None, resolved_company=None, resolved_location=None,
        )

    if verified_jobs and (unchecked_postings or skipped_count):
        # Do not promote a match when another potentially competing posting
        # was skipped rather than actually fetched and checked. A known
        # non-posting destination cannot compete.
        return OfficialJobResolutionResult(
            status=OFFICIAL_SEARCH_DEFERRED, official_job_url=None,
            official_url_source=source, official_url_resolved_at=now_utc(),
            official_url_confidence=None,
            official_url_validation_reason=(
                "candidate retrieval skipped by policy"
                if unchecked_postings else "potential competing posting skipped on blocked host"
            ),
            resolved_title=None, resolved_company=None, resolved_location=None,
        )

    verified_jobs = [*contenders, *verified_jobs]
    if verified_jobs:
        chosen = choose_verified_candidate(verified_jobs, job=job, route=source)
        # Kept in memory, only for a caller that runs the search stage next (it
        # opens the slot): these are live objects, not checkpoint or stored data.
        if (chosen.status == OFFICIAL_AMBIGUOUS and source != "search"
                and "ambiguous_direct_candidates" in job):
            job["ambiguous_direct_candidates"] = tuple(verified_jobs)
        if chosen.description_result:
            from dataclasses import replace
            from src.enrichment.job_identity import compare_posting_evidence
            selected = next(v for v in verified_jobs if v.result is chosen.description_result)
            identity_evidence = compare_posting_evidence(job, chosen.description_result)
            chosen = replace(chosen,
                posting_identity_evidence=identity_evidence,
                employer_provenance=selected.candidate.employer_provenance,
                # This existing persisted reason carries the distinction even
                # where callers do not retain the additional diagnostic fields.
                official_url_validation_reason=(
                    chosen.official_url_validation_reason + '; current employer posting verified; historical match: '
                    + identity_evidence['historical_match']
                    if selected.candidate.employer_provenance and chosen.status == OFFICIAL_FOUND_VERIFIED
                    else chosen.official_url_validation_reason))
        trace = job.get("public_search_trace", {})
        if trace.get("provider") and chosen.status == OFFICIAL_FOUND_VERIFIED:
            metric(client, trace["provider"], "verified_official_resolutions")
            from src.repositories.recommendation_repository import description_state
            description = chosen.description_result
            if description and description_state({"description": description.description,
                    "raw_description_word_count": description.word_count}) == "FULL_JD":
                metric(client, trace["provider"], "descriptions_recovered")
        return chosen

    if blocked_count == len(ranked):
        return OfficialJobResolutionResult(
            status=OFFICIAL_BLOCKED,
            official_job_url=None,
            official_url_source=source,
            official_url_resolved_at=now_utc(),
            official_url_confidence=None,
            official_url_validation_reason="all official candidates were blocked",
            resolved_title=None,
            resolved_company=None,
            resolved_location=None,
        )

    return OfficialJobResolutionResult(
        status=(OFFICIAL_INSUFFICIENT_IDENTITY if unchecked_postings or (last_rejection_reason
                and "independent same-posting proof unavailable" in last_rejection_reason
                and "resolved title missing" not in last_rejection_reason)
                else OFFICIAL_NOT_FOUND),
        official_job_url=None,
        official_url_source=source,
        official_url_resolved_at=now_utc(),
        official_url_confidence=None,
        official_url_validation_reason=(
            ("candidate retrieval skipped by policy" if unchecked_postings else last_rejection_reason)
            or ("non-posting destination skipped by policy" if policy_skips
                else "official candidates did not validate as the same job")
        ),
        resolved_title=None,
        resolved_company=None,
        resolved_location=None,
    )


# Search-stage outcomes that complete an owed public search (a genuine miss included).
GENUINE_SEARCH_OUTCOMES = frozenset({
    OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED, OFFICIAL_NOT_FOUND, OFFICIAL_AMBIGUOUS,
    OFFICIAL_BLOCKED, OFFICIAL_INSUFFICIENT_IDENTITY,
})
TIME_BUDGET_DEFERRAL = "official resolution time budget exceeded"


def public_search_concluded(job, resolution) -> bool:
    """The search stage finished: the provider answered and its leads were judged.

    Not concluded: an exhausted request budget, an open circuit, a provider
    error or refusal, or a time budget that ran out. A lead that policy forbids
    checking does conclude it (the restriction is recorded; retrying cannot help).
    An ambiguous employer result is not evidence of a search either way: only an
    answered search concludes it.
    """
    status = getattr(resolution, "status", None)
    if status == OFFICIAL_AMBIGUOUS:
        return bool(job.get("paid_search_completed"))
    if status == OFFICIAL_SEARCH_DEFERRED:
        return bool(job.get("paid_search_completed")) and not str(
            getattr(resolution, "official_url_validation_reason", None) or "").startswith(TIME_BUDGET_DEFERRAL)
    if status == OFFICIAL_BLOCKED and getattr(resolution, "error_message", None):
        return False   # the provider itself refused the request
    return status in GENUINE_SEARCH_OUTCOMES


DIRECT_STAGE = "direct"   # employer careers site, then the company's ATS
ATS_STAGE = "ats"         # the company's ATS alone: its careers posting is already known
SEARCH_STAGE = "search"   # public search and the leads it supplies


def resolve_official_job(
    job: dict,
    client: httpx.Client,
    search_circuit: PublicSearchCircuit | None = None,
    *,
    stages: tuple[str, ...] = (DIRECT_STAGE, SEARCH_STAGE),
    deadline: float | None = None,
) -> OfficialJobResolutionResult | None:
    """Discover direct ATS postings first, under a cooperative per-job budget.

    Callers may run the stages separately (direct, then search later) under one
    shared deadline. A direct-only call returns None when it is inconclusive.
    """
    protect_http_client(client)
    timing = job.setdefault("enrichment_timing", {})
    if deadline is None:
        deadline = time.monotonic() + OFFICIAL_RESOLUTION_BUDGET_SECONDS
    if stages == (ATS_STAGE,):
        return _resolve_ats_tier(job, client, deadline, timing)
    direct = None
    if DIRECT_STAGE in stages:
        if SEARCH_STAGE in stages:
            job["ambiguous_direct_candidates"] = ()
        direct = _resolve_direct_stage(job, client, deadline, timing)
        if SEARCH_STAGE not in stages or (direct is not None and direct.status != OFFICIAL_AMBIGUOUS):
            return direct
    found = _resolve_search_stage(job, client, search_circuit, deadline, timing)
    if direct is not None and not public_search_concluded(job, found) and not paid_search_budget_deferral(
            found.status, found.official_url_validation_reason):
        return direct   # search could not run: the ambiguous employer result stands
    return found


def description_objective_open(job) -> bool:
    """This record still needs a complete description (the caller's current view)."""
    return bool(job.get("description_objective_open", job.get("needs_description_enrichment", True) is not False
                        and job.get("description_state") != "FULL_JD"))


def _resolve_direct_stage(job, client, deadline, timing):
    """Employer careers site, then the company's ATS. None when inconclusive.

    The ATS tier runs for whatever the careers tier left open: both objectives,
    or only the description behind an established careers link.
    """
    from src.enrichment.employer_careers import discover_employer_candidates
    from src import run_journal_steps
    with run_journal_steps.step(run_journal_steps.COMPANY):   # reporting only (J-07)
        employer_candidates = discover_employer_candidates(job, client, deadline=deadline)
        employer_result = (resolve_from_candidates(job, client, employer_candidates, 'employer', deadline=deadline)
                           if employer_candidates else None)
        run_journal_steps.tier_result(job, run_journal_steps.COMPANY, employer_result,
                                      looked=bool(employer_candidates), what="The company's own site")
    if employer_candidates:
        if employer_result.status in {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED}:
            text = employer_result.description_result
            if description_objective_open(job) and (text is None or incomplete_description(text)):
                from dataclasses import replace
                return replace(employer_result, ats_continuation=_resolve_ats_tier(job, client, deadline, timing))
            return employer_result
        if employer_result.status == OFFICIAL_AMBIGUOUS and "ambiguous_direct_candidates" in job:
            # Equally good careers postings: the ATS is weighed with them.
            return _resolve_ats_tier(job, client, deadline, timing) or employer_result
        if employer_result.status in {OFFICIAL_AMBIGUOUS, OFFICIAL_SEARCH_DEFERRED}:
            return employer_result
    return _resolve_ats_tier(job, client, deadline, timing)


def _resolve_ats_tier(job, client, deadline, timing):
    """The company's ATS. None when inconclusive. Its lines go to 05-ats (J-07)."""
    from src import run_journal_steps
    with run_journal_steps.step(run_journal_steps.ATS):
        found = _resolve_ats_tier_work(job, client, deadline, timing)
        run_journal_steps.tier_result(job, run_journal_steps.ATS, found, looked=True, what="The job sites")
        return found


def _resolve_ats_tier_work(job, client, deadline, timing):
    ats_started = time.monotonic()
    # P10: an ATS tenant published on an employer page without organization
    # metadata is an untrusted lead (no employer provenance): ordinary ATS
    # candidates, checked by the unchanged identity and company rules.
    from src.enrichment.employer_careers import untrusted_ats_candidates
    published = untrusted_ats_candidates(job, client, deadline=deadline)
    try:
        ats_candidates = discover_ats_candidates(
            job=job,
            client=client,
        )
    except Exception:
        ats_candidates = []
    finally:
        timing["ats_discovery_ms"] = round(
            1000 * (time.monotonic() - ats_started), 1
        )
    seen = {candidate.url for candidate in published}
    ats_candidates = published + [candidate for candidate in ats_candidates if candidate.url not in seen]

    if ats_candidates:
        ats_result = resolve_from_candidates(
            job=job,
            client=client,
            candidates=ats_candidates,
            source="ats",
            deadline=deadline,
        )

        if ats_result.status in {
            OFFICIAL_FOUND_VERIFIED,
            OFFICIAL_MATCHED_UNVERIFIED,
            OFFICIAL_AMBIGUOUS,
            OFFICIAL_SEARCH_DEFERRED,
        }:
            return ats_result
    return None


def _mark_unrelated_leads(job, client, leads, candidates):
    """A search result whose site does not carry the company's name is a guess at its home page.

    When that site is rate-limited the answered search still stands: deferring the job would
    pay for the same search in every run.
    """
    from src.enrichment.ats.base import company_slug_candidates
    from src.enrichment.employer_careers import parent_probe_token
    from src.enrichment.host_pauses import guard_of
    guard = guard_of(client)
    if guard is None:
        return
    company = discovery_company_name(job)
    names = [name for name in (*company_slug_candidates(company), parent_probe_token(company)) if name]
    postings = {hostname(candidate.url) for candidate in candidates}
    unrelated = {host for host in map(hostname, leads)
                 if host and host not in postings and not any(name in host for name in names)}
    guard.optional(unrelated | {"www." + host for host in unrelated})   # after they were asked


def _resolve_search_stage(job, client, search_circuit, deadline, timing):
    """Public search, the leads it supplies, then the final outcome. Its lines go to 06-web-search (J-07)."""
    from src import run_journal_steps
    with run_journal_steps.step(run_journal_steps.SEARCH):
        return _resolve_search_stage_work(job, client, search_circuit, deadline, timing)


def _resolve_search_stage_work(job, client, search_circuit, deadline, timing):
    from src.enrichment.employer_careers import discover_employer_candidates, excluded_corporate_lead
    if time.monotonic() >= deadline:
        return OfficialJobResolutionResult(
            status=OFFICIAL_SEARCH_DEFERRED, official_job_url=None,
            official_url_source="search", official_url_resolved_at=now_utc(),
            official_url_confidence=None,
            official_url_validation_reason="official resolution time budget exceeded before public search",
            resolved_title=None, resolved_company=None, resolved_location=None,
        )

    try:
        candidates = (search_circuit.search(job, client) if search_circuit
                      else search_candidates(job, client))
        # The provider answered (or the run's cache did): the paid search for
        # this job is complete, whatever the candidates later show.
        job["paid_search_completed"] = True
    except (SearchDeferredError, SearchBudgetExhausted) as error:
        # Without a circuit, an exhausted budget reaches here directly; it is
        # the same deferral, never an ERROR outcome.
        reason = (PAID_SEARCH_BUDGET_DEFERRAL if isinstance(error, SearchBudgetExhausted)
                  else str(error))
        return OfficialJobResolutionResult(
            status=OFFICIAL_SEARCH_DEFERRED, official_job_url=None,
            official_url_source="search", official_url_resolved_at=now_utc(),
            official_url_confidence=None, official_url_validation_reason=reason,
            resolved_title=None, resolved_company=None, resolved_location=None,
            error_message=reason,
        )
    except PermissionError as error:
        return OfficialJobResolutionResult(
            status=OFFICIAL_BLOCKED,
            official_job_url=None,
            official_url_source="search",
            official_url_resolved_at=now_utc(),
            official_url_confidence=None,
            official_url_validation_reason=str(error),
            resolved_title=None,
            resolved_company=None,
            resolved_location=None,
            error_message=str(error),
        )
    except Exception as error:
        return OfficialJobResolutionResult(
            status=OFFICIAL_ERROR,
            official_job_url=None,
            official_url_source="search",
            official_url_resolved_at=now_utc(),
            official_url_confidence=None,
            official_url_validation_reason=str(error),
            resolved_title=None,
            resolved_company=None,
            resolved_location=None,
            error_message=f"{type(error).__name__}: {error}",
        )

    # A job board found by search is not published by the employer: the guessed-board
    # rules apply to its postings (user decision, December 24, 2026). They stay unverified.
    candidates = [mark_unpublished_board(job, candidate) for candidate in candidates]
    # Tavily may find the employer's real Workday career-site homepage
    # rather than a specific posting. Query that public tenant's CXS listing
    # without extra Tavily credits, then fetch/validate matching postings.
    # Untrusted search data never becomes accepted title/company evidence.
    seen_urls = {candidate.url for candidate in candidates}
    search_trace = job.get("public_search_trace") or {}
    # Search may supply a corporate-site lead. It must pass fetched branding
    # and careers-link verification just like a domain probe; the search label
    # itself never grants employer provenance.
    possible_leads = [hit.get('url', '') for hit in search_trace.get('organic_results', [])
                      if not looks_like_individual_posting_url(hit.get('url', ''))
                      and not ats_type_for_url(hit.get('url', ''))]
    # Known aggregators never enter corporate ownership probing (no request is
    # made); their results remain ordinary search candidates above.
    from src.enrichment.employer_careers import record_skipped_ownership_leads
    record_skipped_ownership_leads(job, [url for url in possible_leads if excluded_corporate_lead(url)])
    corporate_leads = [url for url in possible_leads if not excluded_corporate_lead(url)][:2]
    from src.verified_posting_identity import employer_posting_path_id
    search_postings = [candidate for candidate in candidates
                       if not ats_type_for_url(candidate.url) and employer_posting_path_id(candidate.url)]
    if (corporate_leads or search_postings) and time.monotonic() < deadline:
        for lead in discover_employer_candidates(
                job, client, deadline=deadline, corporate_leads=corporate_leads, search_postings=search_postings):
            if lead.url not in seen_urls:
                candidates.append(lead)
                seen_urls.add(lead.url)
                continue
            # The employer chain independently authorized this exact URL,
            # either from inventory or confirmed host scope. Swap it in for the
            # search-only copy at the same position, so no duplicate fetch
            # occurs. Provenance comes only from the chain, never from search.
            proven = (lead.source == 'employer' and lead.employer_provenance
                      and lead.employer_provenance.get('posting_url') == lead.url)
            index = next((i for i, existing in enumerate(candidates)
                          if existing.url == lead.url and not existing.employer_provenance), None)
            if proven and index is not None:
                candidates[index] = lead
        # P10: untrusted ATS leads published on a search-lead page; no search request.
        from src.enrichment.employer_careers import untrusted_ats_candidates
        for lead in untrusted_ats_candidates(job, client, deadline=deadline):
            if lead.url not in seen_urls:
                candidates.append(lead)
                seen_urls.add(lead.url)
        _mark_unrelated_leads(job, client, corporate_leads, candidates)
    workday_homepages = [
        hit["url"] for hit in search_trace.get("organic_results", [])
        if ats_type_for_url(hit.get("url", "")) == "workday"
        and not looks_like_individual_posting_url(hit.get("url", ""))
    ][:1]
    for homepage in workday_homepages:
        if time.monotonic() >= deadline:
            break
        lead_started = time.monotonic()
        leads = workday.discover_from_search_homepage(job, client, homepage)
        timing["workday_listing_discovery_ms"] = round(
            1000 * (time.monotonic() - lead_started), 1
        )
        search_trace["workday_listing_candidates_found"] = len(leads)
        for lead in leads:
            if lead.url not in seen_urls:
                candidates.append(lead)
                seen_urls.add(lead.url)

    found = resolve_from_candidates(
        job=job,
        client=client,
        candidates=candidates,
        source="search",
        deadline=deadline,
    )
    found = _search_board_lists(job, client, deadline, candidates, search_trace, found)
    return _embedded_board_leads(job, client, deadline, seen_urls, found)


def _embedded_board_leads(job, client, deadline, seen_urls, found):
    """J-09: boards inside the company's own careers page, last and only for a job still not found.

    Today's leads, their order and their result are untouched: a new lead can add a posting, never
    take the place of one.
    """
    from src.enrichment import embedded_boards
    settled = {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED, OFFICIAL_AMBIGUOUS, OFFICIAL_SEARCH_DEFERRED}
    if found.status in settled:
        embedded_boards.not_needed(job)
        return found
    tried = seen_urls | {entry.get("url") for entry in job.get("candidate_validation_trace") or ()}
    listed = [candidate for candidate in embedded_boards.candidates(job, client, deadline=deadline)
              if candidate.url not in tried]
    if not listed or time.monotonic() >= deadline:
        return found
    from_board = resolve_from_candidates(job=job, client=client, candidates=listed, source="search", deadline=deadline)
    return from_board if from_board.status in settled else found


def mark_unpublished_board(job, candidate):
    """Apply the guessed-board rules to a search result on a job board the employer did not publish."""
    from dataclasses import replace as _replace
    from src.enrichment.guessed_boards import established_boards
    from src.verified_posting_identity import recruitment_scope
    if candidate.source == "employer" or candidate.employer_provenance or candidate.guessed_board:
        return candidate
    platform = ats_type_for_url(candidate.url)
    if not platform or recruitment_scope(candidate.url) in established_boards(job):
        return candidate
    return _replace(candidate, guessed_board=True)


# Rule 2 (user decision, December 24, 2026): a company page on a known job board found by
# search, whose posting is gone or is another job, leads to that company's job list.
SEARCH_BOARD_LISTS = 2


def _search_board_lists(job, client, deadline, candidates, search_trace, found):
    from src.enrichment.ats import BOARD_LIST_PLATFORMS, board_candidates
    from src.verified_posting_identity import recruitment_scope
    if found.status in {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED, OFFICIAL_AMBIGUOUS,
                        OFFICIAL_SEARCH_DEFERRED, OFFICIAL_BLOCKED}:
        return found
    links = [candidate.url for candidate in candidates if candidate.source != "employer"]
    links += [hit.get("url", "") for hit in (search_trace or {}).get("organic_results", [])]
    boards = {}
    for link in links:
        platform, tenant = recruitment_scope(link)
        if platform in BOARD_LIST_PLATFORMS and tenant:
            boards.setdefault((platform, tenant), link)
    tried = {candidate.url for candidate in candidates}
    listed = []
    for (platform, tenant), link in list(boards.items())[:SEARCH_BOARD_LISTS]:
        if time.monotonic() >= deadline:
            break
        found_here = [mark_unpublished_board(job, candidate) for candidate in board_candidates(job, client, link)
                      if candidate.url not in tried]
        job.setdefault("employer_discovery_trace", []).append(dict(
            reason="search_board_list_read", platform=platform, board=link, candidates_found=len(found_here)))
        listed.extend(found_here)
        tried.update(candidate.url for candidate in found_here)
    if not listed or time.monotonic() >= deadline:
        return found
    from_list = resolve_from_candidates(job=job, client=client, candidates=listed, source="search",
                                        deadline=deadline)
    return from_list if from_list.status in {OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED,
                                             OFFICIAL_AMBIGUOUS, OFFICIAL_SEARCH_DEFERRED} else found
