"""Thin ATS candidate discovery adapters for official job resolution."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace

import httpx

from src.enrichment.ats import (
    ashby,
    avature,
    greenhouse,
    icims,
    jazzhr,
    lever,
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


__all__ = [
    "ADAPTERS",
    "ATS_DISCOVERY_CACHE",
    "ATS_REQUEST_TIMEOUT",
    "MAX_ATS_PAGES",
    "MAX_ATS_RESULTS",
    "OfficialJobCandidate",
    "discover_ats_candidates",
]
