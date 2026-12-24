"""Thin ATS candidate discovery adapters for official job resolution."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace

import httpx

from src.enrichment.ats import (
    ashby,
    avature,
    careerplug,
    greenhouse,
    icims,
    jazzhr,
    lever,
    manatal,
    smartrecruiters,
    workable,
    workday,
)
from src.enrichment.guessed_boards import guessed_listing_rejected, is_guessed_board
from src.enrichment.ats.base import (
    MAX_ATS_PAGES,
    MAX_ATS_RESULTS,
    ATS_REQUEST_TIMEOUT,
    OfficialJobCandidate,
)


ADAPTERS = (
    greenhouse,
    lever,
    ashby,
    smartrecruiters,
    icims,
    workday,
    # Added platforms probe last, with at most two slug guesses each.
    workable,
    jazzhr,
    avature,
    careerplug,
    manatal,
)


ATS_DISCOVERY_CACHE: dict[str, tuple[OfficialJobCandidate, ...]] = {}


def normalized_company_key(
    company_name: str | None,
) -> str:
    return " ".join(str(company_name or "").casefold().split())


def normalized_job_cache_key(
    job: dict,
) -> str:
    company = normalized_company_key(
        str(job.get("company_name") or "")
    )
    title = " ".join(str(job.get("title") or "").casefold().split())

    return f"{company}|{title}"


def known_platforms(job: dict) -> set[str]:
    """ATS platforms already tied to this company: by its own page, a stored link or the registry."""
    from src.employer_ownership_registry import CONTRADICTED
    from src.enrichment.official_job_resolver import ats_type_for_url
    proof = job.get("employer_careers_provenance") or {}
    links = [job.get("official_job_url"), job.get("resolved_candidate_url"),
             proof.get("careers_url"), proof.get("published_destination"),
             None if job.get("link_unproven") else job.get("apply_url")]
    platforms = {ats_type_for_url(str(link)) for link in links if link}
    platforms |= {lead.get("provider") for lead in job.get("untrusted_ats_leads") or ()}
    platforms |= {entry.get("scope_provider") for entry in (job.get("employer_registry_snapshot") or {}).get("entries", ())
                  if entry.get("validity_state") != CONTRADICTED}
    return platforms - {None}


def discover_ats_candidates(
    job: dict,
    client: httpx.Client,
) -> list[OfficialJobCandidate]:
    company_key = normalized_job_cache_key(job)

    if company_key == "|":
        return []
    # Guessed boards are filtered by this job's location too.
    company_key += "|" + " ".join(str(job.get("location") or "").casefold().split())

    cached = ATS_DISCOVERY_CACHE.get(company_key)

    if cached is not None:
        return list(cached)

    discovered: list[OfficialJobCandidate] = []

    # Employer-first discovery has already queried the published recruitment
    # path. Once its platform is established, guessing unrelated ATS tenants is
    # redundant; preserve public-search fallback for missing positions.
    from src.enrichment.employer_careers import CAREERS_CACHE, CACHE_TTL_SECONDS
    from src.enrichment.job_identity import normalize_company_name
    import time
    known = CAREERS_CACHE.get(normalize_company_name(job.get('company_name')))
    if known and time.monotonic() - known[0] < CACHE_TTL_SECONDS and known[1].get('platforms'):
        job.setdefault('employer_discovery_trace', []).append(dict(
            reason='unrelated_ats_guesses_skipped_verified_platform',
            platforms=list(known[1]['platforms'])))
        return []

    # Discovery only: tenant slugs are guessed from the normalized search name.
    from src.enrichment.official_job_resolver import discovery_company_name
    probe_job = dict(job, company_name=discovery_company_name(job))
    from src.enrichment.host_pauses import guard_of
    guard = guard_of(client)
    # Workday is only asked at an address that is already known, so it is never a guess.
    from src.enrichment.guessed_boards import guessed_boards_of
    memory = guessed_boards_of(client)
    known_boards = known_platforms(job) | {workday.SOURCE} if guard is not None or memory is not None else set()
    for adapter in ADAPTERS:
        needed = set(guard.needed()) if guard is not None else set()
        guess = memory is not None and adapter.SOURCE not in known_boards
        try:
            with memory.guessing(adapter.SOURCE) if guess else nullcontext():
                adapter_candidates = adapter.discover_candidates(
                    job=probe_job,
                    client=client,
                )
        except Exception:
            continue
        finally:
            if guard is not None and adapter.SOURCE not in known_boards:
                skipped = set(guard.needed()) - needed
                guard.optional(skipped)
                job["skipped_guesses"] = tuple(sorted({*job.get("skipped_guesses", ()), *skipped}))

        # A guessed board can be another company's with the same name: its listings must
        # show this job's main title words, and a conflicting location drops them. The next
        # boards are then asked, as when a board has no such job.
        kept = []
        for candidate in adapter_candidates:
            if isinstance(candidate, OfficialJobCandidate) and is_guessed_board(
                    job, candidate.url, getattr(adapter, "SOURCE", None)):
                rejected = guessed_listing_rejected(job, candidate)
                if rejected:
                    job.setdefault("employer_discovery_trace", []).append(dict(
                        reason="guessed_board_listing_rejected", platform=adapter.SOURCE,
                        title=candidate.title, location=candidate.location, why=rejected))
                    continue
                candidate = replace(candidate, guessed_board=True)
            kept.append(candidate)
        discovered.extend(kept)

        if discovered:
            break

    # An unsuccessful probe is not a durable statement about an employer's
    # inventory. In particular, do not cache transient blocking as no jobs.
    if discovered:
        ATS_DISCOVERY_CACHE[company_key] = tuple(discovered[:MAX_ATS_RESULTS])

    return discovered[:MAX_ATS_RESULTS]


# Platforms whose company job list can be read from any link to the company's board.
_BOARD_API = {
    "lever": "https://api.lever.co/v0/postings/{tenant}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{tenant}",
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{tenant}/postings",
    "workable": "https://apply.workable.com/api/v1/widget/accounts/{tenant}",
}
BOARD_LIST_PLATFORMS = frozenset({"greenhouse", "careerplug", "manatal", *_BOARD_API})


def board_candidates(job: dict, client: httpx.Client, url: str) -> list[OfficialJobCandidate]:
    """The job list of the company board ``url`` belongs to, ranked for this job.

    One read of that company's list (the run keeps every board answer). Candidates are
    discovery hints; the resolver checks the opened posting as for any other.
    """
    from src.verified_posting_identity import recruitment_scope
    from src.enrichment.ats.base import filter_and_rank_candidates, response_json, safe_get
    platform, tenant = recruitment_scope(url)
    if platform not in BOARD_LIST_PLATFORMS or not tenant:
        return []
    company = str(job.get("company_name") or "")
    if platform == "careerplug":
        return careerplug.discover_tenant(job, client, tenant)
    if platform == "manatal":
        return manatal.discover_tenant(job, client, tenant)
    if platform == "greenhouse":
        region = greenhouse.greenhouse_region(url) or "standard"
        api = greenhouse.greenhouse_board_api_url(tenant, region)
    else:
        api = _BOARD_API[platform].format(tenant=tenant)
    response = safe_get(client, api) if api else None
    payload = response_json(response) if response is not None else None
    if payload is None:
        return []
    found = (greenhouse.parse_greenhouse_jobs(payload, tenant, company, region) if platform == "greenhouse"
             else lever.parse_lever_jobs(payload, company) if platform == "lever"
             else {"ashby": ashby.parse_ashby_jobs, "smartrecruiters": smartrecruiters.parse_smartrecruiters_jobs,
                   "workable": workable.parse_workable_jobs}[platform](payload, tenant, company))
    # Only postings of this same company board.
    found = [candidate for candidate in found if recruitment_scope(candidate.url) == (platform, tenant)]
    return filter_and_rank_candidates(job=job, candidates=found)


__all__ = [
    "ADAPTERS",
    "ATS_DISCOVERY_CACHE",
    "ATS_REQUEST_TIMEOUT",
    "MAX_ATS_PAGES",
    "MAX_ATS_RESULTS",
    "OfficialJobCandidate",
    "discover_ats_candidates",
]
