"""Conservative residency evidence for scoring and application recommendations."""
from dataclasses import astuple, dataclass
from functools import lru_cache
import json
import re

from src.config_loader import load_searches
from src.enrichment.job_identity import US_REGIONS
from src.text_results import TextResults, digest

ELIGIBLE = "ELIGIBLE"
INELIGIBLE = "INELIGIBLE"
UNKNOWN = "UNKNOWN"

_COUNTRIES = {
    "us": "US", "usa": "US", "united states": "US", "united states of america": "US",
    "uk": "GB", "united kingdom": "GB", "great britain": "GB",
    "canada": "Canada", "europe": "Europe", "european union": "EU",
    "australia": "Australia", "brazil": "Brazil", "germany": "Germany", "france": "France",
    "spain": "Spain", "portugal": "Portugal", "ireland": "Ireland", "poland": "Poland",
    "netherlands": "Netherlands", "india": "India", "mexico": "Mexico",
}
_STATES = {name: code for code, name in US_REGIONS.items()} | {
    "washington state": "WA",
}
_NON_POSTING = re.compile(
    r"^\s*(?:similar (?:jobs|roles)|related jobs|people also viewed|more jobs like this)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_REMOTE = re.compile(r"\b(?:remote(?:ly)?|work from home|telecommut\w*)\b", re.IGNORECASE)
_ON_SITE = re.compile(r"\b(?:hybrid|on[ -]?site|in[ -]office)\b", re.IGNORECASE)
_ON_SITE_ROLE = re.compile(r"\b(?:hybrid|on[ -]?site|in[ -]office) (?:role|position|job|schedule)\b",
                           re.IGNORECASE)
_STATE_LIST_PREFIX = re.compile(
    r"^(?:(?:one of )?(?:the )?following (?:u\.?s\.? )?(?:states?|locations?(?:\(s\))?|countries)"
    r"(?: (?:or|and) (?:jurisdictions|territories))?\s*:\s*"
    r"|(?:the )?(?:u\.?s\.? )?state of\s+)", re.IGNORECASE,
)
_RESIDENTS = r"(?:residents? of|(?:applicants?|candidates?) (?:residing|based|located) in)"
_EXCLUDED = re.compile(
    r"\b(?:(?:not (?:available|open)|unavailable) to "
    + _RESIDENTS
    + r"|(?:cannot|can't|do not|don't) hire " + _RESIDENTS
    + r"|(?:role|position|job) is open to (?:candidates|applicants) outside(?: of)?"
    + r"|not eligible (?:for hire|to be hired) in:?"
    + r"|remote\b[^.;\n]{0,90}?\b(?:excluding|except(?: for)?))\s+(?P<scope>.+)$",
    re.IGNORECASE,
)
_EXCLUDED_SUBJECT = re.compile(
    r"^(?:residents? of (?P<place>[^:]+?)|(?P<scope>[^:]+?)\s+residents?) "
    r"(?:are not eligible|cannot apply|may not apply|will not be considered)"
    r"(?: (?:for (?:this|the) (?:position|role|job)|to apply))?$",
    re.IGNORECASE,
)
_REQUIRED = re.compile(
    r"(?:^(?:be )?(?:a )?legal residents? of"
    r"|(?:^|\b(?:applicants?|candidates?|you|employees?)\s+)"
    r"(?:must|are required to) (?:currently )?(?:reside|live) in"
    r"|\b(?:may|can) only be (?:hired|employed) in"
    r"|\bonly (?:hire|hiring) (?:(?:applicants?|candidates?) (?:currently )?(?:based|located|residing) )?in"
    r"|\b(?:only (?:open|available)|(?:open|available) only) to residents? of"
    r"|\b(?:applicants?|candidates?) must (?:currently (?:be based|be located) in|be currently (?:based|located) in))"
    r"\s+(?P<scope>.+)$", re.IGNORECASE,
)
_REMOTE_REQUIRED = re.compile(
    r"(?:(?:^|\b(?:applicants?|candidates?|you)\s+)(?:must|are required to) be (?:based|located) (?:in|within)"
    r"|\b(?:only (?:open|available)|(?:open|available) only) to (?:candidates|applicants) "
    r"(?:based|located|residing) (?:in|within)"
    r"|\bremote (?:work|employment|role|position|job) (?:is )?"
    r"(?:only (?:allowed|available|permitted) in|(?:allowed|available|permitted) only in)"
    r"|\b(?:remote (?:work|employment|role|position)|hiring) (?:is )?(?:restricted|limited) to)"
    r"\s+(?P<scope>.+)$", re.IGNORECASE,
)
_OPEN_TO = re.compile(
    r"\b(?:open|available) to (?:residents? of|(?:candidates|applicants) (?:based|located|residing) (?:in|within))"
    r"\s+(?P<scope>.+)$", re.IGNORECASE,
)
_LOCATION_ONLY = re.compile(r"^(?:remote\s*[-:,]?\s*(?:in\s+)?)?(?P<scope>.+?)\s+only$", re.IGNORECASE)
# J-21: a remote job open in a closed list of states: "Remote opportunities in the following states ONLY:",
# "Remote only in the following states:". Without "only" a list of states limits nobody.
_ONLY_STATES = re.compile(
    r"^(?:[^:]*?\b(?:remote|hir(?:e|es|ing)|candidates?|applicants?|opportunit(?:y|ies)|positions?|roles?)\b"
    r"[^:]{0,40}?)?\b(?:only in (?:the following|these) (?:u\.?s\.? )?states|in (?:the following|these) "
    r"(?:u\.?s\.? )?states only)\s*:?\s+(?P<scope>.+)$",
    re.IGNORECASE,
)
# Ochsner: "Individuals who reside in and will work from the following areas are not eligible for remote
# work position: Colorado, California, ...". It speaks of remote work only.
_EXCLUDED_REMOTE = re.compile(
    r"\b(?:individuals|candidates|applicants|those|people) who (?:reside|live) in(?: and (?:will )?work from)?"
    r" the following (?:areas|states|locations) (?:are|is) not eligible for (?:a |the |this )?remote\b[^:]{0,40}:"
    r"\s*(?P<scope>.+)$",
    re.IGNORECASE,
)
# "... whether the position you are interested in is remote or on-site": the notice itself does not make
# the job remote.
_EITHER = re.compile(r"\bremote or on[ -]?site\b|\bon[ -]?site or remote\b", re.IGNORECASE)
# A list of states about pay, benefits or offices says nothing about who may be hired.
_NOT_ABOUT_HIRING = re.compile(
    r"\b(?:salar(?:y|ies)|pay|compensation|benefits?|offices?|team|tax(?:es)?)\b", re.IGNORECASE)
_US_WORKPLACE = re.compile(
    r"\b(?i:united states|usa)\b|,\s*(?:" + "|".join(US_REGIONS) + r")\b"
    r"|,\s*(?i:" + "|".join(_STATES) + r")\b",
)
_NATIONWIDE = re.compile(
    r"\b(?:remote(?:ly)?(?: work)?|work from)\s+(?:from )?"
    r"(?:anywhere in|throughout|across|nationwide in) (?:the )?(?:united states|usa|us)\b"
    r"|^(?:remote\s*[-,:()]?\s*(?:the )?(?:united states|usa|us)\)?"
    r"|(?:united states|usa|us)\s*[-,:()]?\s*remote\)?)$",
    re.IGNORECASE,
)

# Every pattern above needs one of these words; most clauses of a description have none.
_CLAUSE_KEYS = ("resid", "applicant", "candidate", "exclud", "except", "must", "required", "only", "restricted",
                "limited", "remote", "work from", "eligible")


@dataclass(frozen=True)
class Residency:
    country: str = ""
    state: str = ""


@dataclass(frozen=True)
class ResidencyResult:
    status: str = UNKNOWN
    evidence: str = ""


def _clean(value):
    text = str(value or "").replace("’", "'").replace("–", "-").replace("—", "-")
    text = re.sub(r"\bU\.S\.(?:A\.)?", "US", text, flags=re.IGNORECASE)
    text = re.sub(r"\bU\.K\.", "UK", text, flags=re.IGNORECASE)
    return re.sub(r"\bWashington[,]?\s+D\.?C\.?", "District of Columbia", text, flags=re.IGNORECASE)


def parse_residency(value):
    region, separator, country = _clean(value).rpartition(",")
    country_code = _COUNTRIES.get((country if separator else _clean(value)).strip().casefold(), "")
    state = region.strip()
    state_code = (_STATES.get(state.casefold()) or (state.upper() if state.upper() in US_REGIONS else ""))
    if country_code == "US" and separator and not state_code:
        return Residency()
    return Residency(country_code, state_code if country_code == "US" else "")


def configured_residency():
    defaults, _ = load_searches()
    config = defaults.get("actionability", {})
    return parse_residency(config.get("candidate_residency") or config.get("candidate_country"))


@lru_cache(maxsize=1)
def accepted_states() -> frozenset:
    """``candidate_accepted_states`` in config/searches.yml: where the candidate may move within the
    state of the resume. The only place that names them; a running app reads a change after a restart."""
    defaults, _ = load_searches()
    value = defaults.get("actionability", {}).get("candidate_accepted_states") or ()
    states = frozenset([value] if isinstance(value, str) else value)
    if not states <= US_REGIONS.keys():
        raise ValueError(f"candidate_accepted_states: use two-letter state codes, not {sorted(states - US_REGIONS.keys())}")
    return states


def _places(scope):
    """Accept a closed list of recognized places, with context for US codes."""
    scope = scope.strip()
    declared = _STATE_LIST_PREFIX.match(scope)
    if declared:
        scope = scope[declared.end():]
    if scope.startswith("(") and scope.endswith(")"):
        scope = scope[1:-1].strip()     # "(AK, AL, AR, ..., or WY)"
    parts = re.split(r"\s*[,/]\s*(?:(?:and|or)\s+)?|\s+(?:and|or|&)\s+", scope, flags=re.IGNORECASE)
    if declared and len(parts) < 2 and re.search(r"\b(?:states|locations|countries)\b", declared[0], re.I):
        return set()                    # "the following states:" and one line: the list goes on below
    states = {part for part in parts if part in US_REGIONS or part.casefold() in _STATES}
    state_context = bool(declared and "state" in declared[0].lower()) or len(states) > 1
    places = set()
    for part in parts:
        part = re.sub(r"^the\s+", "", part.strip(), flags=re.IGNORECASE)
        state = _STATES.get(part.casefold()) or (part if state_context and part in US_REGIONS else "")
        country = _COUNTRIES.get(part.casefold())
        if state:
            places.add(Residency("US", state))
        elif country:
            places.add(Residency(country))
        else:
            return set()
    return places


def _covers(place, candidate):
    if place.country != candidate.country:
        return False
    if place.state and not candidate.state:
        return None
    return not place.state or place.state == candidate.state


def _outcome(places, candidate, exclusion):
    matches = {_covers(place, candidate) for place in places}
    if exclusion:
        return INELIGIBLE if True in matches else UNKNOWN
    if True in matches:
        return ELIGIBLE
    return INELIGIBLE if matches == {False} else UNKNOWN


def evaluate_residency(description, location, candidate, *, applicant_locations=()):
    """Use explicit posting evidence. Work authorization and titles supply no residency facts."""
    if not candidate.country:
        return ResidencyResult()

    text, location = _clean(description), _clean(location).strip()
    if heading := _NON_POSTING.search(text):
        text = text[:heading.start()]
    text = re.sub(r":[ \t]*\n[ \t]*(?=\S)", ": ", text)
    on_site = _ON_SITE.search(location) or _ON_SITE_ROLE.search(text)
    remote = not on_site and (_REMOTE.search(location) or _REMOTE.search(text))
    confirmed, by_state = {}, {}

    def decide(status, clause, places=()):
        confirmed.setdefault(status, clause)
        if any(place.state for place in places):
            by_state.setdefault(status, clause)

    def about_hiring(pattern, clause):
        return None if _NOT_ABOUT_HIRING.search(clause) else pattern.search(clause)

    clauses = re.split(r"(?<=[.!?])\s+|[\n;•]+", text)
    # A limit that speaks of remote work only needs the job itself to be remote, not a notice about it.
    remote_job = remote and (_REMOTE.search(location) or any(
        _REMOTE.search(part) and not _EITHER.search(part) and not _EXCLUDED_REMOTE.search(part) for part in clauses))
    for index, clause in enumerate([*clauses, location]):
        is_location = index == len(clauses)
        clause = clause.strip(" \t*•.!?")
        if not clause:
            continue
        lowered = clause.casefold()
        if not any(word in lowered for word in _CLAUSE_KEYS):
            continue
        denied = (_EXCLUDED.search(clause) or _EXCLUDED_SUBJECT.search(clause)
                  or (remote_job and not is_location and about_hiring(_EXCLUDED_REMOTE, clause)) or None)
        required = _REQUIRED.search(clause)
        if not required and (is_location or (remote and not _ON_SITE.search(clause))):
            required = (_REMOTE_REQUIRED.search(clause) or about_hiring(_ONLY_STATES, clause)
                        or _LOCATION_ONLY.fullmatch(clause))
        if match := denied or required:
            places = _places(match["scope"] or match["place"])
            if places:
                decide(_outcome(places, candidate, denied is not None), clause, places)
            elif match.re is not _LOCATION_ONLY:
                confirmed.setdefault(UNKNOWN, clause)
        elif remote and (open_to := _OPEN_TO.search(clause)):
            # A list of welcome locations confirms inclusion for matches.
            # Without restrictive wording it does not exclude other residents.
            places = _places(open_to["scope"])
            decision = _outcome(places, candidate, False)
            decide(ELIGIBLE if decision == ELIGIBLE else UNKNOWN, clause, places)
        elif (not is_location and remote and _NATIONWIDE.search(clause)
              and not re.search(r"\b(?:not|cannot|can't)\b", clause, re.IGNORECASE)):
            if candidate.country == "US":
                confirmed.setdefault(ELIGIBLE, clause)

    if applicant_locations:
        scopes = [_places(_clean(area)) if area else set() for area in applicant_locations]
        if all(scopes):
            decision = _outcome(set().union(*scopes), candidate, False)
            decide(decision, ", ".join(applicant_locations), set().union(*scopes))

    if INELIGIBLE in confirmed and ELIGIBLE in confirmed:
        # A list of states that shuts out the candidate's state is more precise than "remote in the US"
        # (J-21: Twilio, "Remote - US" and "not eligible to be hired in CA, ..."). Two lists of states,
        # or two countries, still conflict.
        if INELIGIBLE in by_state and ELIGIBLE not in by_state:
            return ResidencyResult(INELIGIBLE, by_state[INELIGIBLE])
        return ResidencyResult(UNKNOWN, "Conflicting geographic requirements")
    for status in (INELIGIBLE, ELIGIBLE):
        if status in confirmed:
            return ResidencyResult(status, confirmed[status])
    if UNKNOWN not in confirmed and candidate.country == "US" and (
        (_REMOTE.search(location) and _NATIONWIDE.search(location))
        or (on_site and _US_WORKPLACE.search(location))
    ):
        return ResidencyResult(ELIGIBLE)
    return ResidencyResult()


_evaluated = TextResults("residency", astuple, lambda saved: ResidencyResult(*saved))


def job_residency(job, candidate):
    """Read once per distinct description, location and candidate in one process: the Jobs page
    reads every stored job at each load. Only a digest of the text is kept."""
    description = job.get("description")
    if job.get("enrichment_status") == "resolution_rejected" and not job.get("manual_description_active"):
        description = None
    key = "|".join((digest(description) if description else "", candidate.country, candidate.state,
                    str(job.get("location") or "")))
    return _evaluated.get(key, lambda: evaluate_residency(description, job.get("location"), candidate))


def residency_restriction(job):
    """Return evidence for the displayed restriction, including fresh verified evidence."""
    if job.get("residency_status") == INELIGIBLE:
        return job.get("residency_evidence") or "Geographic residency requirement"
    if job.get("actionability_status") != "LOCATION_MISMATCH" or job.get("residency_evidence"):
        return ""
    try:
        fetched = json.loads(job.get("actionability_evidence") or "{}")
    except (ValueError, TypeError):
        return ""
    if not isinstance(fetched, dict) or fetched.get("residency_status") != INELIGIBLE:
        return ""
    from src.actionability import effective_status
    return str(fetched.get("residency_evidence") or "") if effective_status(job) == "LOCATION_MISMATCH" else ""


def effective_recommendation(job):
    """Keep saved AI analysis intact while deriving the actionable recommendation."""
    if residency_restriction(job):
        return "residency_ineligible"
    if (job.get("critical_skill_gaps") and job.get("ai_score") is None
            and (job.get("application_status") or "new") == "new"):
        return "skip"               # the title decides, so the AI is not asked and there is no number
    return str(job.get("recommendation") or "").lower()
