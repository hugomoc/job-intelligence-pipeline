"""Read/write boundary for Streamlit recommendation data.

The UI should not know table names or SQL details. This repository converts raw
DuckDB tables and dbt marts into dictionaries the Streamlit layer can render,
and it persists user-facing state such as applied/removed and AI eligibility.
"""

from __future__ import annotations

import json
import re
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from src.ai.job_eligibility import (
    ELIGIBILITY_PROMPT_VERSION,
    JobEligibilityDecision,
)
from src.ai.resume_matcher import MATCHER_PROMPT_VERSION
from src.database import fetch_rows, get_connection, initialize_database, kept, results_are_kept, table_exists
from src.description_quality import (
    MINIMUM_FULL_DESCRIPTION_WORDS,
    assess_description_quality,
)
from src.enrichment.retrieval_policy import protected_ziprecruiter_url
from src.job_admission import evaluate_job_admission, prepare_resume_admission_signals
from src.job_title_filter import (
    EXCLUDED_TITLE_SQL_REGEX, FILTERED_OUT, classify_scoring_title,
    classify_job_title,
)
from src.posting_association import (
    association_scope, matched_posting_scope, posting_association_scope, scoped_posting_key,
    shared_matched_scope, excluded_observations,
)
from src.residency_eligibility import INELIGIBLE, configured_residency, job_residency
from src.score_labels import current_label
from src.ui.job_visibility import (
    classify_job_review_bucket,
    filter_assessment_eligible_jobs,
    passes_source_trust_gate,
)
EXCLUDED_JOB_SOURCES: tuple[str, ...] = ()
EXCLUDED_JOB_SOURCES_SQL = ", ".join(
    f"'{source}'"
    for source in EXCLUDED_JOB_SOURCES
) or "'__no_excluded_sources__'"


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

EMBEDDED_DESTINATION_PARAMETERS = {
    "dest",
    "destination",
    "href",
    "link",
    "redirect",
    "redirect_uri",
    "redirect_url",
    "target",
    "u",
    "url",
}

REDIRECT_HOST_MARKERS = (
    "sendgrid.net",
    "sg3email.lensa.com",
)

REDIRECT_PATH_MARKERS = (
    "/ls/click",
    "/click",
    "/redirect",
)

JOB_ID_QUERY_PARAMETERS = {
    "gh_jid",
    "jid",
    "job_id",
    "jobid",
    "postingid",
    "requisitionid",
}

HIGH_PRIORITY_RECENT_DAYS = 7
MEDIUM_PRIORITY_RECENT_DAYS = 30
ENRICHMENT_WAITING_PRIORITY_CAP = 30
ENRICHMENT_WAITING_PRIORITY_STEP_DAYS = 3

AI_PRIORITY_BY_RECOMMENDATION = {
    "apply": "High",
    "review": "Medium",
    "skip": "Low",
}

DETERMINISTIC_PRIORITY_LABELS = {
    "strong": "High",
    "possible": "Medium",
    "low": "Low",
    "mismatch": "Mismatch",
}


@dataclass(frozen=True)
class PostingIdentity:
    identity: str
    confidence: str
    identity_type: str
    resolved_url: str
    is_redirect: bool


@dataclass(frozen=True)
class FitPriority:
    label: str
    source: str
    reason: str


@dataclass(frozen=True)
class EnrichmentPriority:
    score: int
    tier: str
    reason: str


def normalize_source_name(source: Any) -> str:
    """Normalize source names before building cross-run posting identity."""
    return normalize_duplicate_text(source)


def normalize_apply_url_for_identity(apply_url: Any) -> str:
    """Normalize a URL while preserving non-tracking query parameters."""
    if not apply_url:
        return ""

    raw_url = str(apply_url).strip()

    if not raw_url:
        return ""

    parsed = urlsplit(raw_url)
    scheme = parsed.scheme.casefold() or "https"
    hostname = (parsed.hostname or "").casefold()

    if parsed.port:
        netloc = f"{hostname}:{parsed.port}"
    else:
        netloc = hostname

    path = re.sub(r"/+", "/", parsed.path or "/")
    if path != "/":
        path = path.rstrip("/")

    kept_query_parameters = [
        (key, value)
        for key, value in parse_qsl(
            parsed.query,
            keep_blank_values=True,
        )
        if key.casefold() not in TRACKING_QUERY_PARAMETERS
        and not key.casefold().startswith("utm_")
    ]
    kept_query_parameters.sort(
        key=lambda item: (
            item[0].casefold(),
            item[1],
        )
    )

    query = urlencode(
        kept_query_parameters,
        doseq=True,
    )

    return urlunsplit(
        (
            scheme,
            netloc,
            path,
            query,
            "",
        )
    )


def is_redirect_or_tracking_url(apply_url: Any) -> bool:
    """Return true for click-tracking URLs that need a resolved destination."""
    if not apply_url:
        return False
    if protected_ziprecruiter_url(apply_url):
        return True

    parsed = urlsplit(str(apply_url).strip())
    hostname = (parsed.hostname or "").casefold()
    path = (parsed.path or "").casefold()

    if any(hostname.endswith(marker) for marker in REDIRECT_HOST_MARKERS):
        return True

    if any(marker in path for marker in REDIRECT_PATH_MARKERS):
        return True

    query_keys = {
        key.casefold()
        for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    }
    return bool(query_keys & EMBEDDED_DESTINATION_PARAMETERS)


def _decode_possible_url(value: str) -> str:
    decoded = value.strip()
    for _ in range(3):
        next_decoded = unquote(decoded).strip()
        if next_decoded == decoded:
            break
        decoded = next_decoded
    return decoded


def extract_embedded_destination_url(apply_url: Any) -> str:
    """Extract a real posting URL carried inside a redirect query parameter."""
    if not apply_url:
        return ""
    if protected_ziprecruiter_url(apply_url):
        return ""

    parsed = urlsplit(str(apply_url).strip())
    query_parameters = parse_qsl(parsed.query, keep_blank_values=True)

    for key, value in query_parameters:
        decoded_value = _decode_possible_url(value)
        if (
            key.casefold() in EMBEDDED_DESTINATION_PARAMETERS
            and decoded_value.startswith(("http://", "https://"))
        ):
            nested_destination = extract_embedded_destination_url(decoded_value)
            return nested_destination or decoded_value

    for _, value in query_parameters:
        decoded_value = _decode_possible_url(value)
        if decoded_value.startswith(("http://", "https://")):
            nested_destination = extract_embedded_destination_url(decoded_value)
            return nested_destination or decoded_value

    return ""


class SkipZipRecruiterRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if protected_ziprecruiter_url(newurl):
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def resolve_redirect_final_url(
    apply_url: Any,
    opener: Any = None,
    timeout_seconds: float = 5.0,
) -> str:
    """Resolve a click-tracking URL to its final destination when possible."""
    raw_url = str(apply_url or "").strip()

    if not raw_url or protected_ziprecruiter_url(raw_url) or not is_redirect_or_tracking_url(raw_url):
        return ""

    embedded_destination = extract_embedded_destination_url(raw_url)
    if embedded_destination:
        return "" if protected_ziprecruiter_url(embedded_destination) else embedded_destination

    request = Request(
        raw_url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 job-intelligence-pipeline link resolver"
            ),
        },
    )

    try:
        response = (opener or build_opener(SkipZipRecruiterRedirects())).open(
            request,
            timeout=timeout_seconds,
        )
        with response:
            final_url = str(response.geturl() or "").strip()
            return "" if protected_ziprecruiter_url(final_url) else final_url
    except (HTTPError, URLError, TimeoutError, OSError, ValueError):
        return ""


def _extract_job_id_from_path(pattern: str, normalized_url: str) -> str:
    match = re.search(pattern, normalized_url, flags=re.IGNORECASE)
    return match.group(1) if match else ""


def extract_posting_platform_identity(normalized_url: str) -> str:
    """Return a stable platform job id from known ATS/job-board URL shapes."""
    if not normalized_url:
        return ""

    parsed = urlsplit(normalized_url)
    hostname = (parsed.hostname or "").casefold()
    query = {
        key.casefold(): value
        for key, value in parse_qsl(parsed.query, keep_blank_values=True)
        if value
    }

    for key in JOB_ID_QUERY_PARAMETERS:
        if query.get(key):
            return f"{hostname}:{key}:{query[key]}"

    linkedin_job_id = _extract_job_id_from_path(
        r"/jobs/view/([0-9]+)",
        normalized_url,
    )
    if linkedin_job_id:
        return f"linkedin:{linkedin_job_id}"

    greenhouse_job_id = _extract_job_id_from_path(
        r"/jobs/([0-9]+)",
        normalized_url,
    )
    if "greenhouse.io" in hostname and greenhouse_job_id:
        return f"greenhouse:{greenhouse_job_id}"

    lever_job_id = _extract_job_id_from_path(
        r"/([^/?#]+)$",
        normalized_url,
    )
    if "lever.co" in hostname and lever_job_id:
        return f"lever:{lever_job_id}"

    ashby_job_id = _extract_job_id_from_path(
        r"/job/([^/?#]+)",
        normalized_url,
    )
    if "ashbyhq.com" in hostname and ashby_job_id:
        return f"ashby:{ashby_job_id}"

    return ""


# Sources whose links identify no job. A JobLookup link's ``uid`` is the alert account
# (the same on every job) and its page name is built from the title and city, so two
# employers can share one. Each record is its own posting: stored IDs and the link are
# never read for identity, for old and new records alike.
RECORD_ONLY_IDENTITY_SOURCES = frozenset({"joblookup"})


def build_posting_identity(
    source: Any,
    source_job_id: Any,
    apply_url: Any,
    record_key: Any,
    resolved_apply_url: Any = None,
) -> PostingIdentity:
    """Build the safest available identity for propagating user job status."""
    normalized_source = normalize_source_name(source)
    if normalized_source in RECORD_ONLY_IDENTITY_SOURCES:
        return PostingIdentity(
            identity=f"{normalized_source}|record:{record_key or ''}",
            confidence="low",
            identity_type="record_key",
            resolved_url="",
            is_redirect=False,
        )
    normalized_source_job_id = normalize_duplicate_text(source_job_id)

    if normalized_source_job_id:
        return PostingIdentity(
            identity=f"{normalized_source}|{normalized_source_job_id}",
            confidence="high",
            identity_type="source_job_id",
            resolved_url="",
            is_redirect=False,
        )

    raw_apply_url = str(apply_url or "").strip()
    record_identity = f"{normalized_source}|record:{record_key or ''}"
    redirect_url = is_redirect_or_tracking_url(raw_apply_url)
    destination_url = (
        str(resolved_apply_url or "").strip()
        or extract_embedded_destination_url(raw_apply_url)
    )

    if redirect_url and not destination_url:
        return PostingIdentity(
            identity=record_identity,
            confidence="low",
            identity_type="record_key",
            resolved_url="",
            is_redirect=True,
        )

    identity_url = destination_url or raw_apply_url
    normalized_url = normalize_apply_url_for_identity(identity_url)
    platform_identity = extract_posting_platform_identity(normalized_url)

    if platform_identity:
        return PostingIdentity(
            identity=f"{normalized_source}|{platform_identity}",
            confidence="high",
            identity_type="platform_job_id",
            resolved_url=normalized_url,
            is_redirect=redirect_url,
        )

    if normalized_url:
        return PostingIdentity(
            identity=f"{normalized_source}|{normalized_url}",
            confidence="medium" if not redirect_url else "high",
            identity_type="direct_url" if not redirect_url else "resolved_url",
            resolved_url=normalized_url,
            is_redirect=redirect_url,
        )

    return PostingIdentity(
        identity=record_identity,
        confidence="low",
        identity_type="record_key",
        resolved_url="",
        is_redirect=redirect_url,
    )


# Pure functions of one record's stored fields, asked for every record several times per page load.
# The arguments are the key, so a changed link or ID is always read again.
@lru_cache(maxsize=131072, typed=True)
def exact_posting_identity(
    source: Any,
    source_job_id: Any,
    apply_url: Any,
    record_key: Any,
) -> str:
    """Return the legacy canonical key for persisted compatibility."""
    try:
        return build_posting_identity(
            source=source,
            source_job_id=source_job_id,
            apply_url=apply_url,
            record_key=record_key,
        ).identity
    except (TypeError, ValueError):
        return f"{normalize_source_name(source)}|record:{record_key}"


def _source_posting_locator(url):
    """Recognize a specific source URL without borrowing the legacy bare-key parser."""
    from src.enrichment.official_job_resolver import KNOWN_ATS_DOMAINS, ats_type_for_url
    from src.verified_posting_identity import (
        is_shared_recruiting_platform, is_specific_job_posting_url, verified_posting_key_from_url,
    )

    parts = urlsplit(url)
    host = parts.hostname or ""
    if (parts.scheme not in ("http", "https") or not host
            or parts.username is not None or parts.password is not None
            or parts.port not in (None, 443 if parts.scheme == "https" else 80)
            or any(char.isspace() for char in url) or "\\" in url
            or "//" in parts.path or any(segment in (".", "..") for segment in parts.path.split("/"))
            or re.search(r"%2f|%5c|%2e", parts.path, re.I)):
        return ""
    if host == "awstrack.me" or host.endswith(".awstrack.me"):
        return ""
    from src.enrichment.official_job_resolver import BOARD_READER_SITES
    if ats_type_for_url(url) not in (None, *BOARD_READER_SITES):
        return scoped_posting_key(verified_posting_key_from_url(url), url)
    # The sites recognised for J-08 keep their exact-link identity here, as before.
    if is_shared_recruiting_platform(url) or any(
            domain in host for domain, kind in KNOWN_ATS_DOMAINS.items() if kind not in BOARD_READER_SITES):
        return ""

    path = parts.path.rstrip("/")
    if host == "linkedin.com" or host.endswith(".linkedin.com"):
        match = re.fullmatch(r"/(?:comm/)?jobs/view/([0-9]+)", path, re.I)
        return f"linkedin:{match[1]}" if match else ""

    if host == "glassdoor.com" or host.endswith(".glassdoor.com"):
        listing_ids = {value for name, value in parse_qsl(parts.query, keep_blank_values=True)
                       if name.casefold() == "joblistingid"}
        listing_path = path.casefold()
        if (len(listing_ids) == 1 and re.fullmatch(r"[0-9]+", next(iter(listing_ids)))
                and (listing_path in ("/jobs", "/partner/joblisting.htm")
                     or listing_path.startswith("/job-listing/"))):
            return normalize_apply_url_for_identity(url)
        return ""

    # Keep non-ATS locators as exact URLs. Equal numeric parameters on
    # different endpoints do not independently establish a posting alias.
    if path.casefold() in ("", "/careers", "/career", "/jobs", "/job", "/openings", "/careers/jobs"):
        return ""
    ids = {value.casefold() for name, value in parse_qsl(parts.query, keep_blank_values=True)
           if name.casefold() in JOB_ID_QUERY_PARAMETERS}
    if len(ids) > 1 or "" in ids or not is_specific_job_posting_url(url):
        return ""
    return normalize_apply_url_for_identity(url)


def _source_url_locations(url, *, depth=0):
    # Trackers can nest destinations. Retain all supplied URL evidence, and
    # treat a missing, conflicting, or over-nested destination as ambiguous.
    if depth == 5 or protected_ziprecruiter_url(url):
        return {""}
    query = parse_qsl(urlsplit(url).query, keep_blank_values=True)
    destinations = []
    for key, value in query:
        decoded = _decode_possible_url(value)
        if key.casefold() in EMBEDDED_DESTINATION_PARAMETERS or decoded.startswith(("http://", "https://")):
            destinations.append(decoded)
    if not destinations:
        return {""} if is_redirect_or_tracking_url(url) else {_source_posting_locator(url)}
    locations = set()
    locator = _source_posting_locator(url)
    if locator and not is_redirect_or_tracking_url(url.split('?', 1)[0]):
        locations.add(locator)
    for destination in destinations:
        if not destination.startswith(("http://", "https://")):
            return {""}
        locations.update(_source_url_locations(destination, depth=depth + 1))
        if len(locations) > 1 or "" in locations:
            return {""}
    return locations


@lru_cache(maxsize=131072, typed=True)
def association_source_identity(source, source_job_id, apply_url, record_key):
    """Use a native ID or a single supported specific locator within the source."""
    source = normalize_source_name(source)
    fallback = f"{source}|record:{record_key}"
    if source in RECORD_ONLY_IDENTITY_SOURCES:
        return fallback
    native_id = normalize_duplicate_text(source_job_id)
    if native_id:
        return f"{source}|{native_id}"
    try:
        locations = _source_url_locations(str(apply_url or "").strip())
        if len(locations) == 1:
            locator = next(iter(locations))
            if locator:
                return f"{source}|{locator}"
    except (TypeError, ValueError):
        pass
    return fallback


def _register_posting_associations(connection, *, has_attempts=True, materialize=False):
    """Use one scoped identity graph for SQL readers and status writes.

    As a view every query that names it builds the graph again. Loads that share one opened
    database build it once and give each connection its own temporary table.
    """
    if materialize or not results_are_kept():
        _create_posting_associations(connection, has_attempts=has_attempts, materialize=materialize)
        return
    created = []

    def read():
        _create_posting_associations(connection, has_attempts=has_attempts, materialize=True)
        created.append(True)
        return connection.execute("SELECT * FROM posting_associations").to_arrow_table()

    associations = kept(("posting associations", has_attempts), read)
    if created:
        return
    register_exact_posting_identity_function(connection)
    connection.register("kept_posting_associations", associations)
    connection.execute(
        "CREATE OR REPLACE TEMP TABLE posting_associations AS SELECT * FROM kept_posting_associations")
    connection.unregister("kept_posting_associations")


def _create_posting_associations(connection, *, has_attempts, materialize):
    register_exact_posting_identity_function(connection)
    scope = """NULLIF(posting_association_scope(e.verified_posting_key, e.official_job_url,
                   e.verified_posting_key_source, e.verified_posting_key_trust, e.official_url_status), '')"""
    matched = "NULLIF(posting_matched_scope(e.official_url_status, e.final_url), '')"
    # A SELECT, so read-only callers stay read-only (no DESCRIBE or PRAGMA).
    present = ({row[0] for row in connection.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'job_enrichment_attempts'"
    ).fetchall()} if has_attempts else set())
    resolved = {name: f"e.{name}" if name in present else "NULL::VARCHAR"
                for name in ("official_resolved_company", "official_resolved_location")}
    # P11 (posting_association.posting_scope): a record's own trusted verified scope,
    # else its own validated matched scope. Equal scopes are one posting, except that
    # a matched observation whose stored employer or geography contradicts another
    # observation of the scope is withheld from sharing it (revision 3.1,
    # posting_association.withheld_matched_observations). Contested source postings
    # are excluded first, exactly as before. A withheld observation whose source posting
    # still shares the scope through another observation, and a repeat of that source
    # posting contradicting the scope, become record-local like contested observations,
    # so they cannot rejoin through the shared source key (revision 3.2,
    # posting_association.excluded_observations).
    connection.execute("""
        CREATE OR REPLACE TEMP {relation} posting_associations AS
        WITH inputs AS MATERIALIZED (
            SELECT r.record_key,
                exact_posting_identity(r.source, r.source_job_id, r.apply_url, r.record_key) AS canonical_key,
                association_source_identity(r.source, r.source_job_id, r.apply_url, r.record_key) AS source_key,
                {scope} AS verified_scope,
                coalesce({scope}, {matched}) AS scoped_identity,
                r.company_name, {official_resolved_company} AS official_resolved_company,
                r.location, {official_resolved_location} AS official_resolved_location
            FROM raw_jobs r {attempts}
        ),
        contested AS (
            SELECT source_key FROM inputs
            WHERE scoped_identity IS NOT NULL
            GROUP BY source_key HAVING count(DISTINCT scoped_identity) > 1
        ),
        observations AS (
            SELECT scoped_identity, record_key, source_key, verified_scope IS NULL AS matched,
                   false AS repeat, company_name, official_resolved_company, location, official_resolved_location
            FROM inputs
            WHERE scoped_identity IS NOT NULL AND source_key NOT IN (SELECT source_key FROM contested)
        ),
        members AS (
            SELECT * FROM observations
            UNION ALL
            -- Unresolved repeats of a scoped source posting, with their alert evidence only.
            SELECT scope.scoped_identity, inputs.record_key, inputs.source_key, false, true,
                   inputs.company_name, NULL, inputs.location, NULL
            FROM inputs JOIN (SELECT DISTINCT source_key, scoped_identity FROM observations) scope USING(source_key)
            WHERE inputs.scoped_identity IS NULL
        ),
        evidence AS (
            SELECT from_json(posting_excluded_observations(to_json(list(struct_pack(
                       record_key := record_key, source_key := source_key, matched := matched, repeat := repeat,
                       company_name := company_name, official_resolved_company := official_resolved_company,
                       location := location, official_resolved_location := official_resolved_location)))),
                   '{{"withheld": ["VARCHAR"], "isolated": ["VARCHAR"]}}') AS excluded
            FROM members
            GROUP BY scoped_identity
            HAVING count(*) FILTER (WHERE NOT repeat) > 1 AND bool_or(matched)
        ),
        withheld AS (
            SELECT DISTINCT unnest(excluded.withheld) AS record_key FROM evidence
        ),
        isolated AS (
            SELECT DISTINCT unnest(excluded.isolated) AS record_key FROM evidence
        ),
        local AS (
            SELECT inputs.record_key, canonical_key, inputs.source_key,
                CASE WHEN contested.source_key IS NULL AND isolated.record_key IS NULL THEN inputs.source_key
                    ELSE 'record:' || inputs.record_key END AS local_key,
                CASE WHEN contested.source_key IS NULL AND withheld.record_key IS NULL
                    THEN scoped_identity END AS sharing_scope,
                contested.source_key IS NOT NULL AS conflicting_posting_identity
            FROM inputs LEFT JOIN contested USING(source_key) LEFT JOIN withheld USING(record_key)
                LEFT JOIN isolated USING(record_key)
        )
        SELECT *, count(DISTINCT local_key) OVER (PARTITION BY canonical_key) = 1 AS canonical_join_safe
        FROM local
    """.format(relation="TABLE" if materialize else "VIEW",
               scope=scope if has_attempts else "NULL::VARCHAR",
               matched=matched if has_attempts else "NULL::VARCHAR",
               attempts="LEFT JOIN job_enrichment_attempts e USING(record_key)" if has_attempts else "",
               **resolved))


def _excluded_observations_json(members_json):
    """SQL adapter for posting_association.excluded_observations (JSON in and out)."""
    import json
    withheld, isolated = excluded_observations(json.loads(members_json or "[]"))
    return json.dumps({"withheld": sorted(withheld), "isolated": sorted(isolated)})


def register_exact_posting_identity_function(connection) -> None:
    """Expose exact_posting_identity to DuckDB queries on this connection."""
    from src.job_domains import posting_key_can_be_trusted, is_third_party_url
    try:
        connection.create_function(
            "description_is_full_jd", description_has_quality_signals,
            [str], bool, null_handling="special",
        )
    except Exception:
        pass
    try:
        connection.create_function("posting_url_is_third_party", is_third_party_url,
            [str], bool, null_handling="special")
    except Exception:
        pass
    try:
        connection.create_function("posting_key_can_be_trusted", posting_key_can_be_trusted,
            [str], bool, null_handling="special")
    except Exception:
        pass
    for name, function, arguments in (
        ("posting_association_scope", posting_association_scope, [str] * 5),
        ("posting_matched_scope", matched_posting_scope, [str] * 2),
        ("posting_excluded_observations", _excluded_observations_json, [str]),
        ("association_source_identity", association_source_identity, [str] * 4),
    ):
        try:
            connection.create_function(name, function, arguments, str, null_handling="special")
        except Exception:
            # A caller can use several selectors on the same connection.
            pass
    try:
        connection.create_function(
            "exact_posting_identity",
            exact_posting_identity,
            [str, str, str, str],
            str,
            null_handling="special",
        )
    except Exception:
        # DuckDB raises if the function is already registered on a connection.
        pass


def parse_json_list(value: str | None) -> list[str]:
    if not value:
        return []

    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return []

    if not isinstance(parsed, list):
        return []

    return [str(item) for item in parsed]


def parse_requirement_matches(
    value: str | None,
) -> list[dict[str, str]]:
    if not value:
        return []

    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return []

    if not isinstance(parsed, list):
        return []

    allowed_matches = {"excellent", "strong", "partial", "gap"}
    rows: list[dict[str, str]] = []

    for item in parsed:
        if not isinstance(item, dict):
            continue

        requirement = str(item.get("job_requirement") or "").strip()
        background = str(item.get("candidate_background") or "").strip()
        match = str(item.get("match") or "").strip().casefold()

        if not requirement or not background or match not in allowed_matches:
            continue

        rows.append(
            {
                "job_requirement": requirement,
                "candidate_background": background,
                "match": match,
            }
        )

    return rows[:10]


@lru_cache(maxsize=65536)
def parse_email_datetime(value: str | None) -> datetime | None:
    if not value:
        return None

    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)

    return parsed.astimezone(timezone.utc)


def normalize_datetime(value: Any) -> datetime | None:
    """Return a timezone-aware datetime from email/discovery date values."""
    if value is None:
        return None

    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)

        return value.astimezone(timezone.utc)

    parsed = parse_email_datetime(str(value))

    if parsed is not None:
        return parsed

    try:
        iso_value = str(value).strip().replace("Z", "+00:00")
        parsed_iso = datetime.fromisoformat(iso_value)
    except ValueError:
        return None

    if parsed_iso.tzinfo is None:
        return parsed_iso.replace(tzinfo=timezone.utc)

    return parsed_iso.astimezone(timezone.utc)


def best_job_date(job: dict[str, Any]) -> datetime | None:
    """Use email date first, then discovered_at, for recency decisions."""
    for field_name in ("sent_at", "email_date", "discovered_at"):
        parsed = normalize_datetime(job.get(field_name))

        if parsed is not None:
            return parsed

    return None


def job_age_days(
    job: dict[str, Any],
    now: datetime | None = None,
) -> int | None:
    job_date = best_job_date(job)

    if job_date is None:
        return None

    current_time = now or datetime.now(timezone.utc)

    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)

    return max(
        0,
        (current_time.astimezone(timezone.utc) - job_date).days,
    )


def enrichment_waiting_days(
    job: dict[str, Any],
    now: datetime | None = None,
) -> int | None:
    """Estimate how long a still-incomplete job has waited for enrichment."""
    desc_state = description_state(job)

    if desc_state == "FULL_JD":
        return None

    reference_time = now or datetime.now(timezone.utc)

    if reference_time.tzinfo is None:
        reference_time = reference_time.replace(tzinfo=timezone.utc)

    last_attempted = normalize_datetime(
        job.get("previous_attempted_at")
        or job.get("enrichment_attempted_at")
        or job.get("official_url_resolved_at")
    )
    waiting_since = last_attempted or best_job_date(job)

    if waiting_since is None:
        return None

    return max(
        0,
        (
            reference_time.astimezone(timezone.utc)
            - waiting_since.astimezone(timezone.utc)
        ).days,
    )


def description_has_quality_signals(description: Any) -> bool:
    """Evaluate extracted text without URL, identity or search metadata."""
    return assess_description_quality(description).full_jd


def current_description_word_count(job: dict[str, Any]) -> int:
    word_count = job.get("raw_description_word_count")

    if word_count is None:
        word_count = job.get("description_word_count")

    try:
        return int(word_count or 0)
    except (TypeError, ValueError):
        return 0


def has_quality_description(job: dict[str, Any]) -> bool:
    if current_description_word_count(job) < MINIMUM_FULL_DESCRIPTION_WORDS:
        return False

    if job.get("description_quality_signals") is not None:
        return bool(job.get("description_quality_signals"))

    return description_has_quality_signals(job.get("description"))


def has_current_complete_ai_score(job: dict[str, Any]) -> bool:
    """Return true when a score can be treated as the current final answer."""
    if job.get("ai_score") is None:
        return False

    if job.get("candidate_assessment_id"):
        return True  # Completed candidate assessments do not expire on resume/JD/prompt edits.

    if job.get("ai_prompt_version") not in (None, MATCHER_PROMPT_VERSION):
        return False

    if bool(job.get("has_incomplete_description")):
        return False

    if job.get("description_complete") is False:
        return False

    if current_description_word_count(job) < MINIMUM_FULL_DESCRIPTION_WORDS:
        return False

    if job.get("description_state") not in (None, "FULL_JD"):
        return False

    scored_at = normalize_datetime(job.get("ai_scored_at"))
    description_updated_at = normalize_datetime(
        job.get("description_updated_at")
    )

    if scored_at and description_updated_at and scored_at < description_updated_at:
        return False

    return True


def derive_fit_priority(job: dict[str, Any]) -> FitPriority:
    """Derive the display priority without using it as a hidden filter."""
    if job.get("residency_status") == INELIGIBLE:
        return FitPriority("Mismatch", "Residency eligibility", job["residency_evidence"])
    if has_current_complete_ai_score(job):
        recommendation = str(job.get("recommendation") or "").casefold()
        label = AI_PRIORITY_BY_RECOMMENDATION.get(recommendation)

        if label:
            return FitPriority(
                label=label,
                source="AI assessment",
                reason=f"Current AI recommendation is {recommendation.upper()}.",
            )

    if job.get("critical_skill_gaps") and job.get("title_classification") != "FILTERED_OUT":
        return FitPriority(
            label="Low",
            source="Pre-screening",
            reason="Deterministic screening found critical skill or specialization gaps.",
        )

    if job.get("description_state") in {
        "NEEDS_ENRICHMENT",
        "PARTIAL_JD",
        "ENRICHMENT_REJECTED",
    }:
        if job.get("title_classification") == "STRONG_MATCH":
            return FitPriority(
                label="Medium",
                source="Needs enrichment",
                reason="Strong title match, but the JD is not complete enough for final AI priority.",
            )

        if job.get("title_classification") == "POSSIBLE_MATCH":
            return FitPriority(
                label="Low",
                source="Needs enrichment",
                reason="Possible title match, but the JD needs enrichment before final ranking.",
            )

    if job.get("title_classification") == "FILTERED_OUT":
        return FitPriority(
            label="Mismatch",
            source="Pre-screening",
            reason="Title classification is outside the target lane.",
        )

    if job.get("admission_decision") == "include":
        if job.get("role_family_match") == "strong":
            return FitPriority(
                label="High",
                source="Pre-screening",
                reason="Deterministic screening found a strong target role fit.",
            )

        return FitPriority(
            label="Medium",
            source="Pre-screening",
            reason="Deterministic screening found a possible fit.",
        )

    if job.get("role_family_match") in {"strong", "possible"}:
        return FitPriority(
            label="Low",
            source="Pre-screening",
            reason="Base title is relevant, but evidence of fit is limited.",
        )

    return FitPriority(
        label="Mismatch",
        source="Pre-screening",
        reason="No strong role-family fit was found.",
    )


def calculate_enrichment_priority(
    job: dict[str, Any],
    now: datetime | None = None,
) -> EnrichmentPriority:
    """Score enrichment candidates so scarce fetches go to useful jobs first."""
    score = 0
    reasons: list[str] = []
    status = str(job.get("application_status") or "new").casefold()
    title_classification = str(
        job.get("title_classification") or "POSSIBLE_MATCH"
    )
    desc_state = description_state(job)
    age = job_age_days(job, now=now)
    attempt_count = int(job.get("attempt_count") or 0)
    waiting_days = enrichment_waiting_days(job, now=now)

    if status == "new":
        score += 40
        reasons.append("new")
    elif status == "applied":
        score -= 35
        reasons.append("applied penalty")
    elif status == "removed":
        score -= 100
        reasons.append("removed penalty")

    if title_classification == "STRONG_MATCH":
        score += 30
        reasons.append("strong title")
    elif title_classification == "POSSIBLE_MATCH":
        score += 15
        reasons.append("possible title")
    elif title_classification == "FILTERED_OUT":
        score -= 100
        reasons.append("title mismatch penalty")

    if job.get("critical_skill_gaps"):
        score -= 35
        reasons.append("critical gap penalty")

    if job.get("admission_decision") == "exclude" and (
        desc_state == "FULL_JD"
        or title_classification == "FILTERED_OUT"
        or job.get("critical_skill_gaps")
    ):
        score -= 25
        reasons.append("pre-screen exclude penalty")

    if age is not None:
        if age <= HIGH_PRIORITY_RECENT_DAYS:
            score += 20
            reasons.append(f"recent <= {HIGH_PRIORITY_RECENT_DAYS}d")
        elif age <= MEDIUM_PRIORITY_RECENT_DAYS:
            score += 10
            reasons.append(f"recent <= {MEDIUM_PRIORITY_RECENT_DAYS}d")
        else:
            reasons.append(f"older than {MEDIUM_PRIORITY_RECENT_DAYS}d")

    if job.get("ai_score") is None:
        score += 10
        reasons.append("not AI scored")
    else:
        score -= 20
        reasons.append("already AI scored")

    if desc_state == "NEEDS_ENRICHMENT":
        score += 15
        reasons.append("no JD")
    elif desc_state == "PARTIAL_JD":
        score += 8
        reasons.append("partial JD")
    elif desc_state == "FULL_JD":
        score -= 20
        reasons.append("full JD")
    elif desc_state == "ENRICHMENT_REJECTED":
        score -= 40
        reasons.append("rejected enrichment")

    if (
        status == "new"
        and title_classification in {"STRONG_MATCH", "POSSIBLE_MATCH"}
        and desc_state in {
            "NEEDS_ENRICHMENT",
            "PARTIAL_JD",
            "ENRICHMENT_REJECTED",
        }
    ):
        if attempt_count <= 0:
            score += 20
            reasons.append("never attempted")
        else:
            attempt_penalty = min(20, attempt_count * 4)
            score -= attempt_penalty
            reasons.append(f"attempt penalty -{attempt_penalty}")

        if waiting_days is not None:
            waiting_bonus = min(
                ENRICHMENT_WAITING_PRIORITY_CAP,
                (
                    waiting_days
                    // ENRICHMENT_WAITING_PRIORITY_STEP_DAYS
                )
                * 5,
            )

            if waiting_bonus:
                score += waiting_bonus
                reasons.append(
                    f"waiting {waiting_days}d +{waiting_bonus}"
                )

    rule_score = job.get("rule_score") or job.get("match_score") or 0

    try:
        rule_points = min(10, max(0, int(rule_score) // 10))
    except (TypeError, ValueError):
        rule_points = 0

    if rule_points:
        score += rule_points
        reasons.append(f"rule +{rule_points}")

    if status == "new" and title_classification == "STRONG_MATCH":
        tier = "Tier 1" if age is None or age <= HIGH_PRIORITY_RECENT_DAYS else "Tier 3"
    elif status == "new" and title_classification == "POSSIBLE_MATCH":
        tier = "Tier 2" if age is None or age <= HIGH_PRIORITY_RECENT_DAYS else "Tier 4"
    else:
        tier = "Lowest priority"

    return EnrichmentPriority(
        score=score,
        tier=tier,
        reason=", ".join(reasons) or "No priority signals",
    )


def normalize_duplicate_text(value: Any) -> str:
    """Normalize display fields for conservative UI duplicate collapsing."""
    if value is None:
        return ""

    normalized = str(value).casefold()
    normalized = re.sub(
        r"[^a-z0-9]+",
        " ",
        normalized,
    )

    return re.sub(
        r"\s+",
        " ",
        normalized,
    ).strip()


def verified_identity_scope(key: str | None, official_url: str | None) -> str:
    """Derive a specific, scoped locator without altering persisted posting keys."""
    return scoped_posting_key(key, official_url)


def trusted_display_posting_key(job: dict[str, Any]) -> str | None:
    if job.get("conflicting_posting_identity"):
        return None
    # P11: a matched copy shares its posting's card only where the association
    # graph shares its scope (job["sharing_scope"]).
    return association_scope(job) or shared_matched_scope(job) or None


def _display_exact_key(job):
    return (job.get("posting_status_key") or job.get("exact_posting_key")
            or association_source_identity(job.get("source"), job.get("source_job_id"),
                                           job.get("apply_url"), job.get("record_key")))


def _conflicting_status_action(job: dict[str, Any]) -> bool:
    return bool(job.get("application_status_conflict")
                and job.get("application_status_record_key") == job["record_key"])


def ui_duplicate_key(job: dict[str, Any]) -> tuple[str, ...]:
    """Keep disputed actions independently accessible within an exact posting."""
    if _conflicting_status_action(job):
        return ("status_action", job["record_key"])
    if job.get("application_status_conflict"):
        return ("disputed_posting", job["application_status_group"])
    if job.get("job_card"):
        return ("job", job["job_card"])
    verified_key = trusted_display_posting_key(job)
    if verified_key:
        return ("verified_posting", verified_key)
    return ("exact_posting", _display_exact_key(job))


def initialize_job_eligibility_table() -> None:
    initialize_database()

    with get_connection() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS resume_job_eligibility (
                resume_hash VARCHAR NOT NULL,
                canonical_job_key VARCHAR NOT NULL,
                record_key VARCHAR NOT NULL,
                decision VARCHAR NOT NULL,
                confidence VARCHAR NOT NULL,
                reason VARCHAR NOT NULL,
                matched_resume_signals VARCHAR,
                missing_or_mismatched_signals VARCHAR,
                model_name VARCHAR NOT NULL,
                prompt_version VARCHAR NOT NULL,
                screened_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (
                    resume_hash,
                    canonical_job_key,
                    prompt_version
                )
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS job_enrichment_attempts (
                record_key VARCHAR PRIMARY KEY,
                source VARCHAR NOT NULL,
                requested_url VARCHAR NOT NULL,
                final_url VARCHAR,
                status VARCHAR NOT NULL,
                http_status INTEGER,
                extraction_method VARCHAR,
                description_word_count INTEGER NOT NULL,
                error_message VARCHAR,
                attempt_count INTEGER NOT NULL DEFAULT 1,
                last_attempted_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS resume_job_scores (
                resume_hash VARCHAR NOT NULL,
                record_key VARCHAR NOT NULL,
                overall_score INTEGER NOT NULL,
                recommendation VARCHAR NOT NULL,
                title_fit INTEGER NOT NULL,
                skills_fit INTEGER NOT NULL,
                experience_fit INTEGER NOT NULL,
                seniority_fit INTEGER NOT NULL,
                industry_fit INTEGER NOT NULL,
                location_fit INTEGER NOT NULL,
                confidence VARCHAR NOT NULL,
                requirement_matches VARCHAR,
                matching_strengths VARCHAR,
                hard_requirements_missing VARCHAR,
                preferred_qualifications_missing VARCHAR,
                risk_factors VARCHAR,
                summary VARCHAR,
                description_word_count INTEGER NOT NULL,
                description_complete BOOLEAN NOT NULL,
                model_name VARCHAR NOT NULL,
                prompt_version VARCHAR DEFAULT 'v1',
                scored_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (resume_hash, record_key)
            )
            """
        )

        for statement in (
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS overall_score INTEGER
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS recommendation VARCHAR
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS title_fit INTEGER
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS skills_fit INTEGER
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS experience_fit INTEGER
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS seniority_fit INTEGER
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS industry_fit INTEGER
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS location_fit INTEGER
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS confidence VARCHAR
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS requirement_matches VARCHAR
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS matching_strengths VARCHAR
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS hard_requirements_missing VARCHAR
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS preferred_qualifications_missing VARCHAR
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS risk_factors VARCHAR
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS summary VARCHAR
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS description_word_count INTEGER
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS description_complete BOOLEAN
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS model_name VARCHAR
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS prompt_version VARCHAR
            DEFAULT 'v1'
            """,
            """
            ALTER TABLE resume_job_scores
            ADD COLUMN IF NOT EXISTS scored_at TIMESTAMPTZ
            DEFAULT CURRENT_TIMESTAMP
            """,
        ):
            connection.execute(statement)

        for statement in (
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS resolved_candidate_title VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS resolved_candidate_company VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS resolved_candidate_location VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS identity_confidence DOUBLE
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS title_similarity DOUBLE
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS company_similarity DOUBLE
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS identity_validation_reason VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_job_url VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_url_status VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_url_source VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_url_resolved_at TIMESTAMPTZ
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_url_confidence DOUBLE
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_url_validation_reason VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_resolved_title VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_resolved_company VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS official_resolved_location VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS verified_posting_key VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS verified_posting_key_source VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS verified_posting_key_verified_at TIMESTAMPTZ
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS verified_posting_key_confidence DOUBLE
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS verified_posting_key_trust VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS description_hash VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS description_source VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS posting_status VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS matched_prior_record_key VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS matched_prior_source VARCHAR
            """,
            """
            ALTER TABLE job_enrichment_attempts
            ADD COLUMN IF NOT EXISTS reused_description BOOLEAN
            """,
        ):
            connection.execute(statement)


def load_latest_cached_resume_hash(*, snapshot=None) -> str | None:
    """Return the newest cached resume profile for display-only fallbacks."""
    if snapshot is None:
        initialize_database()
    with (nullcontext(snapshot) if snapshot is not None else get_connection()) as connection:
        if snapshot is None:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS resume_profiles (
                    resume_hash VARCHAR PRIMARY KEY,
                    filename VARCHAR NOT NULL,
                    model_name VARCHAR NOT NULL,
                    profile_json VARCHAR NOT NULL,
                    created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
                )
                """
            )
        result = connection.execute(
            """
            SELECT resume_hash
            FROM resume_profiles
            ORDER BY created_at DESC NULLS LAST
            LIMIT 1
            """
        ).fetchone()

    if not result:
        return None

    return str(result[0])


def resolve_display_resume_hash(
    resume_hash: str | None, *, snapshot=None,
) -> str:
    """Use the active resume when present, otherwise the latest cached one."""
    if resume_hash:
        return resume_hash

    from src.candidate_assessments import tables_exist, CandidateIdentityError
    with (nullcontext(snapshot) if snapshot is not None else get_connection()) as connection:
        if tables_exist(connection):
            candidates = connection.execute('SELECT active_resume_hash FROM candidates ORDER BY created_at,candidate_id').fetchall()
            if len(candidates) == 1:
                return candidates[0][0] or ''
            if len(candidates) > 1:
                raise CandidateIdentityError('Select a candidate before loading saved jobs')
    return load_latest_cached_resume_hash(snapshot=snapshot) or ""


def load_resume_profile_payload(
    resume_hash: str | None, *, snapshot=None,
) -> dict[str, Any] | None:
    """Load the cached profile JSON used by the deterministic admission gate."""
    if not resume_hash:
        return None

    if snapshot is None:
        initialize_database()

    with (nullcontext(snapshot) if snapshot is not None else get_connection()) as connection:
        if not table_exists(connection, "resume_profiles"):
            return None

        result = connection.execute(
            """
            SELECT profile_json
            FROM resume_profiles
            WHERE resume_hash = ?
            ORDER BY created_at DESC NULLS LAST
            LIMIT 1
            """,
            [resume_hash],
        ).fetchone()

    if not result:
        return None

    try:
        profile = json.loads(result[0])
    except json.JSONDecodeError:
        return None

    return profile if isinstance(profile, dict) else None


def description_state(job: dict[str, Any]) -> str:
    """Classify JD quality independently from resume-fit evaluation."""
    from src.description_attachment import enrichment_rejection_applies

    # Option B: an active, hash-matching user paste is judged on its own text;
    # the historical rejection itself stays recorded.
    if enrichment_rejection_applies(job):
        return "ENRICHMENT_REJECTED"

    if job.get("description_withheld") and not job.get("manual_description_active"):
        # Read from a link that may open a different job, and it does not name this company.
        return "NEEDS_ENRICHMENT"

    words = current_description_word_count(job)

    if words >= MINIMUM_FULL_DESCRIPTION_WORDS and has_quality_description(job):
        return "FULL_JD"

    if words > 0:
        return "PARTIAL_JD"

    return "NEEDS_ENRICHMENT"


def apply_admission_gate(
    jobs: list[dict[str, Any]],
    resume_hash: str | None,
    preserve_statuses: tuple[str, ...] = (),
    include_low_priority: bool = True,
    keep_filtered_out: bool = False,
    preserve_conflicting_actions: bool = False,
    keep_title_gaps: bool = False,
    snapshot=None,
) -> list[dict[str, Any]]:
    """Attach resume-aware fit metadata and remove hard mismatches.

    ``include_low_priority`` keeps soft/uncertain target-lane jobs visible. A title that asks for
    something the resume does not show (Databricks, Power BI, Principal) is kept only with
    ``keep_title_gaps``: the Jobs page shows such a job in Low fit as SKIP. The description queue and,
    since December 29, 2026 (user decision), the scoring queue leave it out.
    """
    resume_profile = load_resume_profile_payload(resume_hash, snapshot=snapshot)

    if resume_profile is None:
        for job in jobs:
            job["description_state"] = description_state(job)
        return jobs

    # The profile never changes across jobs in this admission pass. Avoid
    # repeatedly normalizing it and calculating resume-only scope signals.
    prepared_resume = prepare_resume_admission_signals(resume_profile)
    admitted_jobs: list[dict[str, Any]] = []
    preserved_statuses = set(preserve_statuses) | {"applied", "removed"}

    for job in jobs:
        job["description_state"] = description_state(job)
        evaluation = evaluate_job_admission(
            job=job,
            resume_profile=resume_profile,
            prepared_resume=prepared_resume,
        )

        job["admission_decision"] = evaluation.admission_decision
        job["admission_reason"] = evaluation.admission_reason
        job["role_family_match"] = evaluation.role_family_match
        job["specialization_match"] = evaluation.specialization_match
        job["required_skill_match"] = evaluation.required_skill_match
        job["responsibility_match"] = evaluation.responsibility_match
        job["seniority_match"] = evaluation.seniority_match
        job["job_seniority_level"] = evaluation.job_seniority_level
        job["critical_skill_gaps"] = evaluation.critical_skill_gaps
        job["matched_resume_signals"] = evaluation.matched_resume_signals
        title_classification = (
            job.get("title_classification")
            or classify_job_title(job.get("title")).category
        )

        is_preserved_status = job.get("application_status") in preserved_statuses
        is_filtered_title = title_classification == "FILTERED_OUT"
        has_critical_gaps = bool(evaluation.critical_skill_gaps) and not keep_title_gaps
        is_hard_exclusion = has_critical_gaps or (
            is_filtered_title
            and not keep_filtered_out
        )
        is_soft_low_priority = (
            include_low_priority
            and not is_hard_exclusion
            and evaluation.admission_decision == "exclude"
        )

        if (
            is_preserved_status
            or (preserve_conflicting_actions and _conflicting_status_action(job))
            or bool(job.get("candidate_assessment_id"))
            or evaluation.admission_decision == "include"
            or is_soft_low_priority
        ):
            admitted_jobs.append(job)

    return admitted_jobs


def _eligibility_storage_key(record_key, local_key):
    # A tagged, record-anchored key fits the existing primary key without
    # colliding with historical source|locator keys or another record's decision.
    return f"('eligibility:' || sha256({record_key}) || ':' || sha256({local_key}))"


def _register_posting_groups(connection, *, jobs=True):
    """P5 status groups (exact source posting or shared scope) over posting_associations.

    ``exact_group`` has the same definition as
    effective_application_status.application_status_group. With stored job groups, a job's
    copies are one ``posting_group``, so each job is screened and scored once.
    ``posting_group_details.shares_screening``: this copy's decision may also serve the
    job's other postings.
    """
    from src import job_groups
    exact = """
        SELECT record_key,
               coalesce('scoped:' || max(sharing_scope) OVER (PARTITION BY local_key),
                        'exact:' || local_key) AS exact_group
        FROM posting_associations
    """
    if jobs and job_groups.active(connection):
        connection.execute(f"""
            CREATE OR REPLACE TEMP VIEW posting_group_details AS
            SELECT p.record_key, coalesce('job:' || g.job_group, p.exact_group) AS posting_group, p.exact_group,
                   coalesce(g.has_description AND NOT g.link_unproven, false) AS shares_screening
            FROM ({exact}) p LEFT JOIN job_groups g USING(record_key)
        """)
    else:
        connection.execute(f"""
            CREATE OR REPLACE TEMP VIEW posting_group_details AS
            SELECT record_key, exact_group AS posting_group, exact_group,
                   false AS shares_screening FROM ({exact})
        """)
    connection.execute("""
        CREATE OR REPLACE TEMP VIEW posting_groups AS SELECT record_key, posting_group FROM posting_group_details
    """)


def _register_eligibility_associations(connection):
    """Project original decisions and share only through a current P5 group.

    P11: a decision saved for its own identity applies to every member of the same
    confirmed posting group (exact source posting or shared scope), for the same
    resume and screening prompt. Uncertain or contested observations stay isolated.
    """
    _register_posting_groups(connection)
    scoped_storage_key = _eligibility_storage_key("decision.record_key", "original.local_key")
    connection.execute(f"""
        CREATE OR REPLACE TEMP VIEW posting_eligibility AS
        WITH decisions AS (
            SELECT decision.*, groups.posting_group, groups.exact_group, groups.shares_screening,
                   (decision.canonical_job_key = original.canonical_key
                    OR decision.canonical_job_key = {scoped_storage_key}) AS shareable
            FROM resume_job_eligibility decision
            JOIN posting_associations original USING(record_key)
            JOIN posting_group_details groups USING(record_key)
        ), applicable AS (
            SELECT record_key, resume_hash, prompt_version, decision, screened_at,
                   canonical_job_key, true AS own
            FROM decisions
            UNION ALL
            SELECT target.record_key, d.resume_hash, d.prompt_version, d.decision,
                   d.screened_at, d.canonical_job_key, false AS own
            FROM decisions d
            JOIN posting_group_details target USING(posting_group)
            WHERE d.shareable AND target.record_key <> d.record_key
              -- Another posting of the same job shares only a decision made on a description.
              AND (target.exact_group = d.exact_group OR d.shares_screening)
        )
        SELECT record_key, resume_hash, prompt_version, decision
        FROM applicable
        QUALIFY row_number() OVER (
            PARTITION BY record_key, resume_hash, prompt_version
            ORDER BY own DESC, screened_at DESC NULLS LAST, canonical_job_key
        ) = 1
    """)


def save_job_eligibility_decision(
    decision: JobEligibilityDecision,
) -> None:
    initialize_job_eligibility_table()

    analysis = decision.analysis
    screened_at = datetime.now(timezone.utc)

    with get_connection() as connection:
        _register_posting_associations(connection)
        storage_key = _eligibility_storage_key("target.record_key", "target.screened_scope")
        connection.execute(
            f"""
            INSERT INTO resume_job_eligibility (
                resume_hash,
                canonical_job_key,
                record_key,
                decision,
                confidence,
                reason,
                matched_resume_signals,
                missing_or_mismatched_signals,
                model_name,
                prompt_version,
                screened_at
            )
            WITH target AS (
                SELECT input.record_key,
                    CASE
                        WHEN p.local_key = input.exact_key THEN p.local_key
                        WHEN input.exact_key IS NULL
                            AND p.local_key = p.canonical_key
                            AND p.canonical_key = input.legacy_key THEN p.local_key
                        ELSE 'record:' || input.record_key
                    END AS screened_scope
                FROM (VALUES (?, ?, ?)) AS input(record_key, exact_key, legacy_key)
                LEFT JOIN posting_associations p USING(record_key)
            )
            SELECT ?, {storage_key}, target.record_key, ?, ?, ?, ?, ?, ?, ?, ?
            FROM target
            ON CONFLICT (
                resume_hash,
                canonical_job_key,
                prompt_version
            ) DO UPDATE SET
                decision = excluded.decision,
                confidence = excluded.confidence,
                reason = excluded.reason,
                matched_resume_signals = excluded.matched_resume_signals,
                missing_or_mismatched_signals = excluded.missing_or_mismatched_signals,
                model_name = excluded.model_name,
                screened_at = excluded.screened_at
            """,
            [
                decision.record_key,
                decision.exact_posting_key,
                decision.canonical_job_key,
                decision.resume_hash,
                analysis.decision,
                analysis.confidence,
                analysis.reason,
                json.dumps(
                    analysis.matched_resume_signals,
                    ensure_ascii=False,
                ),
                json.dumps(
                    analysis.missing_or_mismatched_signals,
                    ensure_ascii=False,
                ),
                decision.model_name,
                decision.prompt_version,
                screened_at,
            ],
        )


def _pending_paid_search_by_posting(connection) -> dict:
    """Read-only; an absent table (older database or snapshot) means none pending."""
    if not table_exists(connection, "pending_paid_search"):
        return {}
    rows = connection.execute(
        """SELECT p.local_key, min(pending.pending_since), max(pending.last_deferred_at)
           FROM pending_paid_search pending JOIN posting_associations p USING(record_key)
           GROUP BY p.local_key""").fetchall()
    return {row[0]: (row[1], row[2]) for row in rows}


def _gated_alert_urls(connection) -> dict[str, str]:
    """Alert URLs observed opening a protected page, by normalized URL (R-01, read-only).

    A card can pair one alert's URL with another alert's attempt, so the evidence
    is looked up by the URL itself, never assumed from the displayed attempt. A
    row that observed nothing about the alert never cancels another row's gate.
    """
    from src.enrichment.retrieval_policy import gated_url_key, observed_alert_gate
    fields = ("apply_url", "previous_status", "previous_error_message", "official_url_status")
    rows = connection.execute(
        """SELECT raw_jobs.apply_url, attempts.status, attempts.error_message, attempts.official_url_status
           FROM job_enrichment_attempts AS attempts JOIN raw_jobs USING (record_key)
           WHERE attempts.status = 'policy_skipped'
              OR attempts.error_message LIKE '%Original alert leads to a protected page%'""").fetchall()
    observed = ((row[0], observed_alert_gate(dict(zip(fields, row)))) for row in rows)
    return {gated_url_key(url): kind for url, kind in observed if url and kind}


# Which job a stored posting belongs to (src/job_groups.py), for display only.
JOB_COPY_FIELDS = ("job_group", "job_card", "job_latest_alert_at", "job_archived", "job_applied_at", "job_applied_source",
                   "link_unproven", "description_withheld")


def _admitted_by_description(jobs, admitted):
    """A job's full description decides its admission: a copy without one never bypasses it."""
    described, passing = set(), set()
    admitted_keys = {job["record_key"] for job in admitted}
    for job in jobs:
        if job.get("job_card") and job.get("description_state") == "FULL_JD":
            described.add(job["job_card"])
            if job["record_key"] in admitted_keys:
                passing.add(job["job_card"])
    return [job for job in admitted if job.get("job_card") not in described - passing
            or job.get("application_status") in ("applied", "removed")]


# The Jobs page's row for a posting that was stored more than once, and the attempt shown with it.
# ``job_locations`` reads the same rows, so the page and the queues never disagree about a job.
ONE_ROW_PER_POSTING = """QUALIFY ROW_NUMBER() OVER (
                    PARTITION BY posting_status_key,
                        CASE WHEN application_status_conflict
                                  AND application_status_record_key = record_key
                             THEN record_key END
                    ORDER BY
                        CASE
                            WHEN description IS NOT NULL
                             AND TRIM(description) <> ''
                            THEN 1
                            ELSE 0
                        END DESC,
                        description_updated_at DESC NULLS LAST,
                        discovered_at DESC NULLS LAST,
                        record_key
                ) = 1"""
BEST_ATTEMPT_FIRST = """case when attempts.status = 'enriched' then 1 else 0 end desc,
                            attempts.last_attempted_at desc nulls last,
                            attempts.record_key"""


def load_all_jobs(
    resume_hash: str | None = None,
    for_session_snapshot: bool = False,
    *, snapshot=None, evaluation=None,
) -> list[dict[str, Any]]:
    """Load reviewable UI jobs for one resume with fit/status metadata."""
    from src import job_groups
    if snapshot is None:
        initialize_job_eligibility_table()
        job_groups.refresh()
        selected_resume_hash = resolve_display_resume_hash(resume_hash)
    else:
        selected_resume_hash = resume_hash

    with (nullcontext(snapshot) if snapshot is not None else get_connection()) as connection:
        _register_posting_associations(connection, materialize=snapshot is not None)
        _register_effective_application_status(connection)
        # P11 rows stay one per source posting; these fields say which job each belongs to.
        job_fields = JOB_COPY_FIELDS if job_groups.active(connection) else ()
        columns, rows = fetch_rows(
            connection,
            """
            WITH raw_jobs_with_identity AS (
                SELECT
                    raw_jobs.*,
                    coalesce(nullif(job_fingerprint, ''), raw_jobs.record_key) AS duplicate_fingerprint,
                    posting_associations.local_key AS exact_posting_key,
                    canonical_key AS canonical_job_key,
                    {row_key} AS posting_status_key,
                    sharing_scope,
                    conflicting_posting_identity,
                    canonical_join_safe,
                    application.application_status,
                    application.application_status_scope,
                    application.application_status_source,
                    application.application_status_record_key,
                    application.application_status_updated_at,
                    application.application_status_conflict,
                    {application_job_fields}
                    application.application_status_group
                FROM raw_jobs JOIN posting_associations USING(record_key)
                JOIN effective_application_status application USING(record_key)
            ),

            jobs AS (
                SELECT *, min(discovered_at) OVER (PARTITION BY posting_status_key)
                    AS first_discovered_at
                FROM raw_jobs_with_identity
                {one_row_per_posting}
            ),

            best_matches AS (
                SELECT
                    matched_jobs.posting_status_key,
                    search_title,
                    match_score,
                    row_number() over (
                        partition by matched_jobs.posting_status_key
                        order by
                            is_recommended desc,
                            needs_review desc,
                            match_score desc,
                            title_score desc,
                            search_id
                    ) as match_rank
                FROM job_matches
                INNER JOIN raw_jobs_with_identity AS matched_jobs
                    ON job_matches.record_key =
                       matched_jobs.record_key
            ),

            enrichment_attempts AS (
                SELECT
                    enriched_jobs.posting_status_key,
                    enriched_jobs.sharing_scope,
                    status AS enrichment_status,
                    http_status AS enrichment_http_status,
                    error_message AS enrichment_error_message,
                    attempt_count AS enrichment_attempt_count,
                    final_url AS resolved_candidate_url,
                    resolved_candidate_title,
                    resolved_candidate_company,
                    resolved_candidate_location,
                    identity_confidence,
                    identity_validation_reason,
                    official_job_url,
                    official_url_status,
                    official_url_source,
                    official_url_resolved_at,
                    official_url_confidence,
                    official_url_validation_reason,
                    official_resolved_title,
                    official_resolved_company,
                    official_resolved_location,
                    verified_posting_key,
                    verified_posting_key_source,
                    verified_posting_key_verified_at,
                    verified_posting_key_confidence,
                    verified_posting_key_trust,
                    description_hash,
                    description_source,
                    posting_status,
                    matched_prior_record_key,
                    matched_prior_source,
                    reused_description,
                    last_attempted_at AS enrichment_attempted_at,
                    row_number() over (
                        partition by enriched_jobs.posting_status_key
                        order by {best_attempt_first}
                    ) as enrichment_rank
                FROM job_enrichment_attempts
                    AS attempts
                INNER JOIN raw_jobs_with_identity
                    AS enriched_jobs
                    ON attempts.record_key =
                       enriched_jobs.record_key
            ),

            exact_scores AS (
                SELECT
                    current_jobs.posting_status_key,
                    scores.overall_score AS ai_score,
                    scores.recommendation,
                    scores.confidence,
                    scores.title_fit,
                    scores.skills_fit,
                    scores.experience_fit,
                    scores.seniority_fit,
                    scores.industry_fit,
                    scores.location_fit,
                    scores.requirement_matches,
                    scores.matching_strengths,
                    scores.hard_requirements_missing,
                    scores.preferred_qualifications_missing,
                    scores.risk_factors,
                    scores.summary,
                    scores.description_word_count,
                    scores.description_complete,
                    false AS has_incomplete_description,
                    scores.prompt_version AS ai_prompt_version,
                    scores.scored_at AS ai_scored_at,
                    ROW_NUMBER() OVER (
                        PARTITION BY current_jobs.posting_status_key
                        ORDER BY scores.scored_at DESC NULLS LAST,
                                 scores.record_key,
                                 scores.model_name
                    ) AS score_rank
                FROM resume_job_scores AS scores
                INNER JOIN raw_jobs_with_identity AS scored_jobs
                    ON scores.record_key = scored_jobs.record_key
                INNER JOIN jobs AS current_jobs
                    ON scored_jobs.posting_status_key =
                       current_jobs.posting_status_key
                WHERE scores.resume_hash = ?
                  AND coalesce(scores.prompt_version, 'v1') = ?
                  AND scores.description_complete = true
                  AND scores.description_word_count >= 80
                  AND description_is_full_jd(scored_jobs.description)
                  AND description_is_full_jd(current_jobs.description)
                  AND scores.scored_at >= coalesce(
                      current_jobs.description_updated_at,
                      TIMESTAMPTZ '1970-01-01 00:00:00+00'
                  )
            )

            SELECT
                jobs.record_key,
                jobs.exact_posting_key,
                jobs.canonical_job_key,
                jobs.posting_status_key,
                jobs.conflicting_posting_identity,
                jobs.duplicate_fingerprint,
                jobs.title,
                jobs.company_name,
                jobs.location,
                jobs.salary_text,
                jobs.source,
                jobs.apply_url,
                jobs.posted_age_text,
                jobs.email_date,
                jobs.discovered_at,
                jobs.first_discovered_at,
                jobs.description_updated_at,
                jobs.description AS residency_description,
                CASE
                    WHEN jobs.description IS NOT NULL
                     AND TRIM(jobs.description) <> ''
                    THEN array_length(
                        regexp_split_to_array(
                            TRIM(jobs.description),
                            '\\s+'
                        )
                    )
                    ELSE 0
                END AS raw_description_word_count,
                CASE
                    WHEN description_is_full_jd(jobs.description)
                    THEN true
                    ELSE false
                END AS description_quality_signals,
                jobs.normalized_title,
                jobs.title_classification,
                jobs.title_match_score,
                jobs.title_filter_reason,
                jobs.title_matched_pattern,
                enrichment_attempts.enrichment_status,
                enrichment_attempts.enrichment_http_status,
                enrichment_attempts.enrichment_error_message,
                enrichment_attempts.enrichment_attempt_count,
                enrichment_attempts.resolved_candidate_url,
                enrichment_attempts.resolved_candidate_title,
                enrichment_attempts.resolved_candidate_company,
                enrichment_attempts.resolved_candidate_location,
                enrichment_attempts.identity_confidence,
                enrichment_attempts.identity_validation_reason,
                enrichment_attempts.official_job_url,
                enrichment_attempts.official_url_status,
                enrichment_attempts.official_url_source,
                enrichment_attempts.official_url_resolved_at,
                enrichment_attempts.official_url_confidence,
                enrichment_attempts.official_url_validation_reason,
                enrichment_attempts.official_resolved_title,
                enrichment_attempts.official_resolved_company,
                enrichment_attempts.official_resolved_location,
                enrichment_attempts.verified_posting_key,
                enrichment_attempts.verified_posting_key_source,
                enrichment_attempts.verified_posting_key_verified_at,
                enrichment_attempts.verified_posting_key_confidence,
                enrichment_attempts.verified_posting_key_trust,
                enrichment_attempts.description_hash,
                enrichment_attempts.description_source,
                enrichment_attempts.posting_status,
                enrichment_attempts.matched_prior_record_key,
                enrichment_attempts.matched_prior_source,
                enrichment_attempts.reused_description,
                enrichment_attempts.enrichment_attempted_at,
                matches.search_title as best_search_title,
                matches.match_score as rule_score,
                jobs.application_status,
                jobs.application_status_scope,
                jobs.application_status_source,
                jobs.application_status_record_key,
                jobs.application_status_updated_at,
                jobs.application_status_conflict,
                jobs.application_status_group,
                {job_fields}
                -- P11: the graph's own scope for this record (verified or matched).
                jobs.sharing_scope,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.ai_score
                    ELSE recommendations.ai_score
                END AS ai_score,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.recommendation
                    ELSE recommendations.recommendation
                END AS recommendation,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.confidence
                    ELSE recommendations.confidence
                END AS confidence,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.title_fit
                    ELSE recommendations.title_fit
                END AS title_fit,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.skills_fit
                    ELSE recommendations.skills_fit
                END AS skills_fit,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.experience_fit
                    ELSE recommendations.experience_fit
                END AS experience_fit,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.seniority_fit
                    ELSE recommendations.seniority_fit
                END AS seniority_fit,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.industry_fit
                    ELSE recommendations.industry_fit
                END AS industry_fit,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.location_fit
                    ELSE recommendations.location_fit
                END AS location_fit,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.requirement_matches
                    ELSE recommendations.requirement_matches
                END AS requirement_matches,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.matching_strengths
                    ELSE recommendations.matching_strengths
                END AS matching_strengths,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.hard_requirements_missing
                    ELSE recommendations.hard_requirements_missing
                END AS hard_requirements_missing,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.preferred_qualifications_missing
                    ELSE recommendations.preferred_qualifications_missing
                END AS preferred_qualifications_missing,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.risk_factors
                    ELSE recommendations.risk_factors
                END AS risk_factors,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.summary
                    ELSE recommendations.summary
                END AS summary,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.description_word_count
                    ELSE recommendations.description_word_count
                END AS description_word_count,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.description_complete
                    ELSE recommendations.description_complete
                END AS description_complete,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.has_incomplete_description
                    ELSE recommendations.has_incomplete_description
                END AS has_incomplete_description,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.ai_prompt_version
                    ELSE recommendations.ai_prompt_version
                END AS ai_prompt_version,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN exact_scores.ai_scored_at
                    ELSE recommendations.ai_scored_at
                END AS ai_scored_at,
                CASE
                    WHEN exact_scores.ai_score IS NOT NULL
                    THEN 'exact'
                    WHEN recommendations.ai_score IS NOT NULL
                    THEN 'exact'
                    ELSE NULL
                END AS ai_score_scope
            FROM jobs
            LEFT JOIN best_matches as matches
                ON jobs.posting_status_key =
                   matches.posting_status_key
               AND matches.match_rank = 1
            LEFT JOIN exact_scores
                ON jobs.posting_status_key = exact_scores.posting_status_key
               AND exact_scores.score_rank = 1
            LEFT JOIN analytics.mart_job_recommendations as recommendations
                ON lower(jobs.canonical_job_key) =
                   lower(recommendations.canonical_job_key)
               AND jobs.canonical_join_safe
               AND recommendations.resume_hash = ?
               AND recommendations.ai_prompt_version = ?
               AND recommendations.description_word_count >= 80
               AND coalesce(
                   recommendations.has_incomplete_description,
                   false
               ) = false
               AND recommendations.ai_scored_at >= coalesce(
                   jobs.description_updated_at,
                   TIMESTAMPTZ '1970-01-01 00:00:00+00'
               )
            LEFT JOIN enrichment_attempts
                ON jobs.posting_status_key =
                   enrichment_attempts.posting_status_key
               AND enrichment_attempts.enrichment_rank = 1
            WHERE lower(coalesce(jobs.source, '')) NOT IN (
                  {excluded_job_sources}
              )
            ORDER BY
                jobs.discovered_at desc nulls last,
                jobs.title,
                jobs.company_name
            """.format(
                excluded_job_sources=EXCLUDED_JOB_SOURCES_SQL,
                row_key=job_groups.row_key_sql(connection, "raw_jobs.record_key", "posting_associations.local_key"),
                one_row_per_posting=ONE_ROW_PER_POSTING, best_attempt_first=BEST_ATTEMPT_FIRST,
                application_job_fields="".join(f"application.{field}, " for field in job_fields),
                job_fields="".join(f"jobs.{field}, " for field in job_fields),
            ),
            [
                selected_resume_hash,
                MATCHER_PROMPT_VERSION,
                selected_resume_hash,
                MATCHER_PROMPT_VERSION,
            ],
        )
        pending_by_posting = _pending_paid_search_by_posting(connection)
        gated_alerts = _gated_alert_urls(connection)

    from src.ats_search import store as board_search
    from src.enrichment.retrieval_policy import gated_url_key
    with (nullcontext(snapshot) if snapshot is not None else get_connection()) as connection:
        left_out, typed_role = board_search.hidden_records(connection), board_search.own_records(connection)
    # A filtered job of the job board search is listed under "Filtered out", unless the user acted on it.
    jobs = [job for job in (dict(zip(columns, row)) for row in rows)
            if job["record_key"] not in left_out or job.get("application_status", "new") != "new"]
    for job in jobs:
        gates = {field: gated_alerts.get(gated_url_key(job[field])) for field in
                 ("apply_url", "resolved_candidate_url", "official_job_url") if gated_alerts and job.get(field)}
        job["alert_url_gate"] = gates.pop("apply_url", None)
        job["recovered_link_gates"] = {field: kind for field, kind in gates.items() if kind}
        # P16: owed paid search for the displayed posting (read-only; any member).
        pending = pending_by_posting.get(job.get("exact_posting_key"))
        if pending is not None:
            job["pending_paid_search_since"], job["pending_paid_search_last_deferred_at"] = pending
    from src.candidate_assessments import overlay_saved_scores
    with (nullcontext(snapshot) if snapshot is not None else get_connection()) as connection:
        overlay_saved_scores(connection, selected_resume_hash, jobs)
    from src.actionability import attach_cached
    with (nullcontext(snapshot) if snapshot is not None else get_connection()) as connection:
        attach_cached(jobs, connection)
        from src import closed_jobs
        closed_jobs.attach(connection, jobs)
    from src.description_attachment import annotate_description_attachments
    with (nullcontext(snapshot) if snapshot is not None else get_connection()) as connection:
        annotate_description_attachments(connection, jobs)
        from src import missing_requirements
        missing_requirements.attach(connection, jobs, selected_resume_hash)
        from src.enrichment import company_pages, jsearch_copies
        company_pages.attach_links(connection, jobs)
        for job in jobs:        # R-01: the gates above were worked out before these addresses were known
            for field in ("company_page_url", "description_page_url", "employer_page_url"):
                if kind := gated_alerts and job.get(field) and gated_alerts.get(gated_url_key(job[field])):
                    job["recovered_link_gates"][field] = kind
        jsearch_copies.attach_publishers(connection, jobs)

    for job in jobs:
        if not job.get("title_classification"):
            classification = classify_job_title(
                job.get("title")
            )
            job["normalized_title"] = classification.normalized_title
            job["title_classification"] = classification.category
            job["title_match_score"] = classification.score
            job["title_filter_reason"] = classification.reason
            job["title_matched_pattern"] = classification.matched_pattern

        email_datetime = parse_email_datetime(
            job.get("email_date")
        )

        if email_datetime is None:
            email_datetime = job.get("discovered_at")

            if (
                isinstance(email_datetime, datetime)
                and email_datetime.tzinfo is None
            ):
                email_datetime = email_datetime.replace(
                    tzinfo=timezone.utc
                )

        if isinstance(email_datetime, datetime):
            job["sent_at"] = email_datetime
        else:
            job["sent_at"] = None

        job["requirement_matches"] = parse_requirement_matches(
            job.get("requirement_matches")
        )
        job["matching_strengths"] = parse_json_list(
            job.get("matching_strengths")
        )
        job["hard_requirements_missing"] = parse_json_list(
            job.get("hard_requirements_missing")
        )
        job["preferred_qualifications_missing"] = parse_json_list(
            job.get("preferred_qualifications_missing")
        )
        job["risk_factors"] = parse_json_list(
            job.get("risk_factors")
        )

    if for_session_snapshot:
        # Retain status-dependent hidden cards. Compute their NEW admission (the
        # relevance gate) once, then restore status. Source trust is recorded for
        # verification workflows only; it no longer hides any job.
        original_statuses = {job['record_key']: job.get('application_status', 'new') for job in jobs}
        for job in jobs:
            job['application_status'] = 'new'
        trusted_source_keys = {job['record_key'] for job in jobs if passes_source_trust_gate(job)}
        admitted = apply_admission_gate(snapshot=snapshot, jobs=jobs, resume_hash=selected_resume_hash,
            preserve_statuses=("applied", "removed"), keep_title_gaps=True)
        admitted_keys = typed_role | {job['record_key'] for job in _admitted_by_description(jobs, admitted)}
        for job in jobs:
            job['_snapshot_trusted_source'] = job['record_key'] in trusted_source_keys
            job['_snapshot_new_admitted'] = job['record_key'] in admitted_keys
            job['application_status'] = original_statuses[job['record_key']]
    else:
        admitted_keys = typed_role | {job["record_key"] for job in _admitted_by_description(jobs, apply_admission_gate(
            jobs=list(jobs),
            resume_hash=selected_resume_hash,
            preserve_statuses=("applied", "removed"),
            preserve_conflicting_actions=True,
            keep_title_gaps=True,
        ))}
        jobs = [job for job in jobs if job["record_key"] in admitted_keys]

    from src.actionability import settings as actionability_settings, now_utc
    actionability_config, actionability_now = evaluation or (actionability_settings(), now_utc())
    candidate_residency = configured_residency()
    _attach_work_location(jobs, _candidate(selected_resume_hash, snapshot), candidate_residency)
    for job in jobs:
        job["has_current_complete_ai_assessment"] = (
            has_current_complete_ai_score(job)
        )

        priority = derive_fit_priority(job)
        job["fit_priority_label"] = priority.label
        job["fit_priority_source"] = priority.source
        job["fit_priority_reason"] = priority.reason
        job["job_review_bucket"] = classify_job_review_bucket(job,
            actionability_config=actionability_config, now=actionability_now)

        enrichment_priority = calculate_enrichment_priority(job)
        job["enrichment_priority_score"] = enrichment_priority.score
        job["enrichment_priority_tier"] = enrichment_priority.tier
        job["enrichment_priority_reason"] = enrichment_priority.reason

    return jobs if for_session_snapshot else prepare_job_display(jobs)


def _candidate(resume_hash, connection=None):
    from src.candidate_location import candidate_for_resume
    return candidate_for_resume(resume_hash, connection)


def _attach_work_location(jobs, candidate, candidate_residency):
    """Residency, work type and location group of every row, once per load.

    The copies on one card are read together, so each of them carries the job's own type and
    group whichever copy is shown. The description is dropped here, as before.
    """
    from src import work_location
    cards, copies = {}, []
    for job in jobs:
        description = job.pop("residency_description")
        described = dict(job, description=description)
        residency = job_residency(described, candidate_residency)
        job["residency_status"], job["residency_evidence"] = residency.status, residency.evidence
        if candidate.residency != candidate_residency:
            residency = job_residency(described, candidate.residency)
        copy = work_location.evidence(dict(described, residency_status=residency.status))
        copies.append(copy)
        cards.setdefault(job.get("job_card") or "record:" + job["record_key"], []).append(copy)
    work = {card: work_location.classify(members, candidate) for card, members in cards.items()}
    for job, copy in zip(jobs, copies):
        job.update(work_location.fields(copy, work[job.get("job_card") or "record:" + job["record_key"]],
                                        candidate.country))


@dataclass(frozen=True)
class JobLocation:
    order: tuple                # location group, AI score, newest
    far_from_home: bool


def job_locations(connection, record_keys, resume_hash) -> dict[str, JobLocation]:
    """{record key: where its job is}, for the search and scoring queues, in one query.

    Every copy of each job is read together from the Jobs page's own rows, so a queue never skips a
    job that the page shows, or the other way round. Nothing is saved: each run decides again, and a
    new copy that offers remote brings a job back. A record with no row on the page is never far.
    """
    from src import job_groups, work_location
    from src.ats_search.store import hidden_records
    if not record_keys:
        return {}
    has_attempts = _has_enrichment_attempts(connection)
    _register_posting_associations(connection, has_attempts=has_attempts)
    _register_effective_application_status(connection)
    grouped = job_groups.active(connection)
    known = {name for name, in connection.execute("""
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = 'main' AND table_name = 'job_enrichment_attempts'""").fetchall()} if has_attempts else set()
    attempts = ", ".join((f"attempts.{column}" if column in known else "NULL") + f" AS {name}" for column, name in (
        ("status", "enrichment_status"), ("official_url_status", "official_url_status"),
        ("official_resolved_title", "official_resolved_title"),
        ("official_resolved_location", "official_resolved_location"),
        ("resolved_candidate_location", "resolved_candidate_location"), ("description_source", "description_source")))
    copy_fields = ("application.job_card, application.link_unproven, application.description_withheld" if grouped else
                   "NULL AS job_card, false AS link_unproven, false AS description_withheld")
    columns, rows = fetch_rows(connection, f"""
        WITH records AS (
            SELECT raw_jobs.record_key, title, location, description, description_updated_at, discovered_at, source,
                   {job_groups.row_key_sql(connection, "raw_jobs.record_key", "posting_associations.local_key")}
                       AS posting_status_key,
                   application.application_status, application.application_status_conflict,
                   application.application_status_record_key, {copy_fields}
            FROM raw_jobs JOIN posting_associations USING(record_key)
            JOIN effective_application_status application USING(record_key)
        ), wanted AS (
            SELECT posting_status_key, job_card FROM records WHERE record_key IN (SELECT unnest(?::VARCHAR[]))
        ), members AS (
            SELECT * FROM records WHERE posting_status_key IN (SELECT posting_status_key FROM wanted)
                                     OR job_card IN (SELECT job_card FROM wanted WHERE job_card IS NOT NULL)
        ), page_rows AS (
            SELECT * FROM members {ONE_ROW_PER_POSTING}
        ), page_attempts AS (
            {f"""SELECT members.posting_status_key, {attempts}
            FROM job_enrichment_attempts attempts JOIN members USING(record_key)
            QUALIFY row_number() OVER (PARTITION BY members.posting_status_key ORDER BY {BEST_ATTEMPT_FIRST}) = 1"""
             if has_attempts else f"SELECT NULL AS posting_status_key, {attempts} WHERE false"}
        )
        SELECT page_rows.*, page_attempts.* EXCLUDE (posting_status_key),
               (SELECT list(record_key) FROM members WHERE members.posting_status_key = page_rows.posting_status_key)
                   AS record_keys
        FROM page_rows LEFT JOIN page_attempts USING(posting_status_key)
        WHERE lower(coalesce(source, '')) NOT IN ({EXCLUDED_JOB_SOURCES_SQL})
    """, [list(record_keys)])
    left_out = hidden_records(connection)
    rows = [row for row in (dict(zip(columns, row)) for row in rows)
            if row["record_key"] not in left_out or row["application_status"] != "new"]
    from src.description_attachment import annotate_description_attachments
    annotate_description_attachments(connection, rows)
    candidate = _candidate(resume_hash, connection)
    copies = {}
    for row in rows:
        row["card"] = row["job_card"] or "record:" + row["record_key"]
        residency = job_residency(row, candidate.residency)
        copies.setdefault(row["card"], []).append(
            work_location.evidence(dict(row, residency_status=residency.status)))
    work = {card: work_location.classify(members, candidate) for card, members in copies.items()}
    found = {}
    for row in rows:
        location = JobLocation(work_location.order_key(row, work[row["card"]].group), work[row["card"]].far_from_home)
        for key in row["record_keys"]:
            found.setdefault(key, location)
        found[row["record_key"]] = location
    nowhere = JobLocation(work_location.order_key({}), False)
    return {key: found.get(key, nowhere) for key in record_keys}


def queue_resume_hash(connection, resume_hash=None) -> str:
    """The resume the Jobs page uses, when a queue was given none. "" (no home, so no job is far)
    without a saved resume or while it is not known whose resume to use."""
    from src.candidate_assessments import CandidateIdentityError
    try:
        return resume_hash or (resolve_display_resume_hash(None, snapshot=connection)
                               if table_exists(connection, "resume_profiles") else "")
    except CandidateIdentityError:
        return ""


def _without_far_jobs(jobs, locations, skipped=None):
    """Not a job far from home, in a state where the user will not move (decisions, December 29 and 30, 2026).
    ``skipped``: a dict that gets the count."""
    near = [job for job in jobs if not locations[job["record_key"]].far_from_home]
    if skipped is not None:
        skipped["far_from_home"] = len(jobs) - len(near)
        # The same jobs, for the run log (J-07 addition).
        skipped["far_from_home_jobs"] = [job for job in jobs if locations[job["record_key"]].far_from_home]
    return near


def _in_location_order(jobs, locations):
    """Ties keep the order the jobs came in."""
    return sorted(jobs, key=lambda job: locations[job["record_key"]].order)


def verified_display_representative_rank(job: dict[str, Any]) -> tuple:
    """Rank evidence within one trusted opening; smaller values are preferred.

    For agreeing statuses, prefer the card with the latest recorded evidence.
    With equal/missing event timestamps, REMOVED/APPLIED precede default NEW.
    Then prefer an observation with its own trusted verification over a matched
    copy (P11; the copy never carries an official link), then FULL_JD,
    direct official/ATS description provenance, source verification, verified
    reuse, current complete assessment, newest valid JD and scoring timestamps,
    and ascending record_key. Never inspect the numeric score, recommendation or
    fit priority when selecting a representative.
    """
    from datetime import timedelta

    def newest(value: Any) -> tuple:
        parsed = normalize_datetime(value)
        if parsed is None:
            return (1, timedelta(0))
        return (0, datetime.max.replace(tzinfo=timezone.utc) - parsed)

    full_jd = job.get("description_state") == "FULL_JD"
    complete_score = has_current_complete_ai_score(job)
    provenance = str(job.get("description_source") or "").strip().casefold()
    if provenance in {
        "verified_official_direct", "greenhouse", "lever", "ashby", "workday",
        "icims", "smartrecruiters",
    }:
        provenance_rank = 3
    elif provenance in {"source_verified", "source_verified_known_candidate"}:
        provenance_rank = 2
    elif provenance == "verified_reuse":
        provenance_rank = 1
    else:
        provenance_rank = 0

    status = str(job.get("application_status") or "new").casefold()
    return (
        newest(job.get("application_status_updated_at")),
        -{"removed": 2, "applied": 1}.get(status, 0),
        -int(bool(association_scope(job))),
        -int(full_jd),
        -provenance_rank,
        -int(complete_score),
        newest(job.get("description_updated_at") if full_jd else None),
        newest(job.get("ai_scored_at") if complete_score else None),
        str(job.get("record_key") or ""),
    )


def job_copy_rank(job: dict[str, Any]) -> tuple:
    """The copy that represents a job: its full description, then its saved score."""
    return (job.get("description_state") != "FULL_JD", bool(job.get("copy_closed")), bool(job.get("link_unproven")), not has_current_complete_ai_score(job),
            *verified_display_representative_rank(job))


def job_admitted_for_display(job):
    # Employer verification supplies card context. Admission is relevance-based.
    return (job.get("application_status", "new") in {"applied", "removed"}
            or _conflicting_status_action(job)
            or job.get("_snapshot_new_admitted", True))


def prepare_job_display(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Choose trusted representatives before existing display ordering/dedup."""
    job_members: dict[str, list[dict[str, Any]]] = {}
    for job in jobs:
        job.pop("job_copies", None)
        if job.get("job_card"):
            job_members.setdefault(job["job_card"], []).append(job)
    jobs = [job for job in jobs if job_admitted_for_display(job)]
    # Fingerprints can suggest prior history, but never establish identity.
    removed_alerts: dict[tuple[str, str], list[tuple[tuple[str, ...], datetime]]] = {}
    for job in jobs:
        job.pop("similar_job_previously_removed", None)
        fingerprint = str(job.get("duplicate_fingerprint") or "").strip()
        source = normalize_duplicate_text(job.get("source"))
        removed_at = normalize_datetime(job.get("application_status_updated_at"))
        if (job.get("application_status") == "removed" and fingerprint and source
                and removed_at and not job.get("application_status_conflict")
                and not trusted_display_posting_key(job)):
            removed_alerts.setdefault((source, fingerprint), []).append(
                (ui_duplicate_key(job), removed_at))
    for job in jobs:
        if (job.get("application_status", "new") != "new"
                or job.get("application_status_conflict") or trusted_display_posting_key(job)):
            continue
        arrived_at = normalize_datetime(job.get("discovered_at") or job.get("sent_at"))
        scope = (normalize_duplicate_text(job.get("source")),
                 str(job.get("duplicate_fingerprint") or "").strip())
        if arrived_at and any(
            identity != ui_duplicate_key(job) and removed_at <= arrived_at
            for identity, removed_at in removed_alerts.get(scope, ())
        ):
            job["similar_job_previously_removed"] = True
    for job in jobs:
        job.pop('approximate_enrichment_queue_rank', None)
    queue_candidates = sorted(
        [
            job
            for job in jobs
            if str(job.get("application_status") or "new").casefold()
            == "new"
            and job.get("description_state") in {
                "NEEDS_ENRICHMENT",
                "PARTIAL_JD",
                "ENRICHMENT_REJECTED",
            }
            and job.get("title_classification") != "FILTERED_OUT"
        ],
        key=lambda job: (
            job.get("enrichment_priority_score") or 0,
            job.get("sent_at")
            or job.get("discovered_at")
            or datetime.min.replace(tzinfo=timezone.utc),
        ),
        reverse=True,
    )

    for index, job in enumerate(queue_candidates, start=1):
        job["approximate_enrichment_queue_rank"] = index

    def review_priority(
        job: dict[str, Any],
    ) -> int:
        fit_priority = job.get("fit_priority_label")

        if fit_priority == "High":
            return 6

        if fit_priority == "Medium":
            return 5

        if fit_priority == "Low":
            return 2

        title_classification = job.get(
            "title_classification"
        )
        has_ai_score = has_current_complete_ai_score(job)
        has_verified_description = has_quality_description(job)

        if title_classification == "STRONG_MATCH" and has_ai_score:
            return 6

        if title_classification == "POSSIBLE_MATCH" and has_ai_score:
            return 5

        if title_classification == "STRONG_MATCH" and has_verified_description:
            return 4

        if title_classification == "POSSIBLE_MATCH" and has_verified_description:
            return 3

        if title_classification == "STRONG_MATCH":
            return 2

        if title_classification == "POSSIBLE_MATCH":
            return 1

        return 0

    # Resolve verified duplicates before score-based presentation ordering.
    # Retain whole representative rows: no score/status/hash fields are merged.
    verified_representatives: dict[str, dict[str, Any]] = {}
    display_jobs: list[dict[str, Any]] = []
    for job in jobs:
        card = job.get("job_card")
        verified_key = "job:" + card if card else trusted_display_posting_key(job)
        if job.get("application_status_conflict") or not verified_key:
            display_jobs.append(job)
            continue
        rank = job_copy_rank if card else verified_display_representative_rank
        previous = verified_representatives.get(verified_key)
        if previous is None or rank(job) < rank(previous):
            verified_representatives[verified_key] = job
    display_jobs.extend(verified_representatives.values())
    for job in display_jobs:
        # Every other source of this job, each with its own stored link. Nothing is merged.
        if others := [copy for copy in job_members.get(job.get("job_card"), ()) if copy is not job]:
            job["job_copies"] = others
    from src.ats_search import nice_to_have
    nice_to_have.attach(display_jobs)

    from src.ui.date_filters import pacific_date
    from src.work_location import GROUP_ORDER
    title_tier = {'STRONG_MATCH': 0, 'POSSIBLE_MATCH': 1}

    def display_order(job):
        # The location group first (src/work_location.py). Within it scored first by score;
        # with the same score, more "Nice to have" skills first (src/ats_search); then newest
        # Pacific discovery day, with strong title matches ahead of possible ones within the same day.
        score = job.get('ai_score')
        ingested = normalize_datetime(job.get('discovered_at'))
        day = pacific_date(ingested)
        return (GROUP_ORDER.get(job.get('work_group'), 0), score is None, -(score if score is not None else 0),
                -len(job.get('nice_to_have') or ()),
                -(day.toordinal() if day else 0),
                title_tier.get(job.get('title_classification'), 2),
                -(ingested.timestamp() if ingested else float('-inf')),
                trusted_display_posting_key(job) or job.get('exact_posting_key')
                or job.get('canonical_job_key') or job.get('record_key') or '')

    sorted_jobs = sorted(display_jobs, key=display_order)

    deduplicated_jobs: list[dict[str, Any]] = []
    seen_display_keys: set[tuple[str, ...]] = set()

    for job in sorted_jobs:
        duplicate_key = ui_duplicate_key(job)

        if duplicate_key in seen_display_keys:
            continue

        seen_display_keys.add(duplicate_key)
        deduplicated_jobs.append(job)

    return deduplicated_jobs


@dataclass(frozen=True)
class ApplicationStatusChange:
    record_keys: tuple[str, ...]
    exact_posting_key: str | None
    verified_posting_keys: tuple[str, ...] = ()
    overlays: tuple[dict[str, Any], ...] = ()
    affected_posting_keys: tuple[str, ...] = ()
    recheck_scoring_backlog: bool = False
    refresh_snapshot: bool = False


def _has_enrichment_attempts(connection):
    return table_exists(connection, "job_enrichment_attempts")


def _register_effective_application_status(connection, *, include_posting_context=False,
                                           associations="posting_associations",
                                           view="effective_application_status",
                                           application_status="application_status",
                                           raw_jobs="raw_jobs"):
    """Project recorded actions over the approved posting association graph.

    The relation names let the enrichment dispatch guard evaluate these same rules over the
    association, action and record rows of one P5 group's members (see
    src/enrichment_dispatch_membership.py). The defaults read the full tables.
    """
    # Enrichment needs these P5 fields with status from the same view read.
    posting_context = ", m.sharing_scope, m.conflicting_posting_identity" if include_posting_context else ""
    from src import job_groups
    # Every reader of the effective status sees the latest action on the whole job. The
    # enrichment guard reads the P11 status and applies its own job-level rule.
    by_job = (view == "effective_application_status" and not include_posting_context
              and job_groups.active(connection))
    target_view, view = view, "posting_application_status" if by_job else view
    connection.execute("""
        CREATE OR REPLACE TEMP VIEW {view} AS
        WITH links AS (
            SELECT record_key, local_key, sharing_scope, conflicting_posting_identity,
                   max(sharing_scope) OVER (PARTITION BY local_key) AS group_scope
            FROM {associations}
        ), members AS MATERIALIZED (
            SELECT *, CASE WHEN group_scope IS NULL THEN 'exact:' || local_key
                           ELSE 'scoped:' || group_scope END AS application_status_group
            FROM links
        ), actions AS MATERIALIZED (
            SELECT m.*, s.status, s.updated_at, r.source
            FROM {application_status} s
            JOIN members m USING(record_key)
            JOIN {raw_jobs} r USING(record_key)
        ), group_actions AS (
            SELECT *, count(DISTINCT status) OVER (PARTITION BY application_status_group) > 1 AS conflict
            FROM actions
            QUALIFY row_number() OVER (PARTITION BY application_status_group
                ORDER BY updated_at DESC NULLS LAST, record_key) = 1
        ), local_actions AS (
            SELECT * FROM actions
            QUALIFY row_number() OVER (PARTITION BY local_key
                ORDER BY updated_at DESC NULLS LAST, record_key) = 1
        )
        SELECT m.record_key, m.local_key, m.group_scope, m.application_status_group{posting_context},
               coalesce(g.conflict, false) AS application_status_conflict,
               coalesce(o.status, l.status, v.status, 'new') AS application_status,
               CASE WHEN o.status IS NOT NULL OR l.status IS NOT NULL THEN 'exact'
                    WHEN v.status IS NOT NULL THEN 'verified_posting'
                    ELSE 'default' END AS application_status_scope,
               coalesce(o.source, l.source, v.source) AS application_status_source,
               coalesce(o.record_key, l.record_key, v.record_key) AS application_status_record_key,
               coalesce(o.updated_at, l.updated_at, v.updated_at) AS application_status_updated_at
        FROM members m
        LEFT JOIN actions o USING(record_key)
        LEFT JOIN group_actions g ON g.application_status_group = m.application_status_group
        -- Pick one action before projecting its fields, including a NULL timestamp.
        -- The conditions on the other joined rows are part of the key (NULL joins nothing). Beside
        -- it, DuckDB compares every record with every action.
        LEFT JOIN local_actions l ON l.local_key = CASE WHEN NOT g.conflict AND o.record_key IS NULL
                                                        THEN m.local_key END
                                  AND l.status IN ('applied', 'removed')
        LEFT JOIN group_actions v ON v.application_status_group = CASE WHEN o.record_key IS NULL AND l.record_key IS NULL
                                                                       THEN m.application_status_group END
                                  AND NOT v.conflict AND v.status IN ('applied', 'removed')
    """.format(posting_context=posting_context, associations=associations, view=view,
               application_status=application_status, raw_jobs=raw_jobs))
    if by_job:
        job_groups.overlay_status_view(connection, view, target_view)


def _action_group_sql(connection, alias):
    """The rows one action reaches: the whole job, or the P11 status group without one."""
    from src import job_groups
    group = f"{alias}.application_status_group"
    return f"coalesce({alias}.job_group, {group})" if job_groups.active(connection) else group


def _effective_status_rows(connection, record_keys=None, *, changed_record_key=None):
    if changed_record_key is not None:
        # One changed record, or several from a bulk save: every row of their whole jobs.
        changed = [changed_record_key] if isinstance(changed_record_key, str) else list(changed_record_key)
        sql = f"""
            WITH effective AS MATERIALIZED (SELECT * FROM effective_application_status)
            SELECT DISTINCT e.* FROM effective e
            JOIN effective target ON {_action_group_sql(connection, "e")} = {_action_group_sql(connection, "target")}
            WHERE target.record_key IN (SELECT unnest(?))
        """
        args = [changed]
    elif record_keys is not None:
        sql = "SELECT * FROM effective_application_status WHERE record_key IN (SELECT unnest(?))"
        args = [list(record_keys)]
    else:
        sql = "SELECT * FROM effective_application_status"
        args = []
    fields, rows = fetch_rows(connection, sql, args)
    return [dict(zip(fields, row)) for row in rows]


def _status_snapshot_change(connection, record_keys, exact_key, jobs):
    affected = _effective_status_rows(connection, changed_record_key=record_keys)
    local_keys = tuple(sorted({row["local_key"] for row in affected}))
    scopes = tuple(sorted({row["group_scope"] for row in affected if row["group_scope"]}))
    by_record = {row["record_key"]: row for row in affected}
    overlays = []
    was_conflicted = False
    for job in jobs:
        row = by_record.get(job["record_key"])
        if row is not None:
            was_conflicted |= bool(job.get("application_status_conflict"))
            overlays.append({key: value for key, value in row.items() if key not in ("local_key", "group_scope")})
    conflicted = was_conflicted or any(row["application_status_conflict"] for row in affected)
    return ApplicationStatusChange(
        tuple(record_keys), exact_key, scopes, tuple(overlays), local_keys,
        recheck_scoring_backlog=conflicted,
        refresh_snapshot=conflicted and len(affected) != len(local_keys),
    )


def _save_application_statuses(connection, rows):
    """The one write step for recorded actions: single saves, bulk Remove and its Undo.

    ``rows`` are (record_key, status, updated_at). A rule about writing actions belongs here,
    so that it applies to every save.
    """
    if not rows:
        return
    from src import job_groups
    job_groups.note_overwritten_applications(connection, rows)
    connection.executemany(
        """
        INSERT INTO application_status (record_key, status, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT (record_key) DO UPDATE SET
            status = excluded.status, updated_at = excluded.updated_at
        """, [list(row) for row in rows],
    )


def update_application_status(
    record_key: str,
    status: str,
    reviewable_jobs: list[dict[str, Any]] | None = None,
) -> ApplicationStatusChange:
    """Write the selected action and return effective read-time overlays."""
    if status not in {"new", "applied", "removed"}:
        raise ValueError("Application status must be new, applied or removed.")
    initialize_database()
    updated_at = datetime.now(timezone.utc)
    with get_connection() as connection:
        _register_posting_associations(connection, has_attempts=_has_enrichment_attempts(connection))
        _register_effective_application_status(connection)
        connection.execute("BEGIN TRANSACTION")
        try:
            target = connection.execute(
                "SELECT local_key FROM posting_associations WHERE record_key = ?", [record_key],
            ).fetchone()
            if target is None:
                change = ApplicationStatusChange((), None)
            else:
                _save_application_statuses(connection, [(record_key, status, updated_at)])
                change = (ApplicationStatusChange((record_key,), target[0])
                          if reviewable_jobs is None else
                          _status_snapshot_change(connection, (record_key,), target[0], reviewable_jobs))
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
    return change


@dataclass(frozen=True)
class BulkRemoval:
    """One bulk Remove: what was saved, what was skipped, and what Undo restores."""
    removed: tuple[str, ...]
    skipped_applied: tuple[str, ...]
    already_removed: tuple[str, ...]
    not_found: tuple[str, ...]
    updated_at: datetime | None
    # (record_key, status, updated_at) stored before this batch; status None means no saved status.
    previous: tuple[tuple[str, str | None, datetime | None], ...]
    change: ApplicationStatusChange
    # (record_key, applied_at) before this batch: when the record was applied to, if it ever was.
    application_dates: tuple[tuple[str, datetime | None], ...] = ()


@dataclass(frozen=True)
class BulkUndo:
    restored: tuple[str, ...]
    changed_since: tuple[str, ...]
    change: ApplicationStatusChange


def _register_group_status(connection, record_keys):
    """Register effective_application_status over the records' whole jobs only.

    That is the P5 status group of every copy in their job groups. Same rules as the full view,
    evaluated on just those groups' members, as the enrichment dispatch guard does: every row the status SQL reads for a record belongs to its group, so the
    result for these members equals the full-table result. Membership comes from the process's
    cached graph (``PostingMembership``), revalidated against the current inputs on every use, so
    the graph is not rebuilt per save. Actions and records are read live, including this
    transaction's writes. Call inside the transaction that reads and writes the statuses.
    """
    from src import job_groups
    from src.enrich_jobs import dispatch_membership  # imports this module

    members = dispatch_membership().group_members(connection, job_groups.whole_jobs(connection, record_keys))
    connection.execute("""
        CREATE OR REPLACE TEMP TABLE bulk_status_associations (
            record_key VARCHAR, canonical_key VARCHAR, source_key VARCHAR, local_key VARCHAR,
            sharing_scope VARCHAR, conflicting_posting_identity BOOLEAN, canonical_join_safe BOOLEAN)
    """)
    if members:
        connection.executemany("INSERT INTO bulk_status_associations VALUES (?, ?, ?, ?, ?, ?, ?)",
                               [list(row) for row in members])
    for name, table in (("bulk_status_raw_jobs", "raw_jobs"), ("bulk_status_actions", "application_status")):
        connection.execute(f"CREATE OR REPLACE TEMP VIEW {name} AS SELECT * FROM {table}"
                           " WHERE record_key IN (SELECT record_key FROM bulk_status_associations)")
    _register_effective_application_status(
        connection, associations="bulk_status_associations", application_status="bulk_status_actions",
        raw_jobs="bulk_status_raw_jobs")


def _applied_on_same_card(record_keys, jobs):
    """Records whose card (any collapsed copy in the session snapshot) shows Applied."""
    if not jobs:
        return set()
    card = {job["record_key"]: ui_duplicate_key(job) for job in jobs}
    applied_cards = {card[job["record_key"]] for job in jobs if job.get("application_status") == "applied"}
    return {key for key in record_keys if card.get(key) in applied_cards}


def remove_application_statuses(
    record_keys: list[str],
    reviewable_jobs: list[dict[str, Any]] | None = None,
) -> BulkRemoval:
    """Mark many records Removed in one transaction: all or nothing.

    Grouping is read once, for all records. Each record follows the single Remove rules (its own action, shared
    through the whole job), except that Applied is never overwritten: a record is skipped
    when it, any copy in its job group, or any copy on its card is Applied. Records
    already Removed are left untouched, so their time and Undo stay as they were.
    """
    keys = list(dict.fromkeys(key for key in record_keys if key))
    from src import job_groups
    empty = ApplicationStatusChange((), None)
    if not keys:
        return BulkRemoval((), (), (), (), None, (), empty)
    initialize_database()
    updated_at = datetime.now(timezone.utc)
    on_applied_card = _applied_on_same_card(keys, reviewable_jobs)
    with get_connection() as connection:
        connection.execute("BEGIN TRANSACTION")
        try:
            _register_group_status(connection, keys)
            group = _action_group_sql(connection, "e")
            rows = connection.execute(f"""
                WITH effective AS MATERIALIZED (SELECT * FROM effective_application_status),
                applied_groups AS (
                    SELECT DISTINCT {group} AS applied_group FROM effective e
                    JOIN application_status s USING(record_key) WHERE s.status = 'applied'
                )
                SELECT e.record_key, e.application_status, s.status, s.updated_at,
                       {group} IN (SELECT applied_group FROM applied_groups)
                FROM effective e LEFT JOIN application_status s USING(record_key)
                WHERE e.record_key IN (SELECT unnest(?))
            """, [keys]).fetchall()
            found = {row[0]: row[1:] for row in rows}
            removed, skipped, already, previous = [], [], [], []
            for key in keys:
                if key not in found:
                    continue
                effective, stored, stored_at, group_applied = found[key]
                if effective == "applied" or stored == "applied" or group_applied or key in on_applied_card:
                    skipped.append(key)
                elif effective == "removed":
                    already.append(key)
                else:
                    removed.append(key)
                    previous.append((key, stored, stored_at))
            application_dates = job_groups.application_dates(connection, removed)
            _save_application_statuses(connection, [(key, "removed", updated_at) for key in removed])
            change = (_status_snapshot_change(connection, tuple(removed), None, reviewable_jobs or [])
                      if removed else empty)
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
    return BulkRemoval(tuple(removed), tuple(skipped), tuple(already),
                       tuple(key for key in keys if key not in found),
                       updated_at if removed else None, tuple(previous), change, application_dates)


def undo_bulk_removal(
    batch: BulkRemoval,
    reviewable_jobs: list[dict[str, Any]] | None = None,
) -> BulkUndo:
    """Restore exactly what one bulk Remove replaced, in one transaction.

    Only records still holding that batch's own Removed action are restored; a record changed
    again afterwards is left as it is. A record that had no saved status gets none again.
    """
    from src import job_groups
    empty = ApplicationStatusChange((), None)
    if not batch.removed or batch.updated_at is None:
        return BulkUndo((), (), empty)
    initialize_database()
    with get_connection() as connection:
        connection.execute("BEGIN TRANSACTION")
        try:
            _register_group_status(connection, batch.removed)
            current = dict(connection.execute(
                "SELECT record_key, status = 'removed' AND updated_at = ? FROM application_status"
                " WHERE record_key IN (SELECT unnest(?))", [batch.updated_at, list(batch.removed)]).fetchall())
            restore = [row for row in batch.previous if current.get(row[0])]
            restored = tuple(row[0] for row in restore)
            _save_application_statuses(connection, [row for row in restore if row[1] is not None])
            cleared = [row[0] for row in restore if row[1] is None]
            if cleared:
                connection.execute("DELETE FROM application_status WHERE record_key IN (SELECT unnest(?))",
                                   [cleared])
            job_groups.restore_application_dates(
                connection, [row for row in batch.application_dates if row[0] in restored])
            change = (_status_snapshot_change(connection, restored, None, reviewable_jobs or [])
                      if restored else empty)
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
    return BulkUndo(restored, tuple(key for key in batch.removed if key not in restored), change)


def automatic_statuses(connection, record_keys=None):
    """Read effective status with the same exact and scoped groups as display."""
    if not table_exists(connection, "application_status"):
        return {}
    has_attempts = _has_enrichment_attempts(connection)
    _register_posting_associations(connection, has_attempts=has_attempts)
    _register_effective_application_status(connection)
    return {row['record_key']: row['application_status']
            for row in _effective_status_rows(connection, record_keys)}


def register_automatic_status_filter(connection):
    from src.sql_key_filters import register_key_filter
    statuses = automatic_statuses(connection)
    register_key_filter(connection, 'automatic_status_is_new',
                        (key for key, status in statuses.items() if status != 'new'))


def _outside_target_title(job):
    title = job.get("title_classification") or classify_job_title(job.get("title")).category
    return title == FILTERED_OUT


def _posting_level_restriction(job):
    """A restriction that describes the posting itself, not one alert's evidence.

    Critical skill gaps and a filtered-out (non-target) title, as evaluated by the
    existing admission gate. Missing trust or description evidence is not one.
    """
    return bool(job.get("critical_skill_gaps")) or _outside_target_title(job)


def _posting_group_aliases(connection, candidates):
    """The other observations of the candidates' posting groups, for restrictions only.

    The selectors' own filters (description, title, source, recovery subset) hide these
    rows, but a restriction one of them states still describes the same posting. A
    rejected resolution's description belongs to another posting and is not evidence.
    """
    groups = sorted({job["posting_group"] for job in candidates})
    if not groups:
        return []
    cursor = connection.execute("""
        SELECT r.record_key, r.title, r.title_classification, r.company_name, r.location, r.salary_text,
               CASE WHEN e.status = 'resolution_rejected' AND NOT description_attachment_active(r.record_key)
                    THEN NULL ELSE r.description END AS description,
               r.source, r.apply_url, e.official_job_url, e.official_url_status, g.posting_group
        FROM posting_groups g JOIN raw_jobs r USING(record_key)
        LEFT JOIN job_enrichment_attempts e USING(record_key)
        WHERE g.posting_group IN (SELECT unnest(?))
    """, [groups])
    columns = [description[0] for description in cursor.description]
    known = {job["record_key"] for job in candidates}
    return [job for row in cursor.fetchall() if (job := dict(zip(columns, row)))["record_key"] not in known]


def _one_eligible_per_posting_group(candidates, eligible, blocked_groups, preferred=()):
    """P11: one eligible candidate per confirmed posting group, chosen after the gates.

    ``candidates`` are every observation that passed the SQL filters, in final output
    order, each with its group and in-group preference (``group_order``). The
    best-ranked member that passed every existing gate represents the group, so an
    ineligible or incomplete observation (another copy, or a repeat of the same source
    posting) never displaces an eligible one. A group with any observation under a
    posting-level restriction is withheld, so another alias never bypasses it. A ``preferred``
    copy (one that passes the admission gate) represents the group before any other.
    """
    best = {}
    for job in candidates:
        group = job["posting_group"]
        if group in blocked_groups or job["record_key"] not in eligible:
            continue
        # A trusted source may be eligible with a stub; complete evidence goes first.
        words = len((job.get("description") or "").split())
        complete = description_state({**job, "raw_description_word_count": words}) == "FULL_JD"
        preference = (job["record_key"] not in preferred, not complete, bool(job.get("link_unproven")), job["group_order"])
        if group not in best or preference < best[group][0]:
            best[group] = (preference, job)
    chosen = {job["record_key"] for _, job in best.values()}
    return [job for job in candidates if job["record_key"] in chosen]


def load_candidate_jobs(
    resume_hash: str,
    model_name: str | None,
    limit: int,
    minimum_rule_score: int,
    prompt_version: str = MATCHER_PROMPT_VERSION,
    reuse_any_model: bool = False,
    record_keys: tuple[str, ...] | None = None,
    skipped: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Load jobs eligible for AI scoring for a resume. ``skipped`` gets the count of far-away jobs left out."""
    initialize_job_eligibility_table()
    from src import job_groups
    job_groups.refresh()

    with get_connection() as connection:
        register_exact_posting_identity_function(connection)
        from src.candidate_assessments import register_completed_filter
        register_completed_filter(connection, resume_hash)
        register_automatic_status_filter(connection)
        _register_eligibility_associations(connection)
        from src.description_attachment import register_attachment_function
        register_attachment_function(connection)
        # The user typed this role: neither the built-in titles nor the rule score stop the job.
        from src.ats_search import store as board_search
        from src.sql_key_filters import register_key_filter
        typed_role = board_search.own_records(connection)
        register_key_filter(connection, "found_by_board_search", typed_role)
        cursor = connection.execute(
            """
            WITH jobs AS (
                SELECT
                    raw_jobs.*,
                    coalesce(nullif(job_fingerprint, ''), raw_jobs.record_key) AS duplicate_fingerprint,
                    local_key AS exact_posting_key,
                    canonical_key AS canonical_job_key,
                    {row_key} AS posting_status_key,
                    -- P11: one candidate per confirmed P5 posting group.
                    posting_groups.posting_group
                FROM raw_jobs JOIN posting_associations USING(record_key)
                JOIN posting_groups ON posting_groups.record_key = raw_jobs.record_key
            ),

            existing_scores AS (
                SELECT DISTINCT
                    current_jobs.posting_status_key
                FROM resume_job_scores AS scores
                INNER JOIN jobs AS scored_jobs
                    ON scores.record_key =
                       scored_jobs.record_key
                INNER JOIN jobs AS current_jobs
                    ON scored_jobs.posting_status_key =
                       current_jobs.posting_status_key
                WHERE scores.resume_hash = ?
                  AND (
                      ? = true
                      OR scores.model_name = ?
                  )
                  AND coalesce(scores.prompt_version, 'v1') = ?
                  AND scores.description_complete = true
                  AND scores.scored_at >= coalesce(
                      current_jobs.description_updated_at,
                      TIMESTAMPTZ '1970-01-01 00:00:00+00'
                  )
            ),

            enrichment_attempts AS (
                SELECT
                    record_key,
                    -- Option B: an active, hash-matching user paste lifts only this scoring restriction.
                    CASE WHEN status = 'resolution_rejected' AND description_attachment_active(record_key) THEN 'user_pasted_description' ELSE status END AS enrichment_status,
                    official_job_url,
                    official_url_status
                FROM job_enrichment_attempts
            ),

            ranked_candidates AS (
                SELECT
                    jobs.exact_posting_key,
                    jobs.canonical_job_key,
                    jobs.duplicate_fingerprint,
                    jobs.record_key,
                    jobs.title,
                    jobs.company_name,
                    jobs.location,
                    jobs.salary_text,
                    CASE
                        WHEN enrichment_attempts.enrichment_status =
                             'resolution_rejected'
                        THEN NULL
                        ELSE jobs.description
                    END AS description,
                    CASE
                        WHEN jobs.description IS NOT NULL
                         AND TRIM(jobs.description) <> ''
                        THEN array_length(
                            regexp_split_to_array(
                                TRIM(jobs.description),
                                '\\s+'
                            )
                        )
                        ELSE 0
                    END AS raw_description_word_count,
                    CASE
                        WHEN description_is_full_jd(jobs.description)
                        THEN true
                        ELSE false
                    END AS description_quality_signals,
                    jobs.source,
                    jobs.apply_url,
                    enrichment_attempts.official_job_url,
                    enrichment_attempts.official_url_status,
                    matches.match_score AS rule_score,
                    matches.search_id,
                    matches.search_title,
                    matches.is_recommended,
                    matches.needs_review,
                    -- One row per observation: its best rule match.
                    ROW_NUMBER() OVER (
                        PARTITION BY jobs.record_key
                        ORDER BY
                            matches.is_recommended DESC,
                            matches.needs_review DESC,
                            matches.match_score DESC,
                            matches.title_score DESC,
                            matches.search_id
                    ) AS match_rank,
                    -- P11: preference within the confirmed posting group; the final
                    -- representative is chosen after the eligibility gates (Python).
                    ROW_NUMBER() OVER (
                        PARTITION BY jobs.posting_group
                        ORDER BY
                            matches.is_recommended DESC,
                            matches.needs_review DESC,
                            matches.match_score DESC,
                            matches.title_score DESC,
                            CASE
                                WHEN jobs.description IS NOT NULL
                                 AND TRIM(jobs.description) <> ''
                                THEN 1
                                ELSE 0
                            END DESC,
                            jobs.description_updated_at DESC NULLS LAST,
                            jobs.discovered_at DESC NULLS LAST,
                            jobs.record_key
                    ) AS group_order,
                    jobs.posting_group
                FROM jobs
                INNER JOIN job_matches AS matches
                    ON jobs.record_key = matches.record_key
                LEFT JOIN existing_scores
                    ON jobs.posting_status_key =
                       existing_scores.posting_status_key
                LEFT JOIN posting_eligibility AS eligibility
                    ON jobs.record_key = eligibility.record_key
                   AND eligibility.resume_hash = ?
                   AND eligibility.prompt_version = ?
                LEFT JOIN enrichment_attempts
                    ON jobs.record_key = enrichment_attempts.record_key
                WHERE existing_scores.posting_status_key IS NULL
                  AND (matches.match_score >= ? OR found_by_board_search(jobs.record_key))
                  AND lower(coalesce(jobs.source, '')) NOT IN (
                      {excluded_job_sources}
                  )
                  AND COALESCE(
                      enrichment_attempts.enrichment_status,
                      ''
                  ) <> 'resolution_rejected'
                  AND jobs.description IS NOT NULL
                  AND TRIM(jobs.description) <> ''
                  AND array_length(
                      regexp_split_to_array(
                          TRIM(jobs.description),
                          '\\s+'
                      )
                  ) >= 80
                  AND description_is_full_jd(jobs.description)
                  AND coalesce(
                      jobs.title_classification,
                      CASE
                          WHEN regexp_matches(
                              lower(coalesce(jobs.title, '')),
                              ?
                          )
                          THEN 'FILTERED_OUT'
                          ELSE 'POSSIBLE_MATCH'
                      END
                  ) <> 'FILTERED_OUT'
                  AND NOT candidate_has_completed(jobs.record_key)
                  AND automatic_status_is_new(jobs.record_key)
                  AND COALESCE(
                      eligibility.decision,
                      'needs_description'
                  ) IN ('eligible', 'needs_description')
                  -- Current normalization overrides the historical screen.
                  -- An old exclusion otherwise remains a scoring hold until
                  -- re-screened; old eligible decisions provide no approval.
                  AND (
                      eligibility.record_key IS NOT NULL
                      OR NOT EXISTS (
                          SELECT 1
                          FROM posting_eligibility AS legacy_eligibility
                          WHERE legacy_eligibility.record_key = jobs.record_key
                            AND legacy_eligibility.resume_hash = ?
                            AND legacy_eligibility.prompt_version = 'v1'
                            AND legacy_eligibility.decision = 'exclude'
                      )
                  )
                {recovery_scope}
            )

            SELECT
                exact_posting_key,
                canonical_job_key,
                duplicate_fingerprint,
                record_key,
                title,
                company_name,
                location,
                salary_text,
                description,
                raw_description_word_count,
                description_quality_signals,
                source,
                apply_url,
                official_job_url,
                official_url_status,
                rule_score,
                search_id,
                search_title,
                posting_group,
                group_order
            FROM ranked_candidates
            WHERE match_rank = 1
            ORDER BY
                rule_score DESC,
                title,
                company_name,
                record_key
            """.format(
                recovery_scope=("AND jobs.record_key IN (SELECT unnest(?))" if record_keys is not None else ""),
                row_key=job_groups.row_key_sql(connection, "raw_jobs.record_key"),
                excluded_job_sources=EXCLUDED_JOB_SOURCES_SQL,
            ),
            [
                resume_hash,
                reuse_any_model,
                model_name,
                prompt_version,
                resume_hash,
                ELIGIBILITY_PROMPT_VERSION,
                minimum_rule_score,
                EXCLUDED_TITLE_SQL_REGEX,
                resume_hash,
            ] + ([list(record_keys)] if record_keys is not None else []),
        )

        columns = [description[0] for description in cursor.description]
        candidates = job_groups.usable(connection, [dict(zip(columns, row)) for row in cursor.fetchall()])
        aliases = _posting_group_aliases(connection, candidates)
        locations = job_locations(connection, [job["record_key"] for job in candidates], resume_hash)

    candidate_residency = configured_residency()
    # Assessment eligibility (not UI visibility): trusted sources, or an
    # unverified job whose own stored description is a FULL_JD.
    assessable = {job["record_key"] for job in filter_assessment_eligible_jobs(candidates)}
    # Few matching skills never stop a target title (user decision, December 24, 2026). A title that asks
    # for something the resume does not show is SKIP without asking the AI (December 29, 2026).
    admitted = {job["record_key"] for job in apply_admission_gate(
        jobs=candidates, resume_hash=resume_hash, include_low_priority=False)}
    scored = admitted | typed_role | {job["record_key"] for job in candidates
                                      if classify_job_title(job["title"]).matched_pattern is not None}
    scored -= {job["record_key"] for job in candidates if job.get("critical_skill_gaps")}
    if skipped is not None:
        # SKIP by title without an AI call (J-12), one per posting group, for the run log (J-07 addition).
        gaps = {}
        for job in candidates:
            if job.get("critical_skill_gaps") and job["record_key"] in assessable:
                gaps.setdefault(job.get("posting_group") or job["record_key"], (job, list(job["critical_skill_gaps"])))
        skipped["title_gap_jobs"] = list(gaps.values())
    blocked = {job["posting_group"] for job in [*candidates, *aliases]
               if job["record_key"] not in typed_role and (
                   _outside_target_title(job) or classify_scoring_title(job["title"]).category == FILTERED_OUT)
               or job_residency(job, candidate_residency).status == INELIGIBLE}
    chosen = _one_eligible_per_posting_group(candidates, assessable & scored, blocked, admitted)
    return _in_location_order(_without_far_jobs(chosen, locations, skipped), locations)[:limit]


def load_residency_closed_jobs() -> list[dict[str, Any]]:
    """New jobs that the residency rules close, each with the sentence that decided it (J-32).

    For the run log only: the queues and the Jobs page read the same rule themselves. A job with a saved score is
    here too, because the queue never looks at it again, and so is one that the Jobs page closes by a description
    that is not scored. Closed jobs, and jobs that a title or board-search filter leaves out, are not.
    """
    from src import closed_jobs
    from src.ats_search import store as board_search
    from src.description_attachment import register_attachment_function
    candidate_residency = configured_residency()
    with get_connection() as connection:
        register_automatic_status_filter(connection)
        register_attachment_function(connection)
        attempts = _has_enrichment_attempts(connection)
        rejected = ("e.status = 'resolution_rejected' AND NOT description_attachment_active(r.record_key)" if attempts
                    else "false")
        cursor = connection.execute(f"""
            SELECT r.record_key, r.title, r.title_classification, r.company_name, r.location, r.source, r.apply_url,
                   CASE WHEN {rejected} THEN NULL ELSE r.description END AS description
            FROM raw_jobs r {"LEFT JOIN job_enrichment_attempts e USING(record_key)" if attempts else ""}
            WHERE automatic_status_is_new(r.record_key) AND coalesce(r.title_classification, '') <> '{FILTERED_OUT}'
              AND lower(coalesce(r.source, '')) NOT IN ({EXCLUDED_JOB_SOURCES_SQL})
            ORDER BY r.company_name, r.title, r.record_key""")
        columns = [description[0] for description in cursor.description]
        jobs = [dict(zip(columns, row)) for row in cursor.fetchall()]
        left_out = closed_jobs.closed_records(connection) | board_search.hidden_records(connection)
    found = []
    for job in jobs:
        if job["record_key"] in left_out or _outside_target_title(job):
            continue
        residency = job_residency(job, candidate_residency)
        if residency.status == INELIGIBLE:
            job.pop("description")
            found.append(dict(job, residency_evidence=residency.evidence))
    return found


def count_cached_canonical_scores(
    resume_hash: str,
    model_name: str | None,
    prompt_version: str = MATCHER_PROMPT_VERSION,
    reuse_any_model: bool = False,
) -> int:
    with get_connection() as connection:
        from src.candidate_assessments import candidate_for_resume, active_assessments
        candidate = candidate_for_resume(connection, resume_hash)
        if candidate:
            return len(active_assessments(connection, candidate))
        _register_posting_associations(connection, has_attempts=_has_enrichment_attempts(connection))
        result = connection.execute(
            """
            WITH jobs AS (
                SELECT
                    raw_jobs.record_key,
                    description_updated_at,
                    local_key AS exact_key
                FROM raw_jobs JOIN posting_associations USING(record_key)
            )

            SELECT COUNT(DISTINCT current_jobs.exact_key)
            FROM resume_job_scores AS scores
            INNER JOIN jobs AS scored_jobs
                ON scores.record_key = scored_jobs.record_key
            INNER JOIN jobs AS current_jobs
                ON scored_jobs.exact_key =
                   current_jobs.exact_key
            WHERE scores.resume_hash = ?
              AND (
                  ? = true
                  OR scores.model_name = ?
              )
              AND coalesce(scores.prompt_version, 'v1') = ?
              AND scores.description_complete = true
              AND scores.scored_at >= coalesce(
                  current_jobs.description_updated_at,
                  TIMESTAMPTZ '1970-01-01 00:00:00+00'
              )
            """,
            [
                resume_hash,
                reuse_any_model,
                model_name,
                prompt_version,
            ],
        ).fetchone()

    return int(result[0]) if result else 0


def count_unscored_candidate_jobs(
    resume_hash: str,
    model_name: str | None,
    minimum_rule_score: int,
    prompt_version: str = MATCHER_PROMPT_VERSION,
    reuse_any_model: bool = False,
) -> int:
    """Count AI-score candidates after cache, status and eligibility filters."""
    return len(
        load_candidate_jobs(
            resume_hash=resume_hash,
            model_name=model_name,
            limit=100000,
            minimum_rule_score=minimum_rule_score,
            prompt_version=prompt_version,
            reuse_any_model=reuse_any_model,
        )
    )


def load_unscreened_job_eligibility_candidates(
    resume_hash: str,
    limit: int,
    prompt_version: str = ELIGIBILITY_PROMPT_VERSION,
    record_keys: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Load one eligible raw row per confirmed posting group for AI screening."""
    initialize_job_eligibility_table()
    from src import job_groups
    job_groups.refresh()

    with get_connection() as connection:
        register_exact_posting_identity_function(connection)
        from src.candidate_assessments import register_completed_filter
        register_completed_filter(connection, resume_hash)
        register_automatic_status_filter(connection)
        _register_eligibility_associations(connection)
        from src.description_attachment import register_attachment_function
        register_attachment_function(connection)
        cursor = connection.execute(
            """
            WITH jobs AS (
                SELECT
                    raw_jobs.*,
                    coalesce(nullif(job_fingerprint, ''), raw_jobs.record_key) AS duplicate_fingerprint,
                    local_key AS exact_posting_key,
                    canonical_key AS canonical_job_key,
                    {row_key} AS posting_status_key,
                    -- P11: one candidate per confirmed P5 posting group.
                    posting_groups.posting_group
                FROM raw_jobs JOIN posting_associations USING(record_key)
                JOIN posting_groups ON posting_groups.record_key = raw_jobs.record_key
            ),

            enrichment_attempts AS (
                SELECT
                    record_key,
                    -- Option B: an active, hash-matching user paste lifts only this scoring restriction.
                    CASE WHEN status = 'resolution_rejected' AND description_attachment_active(record_key) THEN 'user_pasted_description' ELSE status END AS enrichment_status,
                    official_job_url,
                    official_url_status
                FROM job_enrichment_attempts
            ),

            ranked_jobs AS (
                SELECT
                    jobs.exact_posting_key,
                    jobs.canonical_job_key,
                    jobs.duplicate_fingerprint,
                    jobs.record_key,
                    jobs.title,
                    jobs.company_name,
                    jobs.location,
                    jobs.salary_text,
                    CASE
                        WHEN enrichment_attempts.enrichment_status =
                             'resolution_rejected'
                        THEN NULL
                        ELSE jobs.description
                    END AS description,
                    jobs.source,
                    jobs.apply_url,
                    enrichment_attempts.official_job_url,
                    enrichment_attempts.official_url_status,
                    -- P11: preference within the confirmed posting group; the final
                    -- representative is chosen after the eligibility gates (Python).
                    ROW_NUMBER() OVER (
                        PARTITION BY jobs.posting_group
                        ORDER BY
                            CASE
                                WHEN COALESCE(
                                     enrichment_attempts.enrichment_status,
                                     ''
                                ) <> 'resolution_rejected'
                                 AND jobs.description IS NOT NULL
                                 AND TRIM(jobs.description) <> ''
                                THEN 1
                                ELSE 0
                            END DESC,
                            jobs.description_updated_at DESC NULLS LAST,
                            jobs.discovered_at DESC NULLS LAST,
                            jobs.record_key
                    ) AS group_order,
                    jobs.posting_group
                FROM jobs
                LEFT JOIN posting_eligibility AS eligibility
                    ON jobs.record_key = eligibility.record_key
                   AND eligibility.resume_hash = ?
                   AND eligibility.prompt_version = ?
                LEFT JOIN enrichment_attempts
                    ON jobs.record_key = enrichment_attempts.record_key
                WHERE eligibility.record_key IS NULL
                  AND lower(coalesce(jobs.source, '')) NOT IN (
                      {excluded_job_sources}
                  )
                  AND coalesce(
                      jobs.title_classification,
                      CASE
                          WHEN regexp_matches(
                              lower(coalesce(jobs.title, '')),
                              ?
                          )
                          THEN 'FILTERED_OUT'
                          ELSE 'POSSIBLE_MATCH'
                      END
                  ) <> 'FILTERED_OUT'
                  AND NOT candidate_has_completed(jobs.record_key)
                  AND automatic_status_is_new(jobs.record_key)
                {recovery_scope}
            )

            SELECT
                exact_posting_key,
                canonical_job_key,
                duplicate_fingerprint,
                record_key,
                title,
                company_name,
                location,
                salary_text,
                description,
                source,
                apply_url,
                official_job_url,
                official_url_status,
                posting_group,
                group_order
            FROM ranked_jobs
            ORDER BY
                title,
                company_name,
                record_key
            """.format(
                recovery_scope=("AND jobs.record_key IN (SELECT unnest(?))" if record_keys is not None else ""),
                row_key=job_groups.row_key_sql(connection, "raw_jobs.record_key"),
                excluded_job_sources=EXCLUDED_JOB_SOURCES_SQL,
            ),
            [
                resume_hash,
                prompt_version,
                EXCLUDED_TITLE_SQL_REGEX,
            ] + ([list(record_keys)] if record_keys is not None else []),
        )

        columns = [description[0] for description in cursor.description]
        candidates = job_groups.usable(connection, [dict(zip(columns, row)) for row in cursor.fetchall()])
        aliases = _posting_group_aliases(connection, candidates)
        locations = job_locations(connection, [job["record_key"] for job in candidates], resume_hash)

    # Assessment eligibility (not UI visibility): trusted sources, or an
    # unverified job whose own stored description is a FULL_JD.
    assessable = {job["record_key"] for job in filter_assessment_eligible_jobs(candidates)}
    admitted = {job["record_key"] for job in apply_admission_gate(jobs=candidates, resume_hash=resume_hash)}
    apply_admission_gate(jobs=aliases, resume_hash=resume_hash)        # attaches critical gaps only
    blocked = {job["posting_group"] for job in [*candidates, *aliases] if _posting_level_restriction(job)}
    chosen = _one_eligible_per_posting_group(candidates, assessable & admitted, blocked)
    return _in_location_order(_without_far_jobs(chosen, locations), locations)[:limit]


def reviewable_job_metrics(reviewable_jobs: list[dict[str, Any]]) -> dict[str, Any]:
    metrics: dict[str, Any] = {
        "raw_jobs": 0,
        "exact_postings": 0,
        "reviewable_jobs": len(reviewable_jobs),
        "new_jobs": sum(
            1
            for job in reviewable_jobs
            if job.get("application_status", "new") == "new" and not job.get("job_closed")
        ),
        "applied_jobs": sum(
            1
            for job in reviewable_jobs
            if job.get("application_status") == "applied"
        ),
        "removed_jobs": sum(
            1
            for job in reviewable_jobs
            if job.get("application_status") == "removed"
        ),
        "needs_enrichment": sum(
            1
            for job in reviewable_jobs
            if job.get("description_state") == "NEEDS_ENRICHMENT"
        ),
        "full_jd": sum(
            1
            for job in reviewable_jobs
            if job.get("description_state") == "FULL_JD"
        ),
        "partial_jd": sum(
            1
            for job in reviewable_jobs
            if job.get("description_state") == "PARTIAL_JD"
        ),
        "rejected_enrichment": sum(
            1
            for job in reviewable_jobs
            if job.get("description_state") == "ENRICHMENT_REJECTED"
        ),
        "ai_scored": sum(
            1
            for job in reviewable_jobs
            if job.get("ai_score") is not None
        ),
        "ai_score_eligible": 0,
        "enrichment_attempts": {},
    }

    return metrics


def load_pipeline_operation_metrics(
    resume_hash: str | None,
    minimum_rule_score: int,
    reviewable_jobs: list[dict[str, Any]] | None = None,
    unscored_candidates: int | None = None,
) -> dict[str, Any]:
    """Return operations-tab counts from one consistent repository layer."""
    selected_resume_hash = resolve_display_resume_hash(resume_hash)
    if reviewable_jobs is None:
        reviewable_jobs = load_all_jobs(resume_hash=selected_resume_hash)

    metrics = reviewable_job_metrics(reviewable_jobs)

    if unscored_candidates is not None:
        metrics["ai_score_eligible"] = unscored_candidates
    elif selected_resume_hash:
        metrics["ai_score_eligible"] = count_unscored_candidate_jobs(
            resume_hash=selected_resume_hash,
            model_name=None,
            minimum_rule_score=minimum_rule_score,
            reuse_any_model=True,
        )

    with get_connection() as connection:
        register_exact_posting_identity_function(connection)
        raw_result = connection.execute(
            """
            SELECT
                COUNT(*) AS raw_jobs,
                COUNT(
                    DISTINCT exact_posting_identity(
                        source,
                        source_job_id,
                        apply_url,
                        record_key
                    )
                ) AS exact_postings
            FROM raw_jobs
            """
        ).fetchone()

        if raw_result:
            metrics["raw_jobs"] = int(raw_result[0] or 0)
            metrics["exact_postings"] = int(raw_result[1] or 0)

        attempt_rows = connection.execute(
            """
            SELECT status, COUNT(*)
            FROM job_enrichment_attempts
            GROUP BY status
            """
        ).fetchall()

    metrics["enrichment_attempts"] = {
        str(status): int(count)
        for status, count in attempt_rows
    }

    return metrics


def load_recommendations(
    resume_hash: str | None,
) -> list[dict[str, Any]]:
    selected_resume_hash = resolve_display_resume_hash(resume_hash)

    from src.candidate_assessments import candidate_for_resume
    with get_connection() as connection:
        candidate = candidate_for_resume(connection, selected_resume_hash)
    if candidate:
        return [job for job in load_all_jobs(selected_resume_hash) if job.get('ai_score') is not None]

    with get_connection() as connection:
        cursor = connection.execute(
            """
            SELECT
                resume_hash,
                exact_posting_key,
                canonical_job_key,
                canonical_record_key,
                scored_record_key,
                job_title,
                company_name,
                location,
                salary_text,
                source,
                apply_url,
                posted_age_text,
                discovered_at,
                rule_score,
                best_search_title,
                ai_score,
                recommendation,
                confidence,
                title_fit,
                skills_fit,
                experience_fit,
                seniority_fit,
                industry_fit,
                location_fit,
                requirement_matches,
                matching_strengths,
                hard_requirements_missing,
                preferred_qualifications_missing,
                risk_factors,
                summary,
                description_word_count,
                has_incomplete_description,
                ai_model_name,
                ai_prompt_version,
                ai_scored_at,
                ai_score_rank
            FROM analytics.mart_job_recommendations
            WHERE resume_hash = ?
              AND ai_prompt_version = ?
              AND lower(coalesce(source, '')) NOT IN (
                  {excluded_job_sources}
              )
            ORDER BY
                ai_score DESC,
                ai_score_rank
            """.format(
                excluded_job_sources=EXCLUDED_JOB_SOURCES_SQL,
            ),
            [
                selected_resume_hash,
                MATCHER_PROMPT_VERSION,
            ],
        )

        columns = [description[0] for description in cursor.description]
        rows = cursor.fetchall()

    recommendations = [dict(zip(columns, row)) for row in rows]

    for recommendation in recommendations:
        # The mart may still hold the labels of its last build.
        recommendation["recommendation"] = current_label(
            recommendation["ai_score"], recommendation["recommendation"], recommendation.get("risk_factors"))
        recommendation["requirement_matches"] = parse_requirement_matches(
            recommendation.get("requirement_matches")
        )
        recommendation["matching_strengths"] = parse_json_list(
            recommendation.get("matching_strengths")
        )
        recommendation["hard_requirements_missing"] = parse_json_list(
            recommendation.get("hard_requirements_missing")
        )
        recommendation["preferred_qualifications_missing"] = parse_json_list(
            recommendation.get("preferred_qualifications_missing")
        )
        recommendation["risk_factors"] = parse_json_list(
            recommendation.get("risk_factors")
        )

    return recommendations
