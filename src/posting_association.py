"""Read-time association of independently scoped posting locators."""

from functools import lru_cache
import re
from urllib.parse import parse_qsl, urlsplit

from src.enrichment.ats.greenhouse import greenhouse_posting_scope
from src.enrichment.official_job_resolver import BOARD_READER_SITES, ats_type_for_url
from src.job_domains import is_third_party_url, posting_key_can_be_trusted
from src.verified_posting_identity import (
    JOB_ID_QUERY_PARAMETERS, breezy_posting_scope, hosted_tenant_posting_scope,
    is_shared_recruiting_platform, is_specific_job_posting_url, normalize_official_url,
    verified_key_metadata_is_trusted, verified_posting_key_from_url, workday_posting_scope,
)

_BOARD = r"[a-z0-9][a-z0-9_-]*"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# iCIMS only: the cosmetic title slug may carry percent-encoded characters ("data-%26-analytics").
# It never contributes to identity (host + numeric ID do). Control characters and a second
# encoding layer (%25) stay unscoped; encoded separators and dots are refused for every URL below.
_ICIMS_ESCAPE = r"%(?!25|7f|[01])[0-9a-f]{2}"
_ICIMS_SLUG = rf"(?:[a-z0-9]|{_ICIMS_ESCAPE})(?:[a-z0-9_.~-]|{_ICIMS_ESCAPE})*"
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
        match = re.fullmatch(rf"/jobs/(\d+)(?:/{_ICIMS_SLUG}){{0,3}}", path, re.I)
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
        if not provider or provider in BOARD_READER_SITES:
            # The sites recognised for J-08 keep their exact-link identity, as before.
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


def matched_posting_scope(status, url):
    """The specific scoped posting a MATCHED_UNVERIFIED observation fetched.

    That status is persisted only after the save guard validated this record's own
    match: a specific ATS posting, exact ATS-reported company, no geographic conflict
    and an accepted identity. The same specificity, tenant, region and third-party
    gates as a verified scope apply. It identifies the posting, never who owns the tenant.
    A non-ATS URL has no provider, tenant and requisition, so it never qualifies here,
    whatever a stored row claims.
    """
    url = str(url or "").strip()
    if status != "MATCHED_UNVERIFIED" or not url:
        return ""
    scope = scoped_posting_key(verified_posting_key_from_url(url), url)
    return "" if scope.startswith("url:") else scope


def posting_scope(verified, matched):
    """One record's scoped posting identity (P11): its own trusted verified scope, else
    its own validated matched scope.

    Records share a posting only when these are equal: same provider, tenant (including
    region) and posting ID. No verified observation is required, because posting identity
    and employer ownership are separate. Sharing never grants verification, ownership,
    an official link or activity checks. A matched scope is shared only while its
    observation's evidence agrees with the scope's other observations, and a withheld
    observation never rejoins it through its source posting (``excluded_observations``,
    applied by every graph builder).
    """
    return verified or matched or ""


def shared_matched_scope(job):
    """A matched record's scope only where the association graph shares it.

    Requires the graph's own ``sharing_scope`` for this record (absent when the
    source key is contested), so callers never re-derive sharing locally.
    """
    scope = matched_posting_scope(job.get("official_url_status"),
                                  job.get("resolved_candidate_url") or job.get("final_url"))
    return scope if scope and job.get("sharing_scope") == scope else ""


# P11 revision 3.1: the stored evidence of one observation, as read by every
# identity consumer (SQL graph, dispatch membership, candidate assessments).
EVIDENCE_FIELDS = ("company_name", "official_resolved_company", "location", "official_resolved_location")


def withheld_matched_observations(members):
    """Matched observations that must not share their scoped posting (P11 revision 3.1).

    ``members``: every non-contested observation of one scope, as dicts with
    ``record_key``, ``matched`` (True when the scope is only the record's own
    validated matched scope) and ``EVIDENCE_FIELDS``. Each matched observation
    passed the save guard against its OWN fetch; this checks the observations
    against EACH OTHER with the same employer and geographic safeguards.

    - Verified observations are the reference: a matched observation that
      contradicts one of them is withheld; matched observations that then still
      contradict each other are withheld too.
    - Without a verified observation there is no reference, so any contradiction
      between matched observations withholds every matched observation of the scope.

    Withheld observations keep their own source identity (card, status, assessment,
    completion and queue slot). Verified observations are never changed here.
    Agreement never creates a group; it only keeps one the scope already formed.
    """
    members = list(members)
    matched = [member for member in members if member["matched"]]
    if not matched or len(members) < 2:
        return set()
    postings = _fetched_locations(members)

    def conflict(left, right):
        return _observations_conflict(left, right, postings)

    anchors = [member for member in members if not member["matched"]]
    if not anchors:
        if any(conflict(left, right) for index, left in enumerate(matched) for right in matched[index + 1:]):
            return {member["record_key"] for member in matched}
        return set()
    withheld = {member["record_key"] for member in matched
                if any(conflict(member, anchor) for anchor in anchors)}
    remaining = [member for member in matched if member["record_key"] not in withheld]
    withheld |= {left["record_key"] for left in remaining
                 for right in remaining if left is not right and conflict(left, right)}
    return withheld


def excluded_observations(members):
    """``(withheld, isolated)`` record keys for one scope (P11 revisions 3.1 and 3.2).

    ``members``: every non-contested observation of the scope, as for
    ``withheld_matched_observations``, each with its ``source_key``; plus every
    unresolved repeat of their source postings (``repeat=True``): a record of the same
    source posting without a scope of its own, carrying only its alert evidence.

    - ``withheld``: ``withheld_matched_observations`` over the observations. Repeats
      never change it.
    - ``isolated``: records that must also leave their source posting's group. When a
      source posting still shares the scope through one of its observations, its
      withheld observations would otherwise rejoin the scope through that shared
      source posting (the revision 3.2 bridge). They become record-local, as a contested
      source posting's observations do. So do its repeats whose alert evidence
      contradicts an observation that shares the scope: the source posting is known to
      carry contradictory observations, so a repeat joins only the side it agrees with.

    When no observation of a source posting shares the scope, its withheld observations
    keep the source posting, so repeats of one native ID still share with each other.
    """
    members = list(members)
    observations = [member for member in members if not member.get("repeat")]
    if len(observations) < 2 or not any(member["matched"] for member in observations):
        return set(), set()
    withheld = withheld_matched_observations(observations)
    sharing = [member for member in observations if member["record_key"] not in withheld]
    shared_sources = {member["source_key"] for member in sharing}
    isolated = {member["record_key"] for member in observations
                if member["record_key"] in withheld and member["source_key"] in shared_sources}
    split = {member["source_key"] for member in observations if member["record_key"] in isolated}
    postings = _fetched_locations(sharing)
    isolated |= {member["record_key"] for member in members
                 if member.get("repeat") and member["source_key"] in split
                 and any(_observations_conflict(member, other, postings) for other in sharing)}
    return withheld, isolated


def _fetched_locations(members):
    return [member["official_resolved_location"] for member in members
            if str(member.get("official_resolved_location") or "").strip()]


def _observations_conflict(left, right, postings):
    return _employers_conflict(left, right) or _geography_conflicts(left, right, postings)


def _employers_conflict(left, right):
    """The ATS-reported employers differ, or the two observations share no employer name.

    Uses the existing comparison key (case, punctuation, legal suffixes and
    diacritics only); a registry alias accepted at save time stays on its own
    observation, so "Meta" alert + "Facebook" ATS agrees with a "Facebook" alert.
    """
    from src.enrichment.job_identity import employer_name_comparison_key as key
    left_ats, right_ats = key(left.get("official_resolved_company")), key(right.get("official_resolved_company"))
    if left_ats and right_ats and left_ats != right_ats:
        return True
    names = [{key(member.get(field)) for field in ("company_name", "official_resolved_company")} - {""}
             for member in (left, right)]
    return bool(names[0] and names[1] and not names[0] & names[1])


def _geography_conflicts(left, right, postings):
    """Two observations state geography that cannot describe one posting.

    Uses the existing location comparison (``stated_location_compatibility``):

    1. their fetched posting geographies are mismatches for each other;
    2. their alert geographies are mismatches for each other and no fetched posting
       geography of the scope covers both (a US-remote or multi-location requisition
       advertised under several cities is covered);
    3. one alert is a mismatch for the posting geography the OTHER observation fetched,
       unless its own fetch reported that same geography (its save guard already
       compared the two).

    Missing or unscoped geography ("Remote" with no country) is never a conflict.
    """
    from src.enrichment.job_identity import stated_location_compatibility as compare

    def text(value):
        return " ".join(str(value or "").split())

    def mismatch(original, posting):
        return compare(original, posting)[0] == "mismatch"

    def covers(original, posting):
        return compare(original, posting)[0] == "compatible"

    left_alert, left_posting = text(left.get("location")), text(left.get("official_resolved_location"))
    right_alert, right_posting = text(right.get("location")), text(right.get("official_resolved_location"))
    if left_posting and right_posting and mismatch(left_posting, right_posting) and mismatch(right_posting,
                                                                                              left_posting):
        return True
    if (left_alert and right_alert and mismatch(left_alert, right_alert) and mismatch(right_alert, left_alert)
            and not any(covers(left_alert, posting) and covers(right_alert, posting) for posting in postings)):
        return True
    return any(alert and other and own.casefold() != other.casefold() and mismatch(alert, other)
               for alert, own, other in ((left_alert, left_posting, right_posting),
                                         (right_alert, right_posting, left_posting)))


def historical_verified_scope(key, url):
    """Read a pre-P5 identity format only when recovering its original pointer."""
    if not key:
        return ""
    if key.startswith("workday:"):
        host = (urlsplit(url or "").hostname or "").casefold()
        return key + "|tenant:" + host if host else ""
    return key


# P16: measurement only. Raw records and posting identities are counted
# separately; nothing here merges records, reuses assessments or attests
# employer ownership. Company, title and location are never compared.
IDENTITY_VERIFIED = "verified_posting"
IDENTITY_MATCHED = "matched_posting"
IDENTITY_SOURCE = "source_posting"
IDENTITY_UNRESOLVED = "unresolved"


def measured_posting_identity(job):
    """(kind, key) for one record from the existing identity mechanisms.

    Verified and matched postings share the scoped posting-key namespace, so
    one ATS posting reached from several sources is one established identity.
    A source posting ID identifies a posting only within its own source.
    """
    scope = association_scope(job)
    if scope:
        return IDENTITY_VERIFIED, scope
    scope = matched_posting_scope(job.get("official_url_status"), job.get("resolved_candidate_url"))
    if scope:
        return IDENTITY_MATCHED, scope
    exact = str(job.get("exact_posting_key") or "")
    source, separator, locator = exact.partition("|")
    if separator and locator and not locator.startswith("record:") and "://" not in locator:
        return IDENTITY_SOURCE, exact
    return IDENTITY_UNRESOLVED, "record:" + str(job.get("record_key") or "")


def posting_identity_metrics(jobs):
    """Raw record counts next to distinct posting identities, by kind."""
    keys = {kind: set() for kind in (IDENTITY_VERIFIED, IDENTITY_MATCHED, IDENTITY_SOURCE,
                                     IDENTITY_UNRESOLVED)}
    records = dict.fromkeys(keys, 0)
    for job in jobs:
        kind, key = measured_posting_identity(job)
        keys[kind].add(key)
        records[kind] += 1
    established = keys[IDENTITY_VERIFIED] | keys[IDENTITY_MATCHED]
    return dict(
        raw_records=sum(records.values()),
        established_posting_identities=len(established),
        established_records=records[IDENTITY_VERIFIED] + records[IDENTITY_MATCHED],
        verified_posting_identities=len(keys[IDENTITY_VERIFIED]),
        matched_only_posting_identities=len(keys[IDENTITY_MATCHED] - keys[IDENTITY_VERIFIED]),
        source_posting_identities=len(keys[IDENTITY_SOURCE]),
        source_identity_records=records[IDENTITY_SOURCE],
        unresolved_records=records[IDENTITY_UNRESOLVED],
    )
