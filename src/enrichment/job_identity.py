"""Deterministic identity validation for enriched job pages.

Enrichment may follow redirects or aggregator links. This validator answers a
single question before any description is accepted: is the resolved page the
same job that came from the original email alert?
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

from src.job_title_filter import normalize_job_title


ACCEPT_WITH_COMPANY_THRESHOLD = 0.78
ACCEPT_WITHOUT_COMPANY_THRESHOLD = 0.92
COMPANY_MATCH_THRESHOLD = 0.82
TITLE_REASONABLE_THRESHOLD = 0.68

LEGAL_SUFFIXES = {
    "inc",
    "incorporated",
    "llc",
    "ltd",
    "corp",
    "corporation",
    "company",
    "co",
}

OCCUPATION_PATTERNS: tuple[tuple[str, str], ...] = (
    ("data_center_engineer", r"\bdata cent(?:er|re) engineer\b"),
    ("design_engineer", r"^(?:(?:senior|staff|lead|principal|junior) )?design engineer(?: [iv]+)?$"),
    ("data_engineer", r"\bdata\s+engineer\b"),
    ("analytics_engineer", r"\banalytics\s+engineer\b"),
    (
        "business_intelligence_engineer",
        r"\b(business intelligence|bi)\s+engineer\b",
    ),
    (
        "business_intelligence_developer",
        r"\b(business intelligence|bi)\s+developer\b",
    ),
    ("data_analyst", r"\bdata\s+analyst\b"),
    ("analytics_analyst", r"\banalytics\s+analyst\b"),
    ("software_engineer", r"\bsoftware\s+(engineer|developer)\b"),
    (
        "machine_learning_engineer",
        r"\b(machine learning|ml|ai)\s+engineer\b",
    ),
    ("data_scientist", r"\bdata\s+scientist\b"),
    ("database_administrator", r"\b(database administrator|dba)\b"),
)


@dataclass(frozen=True)
class JobIdentityValidation:
    accepted: bool
    confidence: float
    title_similarity: float | None
    company_similarity: float | None
    occupation_match: bool | None
    reason: str
    location_compatibility: str = "unknown"
    location_reason: str = "authoritative location unavailable"


def description_similarity(original: str | None, resolved: str | None) -> float | None:
    """Formatting-insensitive supporting evidence, excluding generic boilerplate.

    This diagnostic never overrides employer, geography or requisition conflicts.
    Use word shingles to retain order without relying on PDF line wrapping.
    """
    from src.verified_posting_identity import normalize_loose_text
    def shingles(value):
        from html import unescape
        value = unescape(value or '')
        value = re.sub(r'<[^>]+>', ' ', value or '')
        sentences = re.split(r'[.!?;\n]+', value)
        boilerplate = r'equal opportunity|reasonable accommodation|all rights reserved|privacy policy|regardless of race|protected veteran'
        words = normalize_loose_text(' '.join(s for s in sentences if not re.search(boilerplate, s, re.I))).split()
        return {tuple(words[i:i + 4]) for i in range(len(words) - 3)}
    a, b = shingles(original), shingles(resolved)
    if not a or not b:
        return None
    return round(len(a & b) / len(a | b), 4)


def compare_posting_evidence(job, result):
    """Keep current employer-posting verification distinct from historical proof.

    Source listing IDs are never compared to requisition IDs: callers must
    explicitly identify an employer requisition when they possess one.
    """
    old_id = str(job.get('original_requisition_id') or job.get('official_resolved_job_id') or '').strip()
    new_id = str(result.resolved_job_id or '').strip()
    conflict = bool(old_id and new_id and old_id.casefold() != new_id.casefold())
    original = job.get('description') or job.get('raw_description')
    sim = description_similarity(original, result.description)
    matched_id = bool(old_id and new_id and not conflict)
    return dict(original_requisition_id=old_id or None, current_requisition_id=new_id or None,
                requisition_conflict=conflict, description_similarity=sim,
                historical_match=('conflicting_requisition' if conflict else
                                  'explicit_requisition_match' if matched_id else
                                  'description_supported_not_exact_identity' if sim is not None else
                                  'unproven_original_jd_and_requisition_unavailable'),
                description_caution=('material_description_difference' if sim is not None and sim < .35 else None))


def conflicting_requisitions(first, second) -> bool:
    """Two fetched postings that each state a different employer requisition.

    An ID that is only the posting's own number in its URL (an ATS or careers-site
    listing ID) is not a requisition and is never compared.
    """
    def requisition(result):
        value = str(result.resolved_job_id or "").strip().casefold()
        parts = re.split(r"[/?&=#]+", str(result.final_url or "").casefold())
        return "" if value in parts else value
    left, right = requisition(first), requisition(second)
    return bool(left and right and left != right)


def normalize_company_name(value: str | None) -> str:
    if not value:
        return ""

    normalized = unicodedata.normalize("NFKD", value)
    normalized = normalized.casefold()
    normalized = re.sub(r"[^a-z0-9]+", " ", normalized)
    tokens = [
        token
        for token in normalized.split()
        if token not in LEGAL_SUFFIXES
    ]

    return " ".join(tokens)


def employer_name_comparison_key(value: str | None) -> str:
    """``normalize_company_name`` for comparing two employer names, also ignoring diacritics.

    NFKD splits an accented letter into its base letter and a combining mark, and
    ``normalize_company_name`` then turns the mark into a token break ("ŌURA" ->
    "o ura"). Dropping combining marks first makes "ŌURA" and "Oura" both "oura".
    Comparison only: stored keys, registry and alias keys, discovery tokens and
    slugs keep ``normalize_company_name``. Equal names are not ownership evidence.
    """
    decomposed = unicodedata.normalize("NFKD", value or "")
    return normalize_company_name("".join(char for char in decomposed if not unicodedata.combining(char)))


def employer_names_equivalent(left: str | None, right: str | None) -> bool:
    """Exact employer-name agreement, insensitive to case, legal suffixes and diacritics."""
    key = employer_name_comparison_key(left)
    return bool(key) and key == employer_name_comparison_key(right)


def similarity(left: str | None, right: str | None) -> float | None:
    left_text = (left or "").strip()
    right_text = (right or "").strip()

    if not left_text or not right_text:
        return None

    if left_text == right_text:
        return 1.0

    left_tokens = set(left_text.split())
    right_tokens = set(right_text.split())

    if left_tokens and right_tokens:
        token_overlap = len(left_tokens & right_tokens) / max(
            len(left_tokens),
            len(right_tokens),
        )
    else:
        token_overlap = 0.0

    sequence = SequenceMatcher(
        None,
        left_text,
        right_text,
    ).ratio()

    return max(token_overlap, sequence)


def primary_occupation(title: str | None) -> str | None:
    normalized = normalize_job_title(title)

    for occupation, pattern in OCCUPATION_PATTERNS:
        if re.search(pattern, normalized):
            return occupation

    return None


AUTHORITATIVE_LOCATION_SOURCES = {
    "breezy_embedded_position",
    "jobposting_json_ld", "greenhouse_remix_jobPost", "greenhouse_job_board_api", "workday_posting_api",
    # The job site's own data for the exact posting (J-08; src/enrichment/ats/board_postings.py).
    "oracle_requisition_api", "bamboohr_careers_api", "teamtailor_job_feed", "gem_job_board_api",
}
AUTHORITATIVE_CITY_MATCH = "matching authoritative city and state"
US_REGIONS = dict(pair.split(":") for pair in (
    "AL:alabama|AK:alaska|AZ:arizona|AR:arkansas|CA:california|CO:colorado|CT:connecticut|"
    "DE:delaware|DC:district of columbia|FL:florida|GA:georgia|HI:hawaii|ID:idaho|IL:illinois|"
    "IN:indiana|IA:iowa|KS:kansas|KY:kentucky|LA:louisiana|ME:maine|MD:maryland|MA:massachusetts|"
    "MI:michigan|MN:minnesota|MS:mississippi|MO:missouri|MT:montana|NE:nebraska|NV:nevada|"
    "NH:new hampshire|NJ:new jersey|NM:new mexico|NY:new york|NC:north carolina|ND:north dakota|"
    "OH:ohio|OK:oklahoma|OR:oregon|PA:pennsylvania|RI:rhode island|SC:south carolina|"
    "SD:south dakota|TN:tennessee|TX:texas|UT:utah|VT:vermont|VA:virginia|WA:washington|"
    "WV:west virginia|WI:wisconsin|WY:wyoming"
).split("|"))


_LOCATION_SEPARATOR = re.compile(r"[/|;]")
_STATE_BY_LABEL = {label: code for code, name in US_REGIONS.items() for label in (code.lower(), name)}
_STATE_LABEL = "|".join(map(re.escape, _STATE_BY_LABEL))
_CITY_STATE = re.compile(
    rf"\s*(?P<city>[^,]+?),\s*(?P<state>{_STATE_LABEL})"
    r"(?:\s*,\s*(?:United States(?: of America)?|U\.?S\.?A?\.?))?"
    r"(?:\s*\((?:remote|hybrid|on[- ]?site|in[- ]office)\))?\s*",
    re.I,
)
_STATE_FIELD = re.compile(rf",\s*(?:{_STATE_LABEL})\s*(?=,|\(|$)", re.I)


def _city_state(text):
    match = _CITY_STATE.fullmatch(text)
    if not match:
        return None
    state = match["state"]
    # Keep the same uppercase requirement as the existing abbreviation check.
    if len(state) == 2 and not state.isupper():
        return None
    city = " ".join(match["city"].casefold().split())
    return city, _STATE_BY_LABEL[state.casefold()]


def location_compatibility(original, resolved, source):
    """Veto explicit geography conflicts only with independently sourced evidence.

    Bare Remote is never interpreted as US. URL slugs and discovery candidates
    are never authoritative inputs. Unknown geography does not lower scores.
    """
    if source not in AUTHORITATIVE_LOCATION_SOURCES or not resolved:
        return "unknown", "authoritative resolved location unavailable"
    if not original:
        return "unknown", "original posting geography unavailable"
    return _compare_location_statements(original, resolved)


def stated_location_compatibility(original, posting):
    """The same comparison as ``location_compatibility`` between two stored location
    statements, without an authoritative-source requirement.

    P11: only for checking stored observations of one posting against each other,
    so a contradiction can withhold an association. It never establishes a match.
    """
    if not original or not posting or not str(original).strip() or not str(posting).strip():
        return "unknown", "location statement unavailable"
    return _compare_location_statements(original, posting)


def _compare_location_statements(original, resolved):
    originals = _LOCATION_SEPARATOR.split(str(original))
    candidates = _LOCATION_SEPARATOR.split(str(resolved))
    if len(originals) == len(candidates) == 1:
        return _compare_location_options(originals[0], candidates[0])

    # Compare complete alternatives independently. A city in one alternative
    # must never be combined with the state from a different alternative.
    checks = [_compare_location_options(left, right) for left in originals for right in candidates]
    for outcome, reason in checks:
        if reason == AUTHORITATIVE_CITY_MATCH:
            return outcome, reason
    for outcome, reason in checks:
        if outcome == "compatible":
            return outcome, reason
    if any(outcome == "unknown" for outcome, _ in checks):
        return "unknown", "one or more location alternatives lack comparable geography"
    return "mismatch", "authoritative geography conflicts with every location alternative"


# Country names (not two-letter codes, which collide with US state codes; ISO
# codes from structured fields are spelled out at extraction). England,
# Scotland and Wales exclude the US/Australian regions that contain them.
_COUNTRY_PATTERNS = {
    "US": r"\b(united states(?: of america)?|usa|us|u s a?)\b",
    "GB": (r"\b(united kingdom|great britain|gb|uk|u k|scotland|northern ireland)\b"
           r"|(?<!new )\bengland\b|(?<!south )\bwales\b"),
    "CA": r"\bcanada\b", "AU": r"\baustralia\b",
    "HK": r"\bhong kong\b",
    "MX": r"(?<!new )\bmexico\b",
    "IE": r"(?<!northern )\bireland\b", "DE": r"\bgermany\b", "FR": r"\bfrance\b",
    "NL": r"\bnetherlands\b", "ES": r"\bspain\b", "PT": r"\bportugal\b", "PL": r"\bpoland\b",
    "IN": r"\bindia\b", "BR": r"\bbrazil\b", "AR": r"\bargentina\b", "CO": r"\bcolombia\b",
    "PH": r"\bphilippines\b", "SG": r"\bsingapore\b", "NZ": r"\bnew zealand\b", "IL": r"\bisrael\b",
}


def _geography(text, city_state=None):
    raw = str(text)
    folded = unicodedata.normalize("NFKD", raw.casefold())
    plain = "".join(char for char in folded if not unicodedata.combining(char))
    normalized = re.sub(r"[^a-z0-9]+", " ", plain).strip()
    countries = {code for code, pattern in _COUNTRY_PATTERNS.items() if re.search(pattern, normalized)}
    if re.search(r"(?:^|[,;/()]|\s-\s)\s*MX\s*(?=$|[,;/()])", raw):
        countries.add("MX")
    regions = {city_state[1]} if city_state else {
        code for code, name in US_REGIONS.items()
        # Two-letter regions must be comma-delimited, avoiding ordinary words.
        if re.search(r"(?:^|,)\s*" + code + r"(?:\s*(?:[,;/()]|$))", raw)
        or re.search(r"\b" + name + r"\b", normalized)
    }
    if regions:
        countries.add("US")
    elif not countries:
        countries |= _foreign_city_countries(raw)
    remote = bool(re.search(r"\bremote\b", normalized))
    return countries, regions, remote


_WORK_MODE = re.compile(r"\b(?:remote|hybrid|on[- ]?site|in[- ]office|office)\b", re.I)


def _location_parts(text):
    """The comma, dash and bracket separated parts of one location, without work-mode words."""
    parts = re.split(r"[,()\[\]]|\s[-–—]\s|[–—]", str(text or ""))
    return [part for part in (" ".join(_WORK_MODE.sub(" ", part).split()) for part in parts) if part]


def _foreign_city_countries(text) -> set[str]:
    """Countries of major foreign cities named without a country ("Tel Aviv", "Shenzhen")."""
    from src.geography.world_cities import country_of_city
    return {country for country in map(country_of_city, _location_parts(text)) if country}


def _us_place_alone(text) -> bool:
    """A location that is only the name of a US Census place or metro area ("Somerville",
    "Greater Boston Area"), with no state, country or work mode, and not a major foreign city."""
    from src.geography import us_metro
    from src.geography.world_cities import country_of_city
    text = str(text or "").strip()
    if not text or _WORK_MODE.search(text) or "," in text or country_of_city(text):
        return False
    try:
        return bool(us_metro.place_states(text) or us_metro.cbsa_for_metro_label(text))
    except Exception:
        return False


def _countries(text) -> set[str]:
    """Countries named or implied (US states) by any location alternative."""
    countries: set[str] = set()
    for option in _LOCATION_SEPARATOR.split(str(text or "")):
        countries |= _geography(option, _city_state(option))[0]
    return countries


def _compare_location_options(original, resolved):
    original_city, resolved_city = _city_state(original), _city_state(resolved)
    # Unsupported alternative formats do not reliably bind each city to its
    # state. Do not infer coverage by taking an arbitrary first city.
    if any(not pair and (len(_STATE_FIELD.findall(text)) > 1 or re.search(r"\bor\b", text, re.I))
           for text, pair in ((original, original_city), (resolved, resolved_city))):
        return "unknown", "location alternatives cannot be safely separated"

    oc, os, remote_original = _geography(original, original_city)
    rc, rs, remote_resolved = _geography(resolved, resolved_city)
    if oc and rc and not oc.intersection(rc):
        return "mismatch", "authoritative country conflicts with original posting geography"
    # A US alert never matches a posting outside the US, also when it names only a US city.
    if not oc and rc and "US" not in rc and _us_place_alone(original):
        return "mismatch", "original posting names a US place; authoritative location is outside the US"
    if remote_original and not oc:
        if rc == {"US"} and remote_resolved:
            return "compatible", "remote posting with authoritative US remote scope"
        return "unknown", "original Remote has no country scope; geographic identity unproven"
    if oc and rc and oc.intersection(rc) and remote_resolved:
        return "compatible", "remote scope includes original posting country"
    if os and rs and not os.intersection(rs):
        return "mismatch", "authoritative US state conflicts with original posting geography"
    if os and rs and os.intersection(rs):
        # Bay Area is a regional label in Board API results, not a city.
        if original_city and resolved_city and not any(
                re.search(r"\bbay area\b", pair[0]) for pair in (original_city, resolved_city)):
            if original_city == resolved_city:
                return "compatible", AUTHORITATIVE_CITY_MATCH
            return "mismatch", "authoritative city conflicts with original posting geography"
        return "unknown", "same state; city identity not established"
    if oc and rc and oc.intersection(rc):
        return "compatible", "authoritative country includes original posting country"
    return "unknown", "insufficient geographic scope to establish compatibility"


# Explicit location/eligibility statements in the resolved posting's own text.
# Each requires a job-scoped subject or a labelled field; employer offices,
# headquarters, benefits and other incidental country mentions do not match.
_PLACE = r"(?P<place>.{2,120})"
_LOCATION_STATEMENTS = tuple(re.compile(pattern, re.I) for pattern in (
    # "open to candidates residing in Canada", "available to applicants in the US or Canada"
    r"\b(?:open|available|limited|restricted)\s+(?:only\s+)?to\s+(?:candidates|applicants|"
    r"individuals|people|residents|those|anyone|talent)\s+(?:who\s+(?:reside|live|are\s+(?:based|"
    r"located|living|residing))\s+|(?:residing|located|based|living)\s+)?(?:in|within)\s+" + _PLACE,
    # "candidates must reside in the UK", "you must be based in Canada"
    r"\b(?:candidates|applicants|you)\s+must\s+(?:currently\s+)?(?:reside|live|be\s+(?:located|"
    r"based|residing|living))\s+(?:in|within)\s+" + _PLACE,
    # "This role is based in the UK", "The position is remote within Canada"
    r"\b(?:this|the)\s+(?:role|position|job|opportunity)\s+is\s+(?:an?\s+)?(?:fully\s+|100%\s+)?"
    r"(?:(?:remote|hybrid)\s+)?(?:(?:role|position)\s+)?(?:based|located|remote|open)\s+"
    r"(?:in|within|across)\s+" + _PLACE,
    # "a UK-based role", "Canada-based Senior Data Engineer" (not "UK-based company")
    r"\b(?P<place>united\s+states|united\s+kingdom|new\s+zealand|[a-z]+)[ -]based\s+(?:(?:remote|"
    r"hybrid|full[- ]time|senior|lead|staff|principal)\s+)*(?:role|position|job|opportunity|"
    r"candidates?|applicants?|hire|contractor|(?:\w+\s+){0,2}(?:engineer|developer|analyst|"
    r"scientist|architect))\b",
    # A labelled posting field line: "Location: Remote (UK)" (not "Office location: ...")
    r"^\s*(?:job\s+)?locations?\s*[:–-]\s*" + _PLACE,
))
# A place ends where a new clause starts ("... in Canada and must travel to New York",
# "... in the UK supporting customers in the US").
_PLACE_END = re.compile(r"\b(?:who|with|for|while|where|to|and\s+(?:must|will|be|are|is|able|willing|"
                        r"have|has|travel|commute|work)|support\w*|serv\w*|work\w*|join\w*|help\w*|"
                        r"partner\w*|collaborat\w*|travel\w*|commut\w*|report\w*)\b", re.I)
# Alternatives inside a place: "the US, Canada or Mexico", "Remote - US", "Austin, TX".
_PLACE_ALTERNATIVE = re.compile(r"\s*(?:,\s*(?:and|or)\b|,|;|/|&|\s[-–—]\s|[–—]|"
                                r"\band\b|\bor\b)\s*", re.I)
_US_REGION_NAME = re.compile(r"(?:" + "|".join(US_REGIONS.values()) + r")\b")
_STATEMENT_NEGATION = re.compile(r"\b(?:not|cannot|can't|unable|excluding|except|outside)\b", re.I)


def _names_place_first(text):
    """True when ``text`` starts with a country or a US state name or code."""
    if re.match(r"[A-Z]{2}\b", text) and text[:2] in US_REGIONS:
        return True
    folded = unicodedata.normalize("NFKD", text.casefold())
    plain = re.sub(r"[^a-z0-9]+", " ", "".join(c for c in folded if not unicodedata.combining(c))).strip()
    return bool(_US_REGION_NAME.match(plain)) or any(
        re.match("(?:" + pattern + ")", plain) for pattern in _COUNTRY_PATTERNS.values())


def _statement_countries(place):
    """Countries a statement's place names, excluding trailing incidental text.

    The lowercase pronoun "us" is not the country ("join us today"). After the
    first alternative, each further alternative must itself start with a
    country or US state ("the US or the UK"); otherwise the place has ended
    ("the UK and supports customers in California").
    """
    place = re.sub(r"\bus\b", " ", _PLACE_END.split(place, 1)[0])
    countries: set[str] = set()
    for index, part in enumerate(_PLACE_ALTERNATIVE.split(place)):
        part = re.sub(r"^(?:the|either)\s+", "", part.strip(), flags=re.I)
        if not part:
            continue
        if index and not _names_place_first(part):
            break
        countries |= _countries(part)
    return countries


def posting_location_statement(description: str | None) -> set[str]:
    """Countries an explicit statement in the posting restricts the job to.

    Empty when the posting makes no such statement (unknown, not a match).
    Negated statements ("not open to candidates in Canada") are ignored.
    """
    text = re.sub(r"\bU\.\s?S\.(?:\s?A\.)?", "US", str(description or ""))
    text = re.sub(r"\bU\.\s?K\.", "UK", text)
    countries: set[str] = set()
    for segment in re.split(r"[.!?;\n]+", text):
        if _STATEMENT_NEGATION.search(segment):
            continue
        for pattern in _LOCATION_STATEMENTS:
            for match in pattern.finditer(segment):
                countries |= _statement_countries(match["place"])
    return countries


def geographic_compatibility(original, resolved, source, description=None, original_description=None):
    """``location_compatibility`` plus explicit location statements in the posting.

    The original alert's geography is compared with the RESOLVED posting's own
    evidence: structured authoritative fields, then explicit statements in its
    text. A statement can veto a conflicting country, or establish country
    compatibility when structured fields give no country. A bare Remote alert
    has no country, so it is never compared.

    ``disputed``: the posting's structured country and its explicit statement
    contradict each other. Neither source is preferred and nothing is concluded
    about the job itself; the candidate simply cannot be associated
    automatically. Missing evidence is ``unknown``, never ``disputed``.
    """
    status, reason = location_compatibility(original, resolved, source)
    if status == "mismatch" and _remote_us_overrides_office(original, resolved, description, original_description):
        return "compatible", "remote in the US by the role's own text; the city named is the office it reports to"
    statement = posting_location_statement(description)
    if status == "mismatch" or not statement:
        return status, reason
    structured = _countries(resolved) if source in AUTHORITATIVE_LOCATION_SOURCES and resolved else set()
    listed = ", ".join(sorted(statement))
    if structured and not structured & statement:
        return "disputed", (f"structured location ({', '.join(sorted(structured))}) contradicts posting "
                            f"location statement ({listed}); geographic identity disputed")
    original_countries = _countries(original)
    if not original_countries:
        return status, reason
    if not original_countries & statement:
        return "mismatch", (f"posting location statement limits the role to {listed}, "
                            "conflicting with original posting geography")
    if not structured:
        return "compatible", f"posting location statement ({listed}) includes original posting country"
    return status, reason


def _remote_us_overrides_office(original, resolved, description, original_description) -> bool:
    """A US city or state conflict does not count when either role's own text says it can be
    done from anywhere in the US (user decision, December 23, 2026). A country conflict does."""
    if not _alert_is_us(original) or _countries(resolved) - {"US"}:
        return False
    return (_remote_in_us_by_text(resolved, description)
            or _remote_in_us_by_text(original, original_description))


def validate_job_identity(
    original_title: str | None,
    original_company: str | None,
    resolved_title: str | None,
    resolved_company: str | None,
    original_location: str | None = None,
    resolved_location: str | None = None,
    resolved_location_source: str | None = None,
    trusted_original_posting_key: str | None = None,
    resolved_posting_key: str | None = None,
    company_aliases=(),
    resolved_description: str | None = None,
    original_description: str | None = None,
) -> JobIdentityValidation:
    """``company_aliases``: normalized aliases INDEPENDENTLY established for the
    original employer (P1c-2 registry). An exact alias satisfies the company
    component only; title, location and other checks and the general company
    similarity threshold are unchanged. Never fuzzy.

    ``resolved_description``: the resolved posting's own text, read only for
    explicit location statements (``geographic_compatibility``)."""
    location_status, location_reason = geographic_compatibility(
        original_location, resolved_location, resolved_location_source, resolved_description,
        original_description,
    )

    original_title, resolved_title = title_without_extras(original_title), title_without_extras(resolved_title)
    normalized_original_title = normalize_job_title(original_title)
    normalized_resolved_title = normalize_job_title(resolved_title)
    normalized_original_company = normalize_company_name(original_company)
    normalized_resolved_company = normalize_company_name(resolved_company)

    title_similarity = similarity(
        normalized_original_title,
        normalized_resolved_title,
    )
    company_similarity = similarity(
        normalized_original_company,
        normalized_resolved_company,
    )
    # Diacritics must not lower the score ("ŌURA" vs "Oura"), consistent with the
    # exact ATS company rule (ats_company_agrees). Identical without combining marks.
    folded_company_similarity = similarity(
        employer_name_comparison_key(original_company),
        employer_name_comparison_key(resolved_company),
    )
    if folded_company_similarity is not None and (
            company_similarity is None or folded_company_similarity > company_similarity):
        company_similarity = folded_company_similarity
    if normalized_resolved_company and normalized_resolved_company in set(company_aliases or ()):
        company_similarity = 1.0   # exact, independently established alias

    original_occupation = primary_occupation(original_title)
    resolved_occupation = primary_occupation(resolved_title)
    occupation_match = None

    if original_occupation and resolved_occupation:
        occupation_match = original_occupation == resolved_occupation

    reasons: list[str] = []

    if title_similarity is None:
        reasons.append("resolved title missing")
    elif title_similarity < TITLE_REASONABLE_THRESHOLD:
        reasons.append("title mismatch")

    company_available = bool(
        normalized_original_company
        and normalized_resolved_company
    )

    if company_available:
        if (
            company_similarity is None
            or company_similarity < COMPANY_MATCH_THRESHOLD
        ):
            reasons.append("company mismatch")
    else:
        reasons.append("company unavailable")

    if occupation_match is False:
        reasons.append("primary occupation mismatch")

    if company_available:
        confidence = (
            (title_similarity or 0.0) * 0.45
            + (company_similarity or 0.0) * 0.45
            + (0.10 if occupation_match is not False else 0.0)
        )
        accepted = (
            confidence >= ACCEPT_WITH_COMPANY_THRESHOLD
            and "company mismatch" not in reasons
            and "primary occupation mismatch" not in reasons
            and "title mismatch" not in reasons
        )
    else:
        exact_posting_proof = bool(
            trusted_original_posting_key
            and resolved_posting_key
            and trusted_original_posting_key == resolved_posting_key
        )
        confidence = (
            (title_similarity or 0.0) * (0.75 if exact_posting_proof else 0.45)
            + (0.10 if occupation_match is not False else 0.0)
        )
        accepted = (
            exact_posting_proof
            and title_similarity is not None
            and title_similarity >= ACCEPT_WITHOUT_COMPANY_THRESHOLD
            and "primary occupation mismatch" not in reasons
        )
        if not exact_posting_proof:
            reasons.append("independent same-posting proof unavailable")

    if location_status == "mismatch":
        accepted = False
        reasons.append("location mismatch: " + location_reason)
    elif location_status == "disputed":
        # Not a conclusion about the job: only automatic association is withheld.
        accepted = False
        reasons.append("location disputed: " + location_reason)

    if accepted:
        reason = ("identity accepted" if company_available else
                  "identity accepted with trusted exact posting proof; company unavailable")
    else:
        reason = "; ".join(reasons) or "identity confidence below threshold"

    return JobIdentityValidation(
        accepted=accepted,
        confidence=round(confidence, 4),
        title_similarity=(
            None
            if title_similarity is None
            else round(title_similarity, 4)
        ),
        company_similarity=(
            None
            if company_similarity is None
            else round(company_similarity, 4)
        ),
        occupation_match=occupation_match,
        reason=reason,
        location_compatibility=location_status,
        location_reason=location_reason,
    )


# Extras that are not part of the job's name (user decision, December 24, 2026): a work mode
# before a bar ("Remote | Data Engineer") and pay ("— $140,000–$180,000/year", "$60–$120/hour").
_TITLE_MODE_PREFIX = re.compile(r"^\s*(?:fully\s+)?(?:remote|hybrid|on[- ]?site|onsite|in[- ]office)\s*[|:]\s*", re.I)
_TITLE_PAY = re.compile(
    r"\s*[-–—,|(]?\s*(?:USD\s*)?\$\s?\d[\d,.]*\s*[kKmM]?(?:\s*(?:[-–—]|to)\s*\$?\s?\d[\d,.]*\s*[kKmM]?)?"
    r"(?:\s*(?:/|per)\s*(?:year|yr|annum|hour|hr|month|mo|week|day))?(?:\s+equivalent)?\s*\)?", re.I)


def title_without_extras(title) -> str:
    """The job's name without a work-mode prefix or pay, for matching only (stored titles keep them)."""
    text = _TITLE_MODE_PREFIX.sub("", str(title or ""))
    text = _TITLE_PAY.sub(" ", text)
    return re.sub(r"\s*[-–—|,]\s*$", "", " ".join(text.split())).strip()


# Guessed job boards (user decision, December 23, 2026). A board address guessed from the
# company name, not published by the employer, can belong to another company with the same
# name. A posting on it is accepted only when the title has the same main words and the
# location is confirmed, unless the alert's own full description is nearly the same.
GUESSED_BOARD_DESCRIPTION_SIMILARITY = 0.8
_TITLE_VARIANTS = (
    (r"\bsnr\b", "senior"), (r"\b(?:eng|engr)\b", "engineer"), (r"\bmgr\b", "manager"),
    (r"\bdev\b", "developer"), (r"\bassoc\b", "associate"), (r"\bml\b", "machine learning"),
    (r"\b1\b", "i"), (r"\b2\b", "ii"), (r"\b3\b", "iii"), (r"\b4\b", "iv"), (r"\b5\b", "v"),
)
_TITLE_NOISE = re.compile(r"\b(?:full[- ]?time|on[- ]?site|in[- ]office|remote|hybrid|onsite|"
                          r"united states|usa|us)\b")
_TITLE_FILLER = frozenset({"and", "of", "the", "a", "an", "for", "in", "at", "to", "with"})


def title_main_words(title, locations=()) -> frozenset:
    """Words that name the job: seniority, field and role. Sr/Senior, BI/Business
    Intelligence and similar variants are the same word; filler, work mode, requisition
    numbers and words of the job's own locations are not counted."""
    text = normalize_job_title(title_without_extras(title))
    text = re.sub(r"[-'’+]", " ", text)
    for pattern, replacement in _TITLE_VARIANTS:
        text = re.sub(pattern, replacement, text)
    text = _TITLE_NOISE.sub(" ", text)
    place_words = {word for location in locations for word in re.findall(r"[a-z]+", str(location or "").casefold())
                   if len(word) > 1}
    return frozenset(word for word in text.split()
                     if word not in _TITLE_FILLER and word not in place_words
                     and not re.fullmatch(r"[a-z]*\d{3,}[a-z0-9]*", word))


def same_title_main_words(original, resolved, locations=()) -> bool:
    left, right = title_main_words(original, locations), title_main_words(resolved, locations)
    return bool(left) and left == right


def _confirmed_location_option(original, resolved):
    """Same city, state or metro, or both remote in the same country."""
    from src.geography import us_metro
    status, reason = _compare_location_options(original, resolved)
    if status == "mismatch":
        return False
    if reason in (AUTHORITATIVE_CITY_MATCH, "same state; city identity not established"):
        return True
    left_pair, right_pair = _city_state(original), _city_state(resolved)
    left_countries, _, left_remote = _geography(original, left_pair)
    right_countries, _, right_remote = _geography(resolved, right_pair)
    if left_remote and right_remote:
        return bool(left_countries & right_countries)
    if left_remote or right_remote:
        return False
    # A city named alone on one side: the same Census place in the other side's state,
    # or the same metro area.
    for alone, pair in ((original, right_pair), (resolved, left_pair)):
        if pair and _us_place_alone(alone):
            if us_metro.normalize_place(alone) == pair[0] and pair[1] in us_metro.place_states(alone):
                return True
            metro = us_metro.cbsa_for_metro_label(alone)
            if metro and metro == us_metro.cbsa_for_place(*pair):
                return True
    if not left_pair and not right_pair and _us_place_alone(original):
        return us_metro.normalize_place(original) == us_metro.normalize_place(resolved)
    return False


_US_ONLY = re.compile(r"(?:united states(?: of america)?|usa|us|u s a?)", re.I)


def _anchor(text):
    """(city, states) a location names: "City, ST", or a US Census place alone."""
    from src.geography import us_metro
    pair = _city_state(text)
    if pair:
        return pair[0], {pair[1]}
    if _us_place_alone(text):
        return us_metro.normalize_place(text), set(us_metro.place_states(text))
    return None


def _names_city(text, city, states) -> bool:
    """The other location names this city in one of these states: "Dallas, Texas" inside a list
    of locations, or the city alone beside only the country ("US - Dallas")."""
    from src.geography import us_metro
    parts = [us_metro.normalize_place(_WORK_MODE.sub(" ", part)) for part in re.split(r"[,;|/()]|\s[-–—]\s", text)]
    parts = [part for part in parts if part]
    labels = {label for state in states for label in (state.casefold(), US_REGIONS[state])}
    if any(left == city and right in labels for left, right in zip(parts, parts[1:])):
        return True
    places = [part for part in parts if not _US_ONLY.fullmatch(part)]
    return places == [city] and len(parts) > 1 and bool(states & set(us_metro.place_states(city)))


def location_confirmed(original, resolved, source, description=None) -> tuple[bool, str]:
    """True when the posting's own location confirms the alert's. Unknown is not a match."""
    from html import unescape
    if source not in AUTHORITATIVE_LOCATION_SOURCES or not resolved or not str(resolved).strip():
        return False, "posting location unknown"
    if not original or not str(original).strip():
        return False, "alert location unknown"
    original, resolved = unescape(str(original)).strip(), unescape(str(resolved)).strip()
    status, reason = geographic_compatibility(original, resolved, source, description)
    if status in ("mismatch", "disputed"):
        return False, reason
    if any(_confirmed_location_option(left.strip(), right.strip())
           for left in _LOCATION_SEPARATOR.split(original)
           for right in _LOCATION_SEPARATOR.split(resolved)):
        return True, "location confirmed"
    for anchor_text, other in ((original, resolved), (resolved, original)):
        anchor = _anchor(anchor_text)
        if anchor and anchor[1] and _names_city(other, *anchor):
            return True, "location confirmed"
    return False, f"not the same city, state or metro ({original} / {resolved})"


_COUNTRY_ONLY_US = re.compile(r"(?:united states(?: of america)?|usa|us|u s a?)", re.I)
_ON_SITE_ONLY = re.compile(
    r"\b(?:100%|fully|entirely|exclusively)\s+(?:on[- ]?site|in[- ]office|in[- ]person)\b"
    r"|\b(?:on[- ]?site|in[- ]office|in[- ]person)\s+only\b|\bnot\s+(?:a\s+)?remote\b|\bno\s+remote\b"
    r"|\bthis\s+(?:role|position|job)\s+is\s+(?:an?\s+)?(?:fully\s+)?on[- ]?site\b", re.I)


# Remote work stated in a role's text (user decisions, December 23, 2026). Two levels:
# STRONG: the role can be done from any location or anywhere in the US, or the role itself is
#   fully remote. Only STRONG can set aside a different US city or state, or make a job remote.
# WEAK: every other mention (options, permitted, eligible, flexible, stipends, some days, as
#   needed, a number of days or weeks, other people's work). A sentence that also offers office
#   or hybrid work is WEAK.
_US_DOTS = re.compile(r"\bU\.\s?S\b\.?(?:\s?A\b\.?)?")
_REMOTE_WORDS = r"(?:remote(?:ly)?|telecommut\w*|telework\w*|work(?:ing)?[- ]from[- ](?:home|anywhere))"
_US = r"(?:the\s+)?(?:US|USA|United\s+States(?:\s+of\s+America)?)"
_STRONG_ANYWHERE = re.compile(
    rf"\b(?:work|telecommut\w*|telework\w*|remote(?:ly)?|live|reside|based)\b[^.]{{0,40}}?"
    rf"\b(?:from|in|at)\s+(?:any\s+location|anywhere)\s+(?:in|within|across)\s+{_US}\b", re.I)
_STRONG_FULLY = re.compile(
    rf"\b(?:100\s*%|fully|entirely|completely|100\s+percent)\s+{_REMOTE_WORDS}\b"
    rf"(?!\s+(?:company|team|organi[sz]ation|culture|workforce|environment|first|employer))"
    rf"|\bthis\s+is\s+an?\s+(?:fully\s+|100\s*%\s+)?{_REMOTE_WORDS}\s+(?:position|role|job|opportunity)\b"
    rf"|\bthis\s+(?:position|role|job)\s+is\s+(?:an?\s+)?(?:fully\s+|100\s*%\s+)?{_REMOTE_WORDS}"
    rf"(?:\s+(?:position|role|job))?\s*(?:$|[,(]|\band\b|\bwithin\b|\bin\b)", re.I)
_WEAK = re.compile(
    r"\b(?:options?|permitted|eligib\w*|flexib\w*|stipends?|allowances?|reimburse\w*|as\s+needed"
    r"|some\s+(?:week)?days|weekdays?|(?:\d+|one|two|three|four|five|six)\s+(?:days?|weeks?)"
    r"|weeks?\s+(?:a|per)\s+year|days?\s+(?:a|per)\s+week|customers?|clients?|users?"
    r"|office|hybrid|on[- ]?site|in[- ]person|not|cannot|can't|isn't|unavailable|ineligible)\b", re.I)


# "Eligible for fully remote work from any location in the United States" says where the role can
# be done (Manulife). "Eligible" alone ("telework eligible") stays WEAK.
_ELIGIBLE_ANYWHERE = re.compile(
    rf"\beligible\s+for\s+(?=(?:100\s*%|fully|entirely|completely)\s+{_REMOTE_WORDS}\b[^.]{{0,40}}?"
    rf"\bfrom\s+(?:any\s+location|anywhere)\s+(?:in|within|across)\s+{_US}\b)", re.I)


def remote_work_level(sentence) -> str | None:
    """'strong', 'weak' or None (no mention of remote work) for one sentence."""
    text = _ELIGIBLE_ANYWHERE.sub("", re.sub(_US_DOTS, "US", str(sentence or "")))
    strong = _STRONG_ANYWHERE.search(text) or _STRONG_FULLY.search(text)
    if strong and not _WEAK.search(text):
        return "strong"
    if strong or re.search(rf"\b{_REMOTE_WORDS}\b", text, re.I):
        return "weak"
    return None


def _sentences(description):
    text = re.sub(_US_DOTS, "US", str(description or ""))
    # A period ends a sentence unless it sits between two digits ("3.5 years").
    return [part for part in re.split(r"[!?;\n]+|(?<!\d)\.|\.(?!\d)|:\s", text) if part.strip()]


def remote_work_statement(description) -> set[str] | None:
    """Countries a STRONG statement that this role is remote names; empty when it names none;
    None when the text has no STRONG statement. WEAK mentions never count.

    "Telecommuting Optional - May work from any location in the U.S." is remote in the US. An
    address the role "reports to" beside it is the reporting office, not where the work is.
    """
    found = None
    for sentence in _sentences(description):
        if remote_work_level(sentence) != "strong":
            continue
        found = set() if found is None else found
        if re.search(rf"\b(?:in|within|across)\s+{_US}\b", sentence, re.I):
            found.add("US")
        for match in _REMOTE_SCOPE.finditer(sentence):
            found |= _statement_countries(match["place"])
    return found


_REMOTE_SCOPE = re.compile(r"\b(?:in|within|across)\s+(?:the\s+)?(?P<place>.{2,60})", re.I)


def _remote_in_us_by_text(location, description) -> bool:
    """The role's text says it can be done remotely, in the US or with no country named, and its
    location names no other country."""
    scope = remote_work_statement(description)
    if scope is None:
        return False
    if scope:
        return "US" in scope
    countries = _countries(location)
    return not countries or "US" in countries


def _alert_says_only_us_or_remote(text) -> bool:
    """"US", "United States", "Remote", "United States (Remote)": no state, city or other country."""
    from src.geography.world_cities import fold
    rest = fold(_WORK_MODE.sub(" ", str(text or "")))
    return not rest or bool(_COUNTRY_ONLY_US.fullmatch(rest))


def _alert_is_us(text) -> bool:
    return "US" in _countries(text) or _us_place_alone(text) or _alert_says_only_us_or_remote(text)


def _remote_alternatives(text):
    """The posting's remote places: each ';', '/' or '|' alternative that says remote."""
    return [option for option in _LOCATION_SEPARATOR.split(str(text)) if re.search(r"\bremote\b", option, re.I)]


def _remote_in_us(posting) -> bool:
    """Remote in the US, remote with no country named, or remote across the Americas."""
    for option in _remote_alternatives(posting):
        countries = _geography(option)[0]
        if not countries or "US" in countries or re.search(r"\bamericas\b", option, re.I):
            return True
    return False


def _in_us(posting, description) -> bool:
    return "US" in _countries(posting) or "US" in posting_location_statement(description)


def _on_site_only(posting, description) -> bool:
    text = str(posting or "")
    said_on_site = re.search(r"\b(?:on[- ]?site|onsite|in[- ]office)\b", text, re.I) and not re.search(
        r"\b(?:remote|hybrid)\b", text, re.I)
    return bool(said_on_site or _ON_SITE_ONLY.search(str(description or "")))


def _city_name(text):
    """The city a single location names: "La Jolla, CA" and "La Jolla" both name "la jolla"."""
    from src.geography.world_cities import fold
    pair = _city_state(text)
    if pair:
        return fold(pair[0])
    parts = _location_parts(text)
    if not parts or _alert_says_only_us_or_remote(text):
        return None
    first = fold(parts[0])
    return None if not first or _COUNTRY_ONLY_US.fullmatch(first) or first in {
        name.casefold() for name in US_REGIONS.values()} else first


def _abroad_with_country(posting, description):
    """The posting's location with its real countries named, when it lies outside the US."""
    from src.geography.world_cities import COUNTRY_NAMES
    countries = _countries(posting)
    if not countries or "US" in countries:
        return None
    named = sorted(countries | posting_location_statement(description),
                   key=lambda code: (code == "US", COUNTRY_NAMES.get(code, code)))
    return f"{posting} (countries: {', '.join(COUNTRY_NAMES.get(code, code) for code in named)})"


def guessed_board_location(original, resolved, source, description=None,
                           original_description=None) -> tuple[str, str | None]:
    """('', location to save) when a guessed board's posting is in the alert's place, else (reason, None).

    User decisions, December 23, 2026. Accepted: the same city, state or metro; both remote in the
    same country; a posting remote in the US, remote without a country or across the Americas,
    for any US alert, "US" or "Remote"; an alert of only "US" or "Remote" and a posting in the US
    that is not on-site only; the same city name. An alert of only "Remote" and a posting abroad
    with the same title is the right posting: its real location and countries are saved. Not
    accepted: no location on either side, or a different US city with no remote option. A US
    alert never matches a posting abroad (``geographic_compatibility``).
    """
    from html import unescape
    if source not in AUTHORITATIVE_LOCATION_SOURCES or not resolved or not str(resolved).strip():
        return "posting location unknown", None
    if not original or not str(original).strip():
        return "alert location unknown", None
    original, resolved = unescape(str(original)).strip(), unescape(str(resolved)).strip()
    # A role whose text says it can be done from anywhere in the US is remote in the US; the
    # city it names is then only the office it reports to (rule 1, and rule 2 for the alert).
    posting_remote_us = _remote_in_us_by_text(resolved, description)
    alert_remote_us = _alert_is_us(original) and _remote_in_us_by_text(original, original_description)
    if posting_remote_us and (_alert_is_us(original) or alert_remote_us):
        return "", resolved
    if alert_remote_us and _in_us(resolved, description) and not _on_site_only(resolved, description):
        return "", resolved
    status, reason = geographic_compatibility(original, resolved, source, description)
    if status in ("mismatch", "disputed"):
        return reason, None
    if location_confirmed(original, resolved, source, description)[0]:
        return "", resolved
    if re.fullmatch(r"remote", original.strip(), re.I):
        abroad = _abroad_with_country(resolved, description)
        if abroad:
            return "", abroad
    if _alert_is_us(original) and _remote_in_us(resolved):
        return "", resolved
    if (_alert_says_only_us_or_remote(original) and _in_us(resolved, description)
            and not _on_site_only(resolved, description)):
        return "", resolved
    names = {_city_name(option) for option in _LOCATION_SEPARATOR.split(resolved)} - {None}
    if any(_city_name(option) in names for option in _LOCATION_SEPARATOR.split(original)):
        return "", resolved
    return f"not the same city, state or metro, and no remote option in the US ({original} / {resolved})", None


def guessed_board_decision(*, original_title, original_company, original_location, original_description,
                           resolved_title, resolved_company_agrees, resolved_location,
                           resolved_location_source, resolved_description) -> tuple[str, str | None]:
    """('', location to save) when a posting on a guessed board is this job, else (reason, None)."""
    from src.description_quality import MINIMUM_FULL_DESCRIPTION_WORDS
    if not resolved_company_agrees:
        return f"guessed job board: the company on the posting is not {original_company}", None
    if len(str(original_description or "").split()) >= MINIMUM_FULL_DESCRIPTION_WORDS:
        alike = description_similarity(original_description, resolved_description)
        if alike is not None and alike >= GUESSED_BOARD_DESCRIPTION_SIMILARITY:
            return "", resolved_location
    if not same_title_main_words(original_title, resolved_title, (original_location, resolved_location)):
        return f"guessed job board: title main words differ ({original_title} / {resolved_title})", None
    reason, saved = guessed_board_location(original_location, resolved_location, resolved_location_source,
                                           resolved_description, original_description)
    if reason:
        return f"guessed job board: location not confirmed: {reason}", None
    return "", saved
