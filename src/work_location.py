"""Work type, who can apply and the location order of a job (user decision, December 23, 2026).

One shared reading of a job for the Jobs page, the scoring list and the search queue:

1. work type: remote, hybrid, on-site, not stated or conflicting;
2. who can apply: open to the candidate's country, not open, or not clear;
3. one of nine groups, in the order the user wants to see them.

The candidate's home area and country come from the active resume (src/candidate_location.py).
Nothing here changes a score or a recommendation, or calls a network service. ``far_from_home``
names the New jobs that the Jobs page hides until the user asks, and that the queues do not search,
send to JSearch or score. It is read again each time and never saved. A job with a place in a state
where the candidate may move (``accepted_states``) is never far (user decision, December 30, 2026).

Evidence has two levels. Official: the location, title and text of the employer's own posting.
Other: the alert's location and title, and text read elsewhere. Official evidence that says
something wins; within one level, remote next to hybrid or on-site is a conflict. Only STRONG
remote wording counts (``remote_work_statement``) or a labelled field ("Work arrangement:
Remote"); WEAK wording never does. The copies of one job are read together.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from html import unescape

from src import residency_eligibility
from src.enrichment.job_identity import (
    US_REGIONS, _PLACE, _STATE_BY_LABEL, _STATEMENT_NEGATION, _US_DOTS, _WEAK, _countries, _location_parts, _sentences,
    _statement_countries, posting_location_statement, remote_work_statement,
)
from src.geography import neighborhoods, us_metro
from src.geography.world_cities import COUNTRY_NAMES, country_of_city, fold
from src.residency_eligibility import INELIGIBLE, _ON_SITE, _REMOTE, Residency, job_residency
from src.text_results import TextResults, digest

REMOTE, HYBRID, ON_SITE = "Remote", "Hybrid", "On-site"
NOT_STATED, CONFLICTING = "Not stated", "Conflicting"
WORK_TYPES = (REMOTE, HYBRID, ON_SITE, NOT_STATED, CONFLICTING)

OPEN, NOT_OPEN, NOT_CLEAR = "open", "not_open", "not_clear"

# The order of the Jobs page, the scoring list and the search queue.
GROUPS = ("remote_open", "remote_check", "hybrid_local", "onsite_local", "local_type_unknown", "unclear",
          "elsewhere", "not_open")
# A job in a state where the candidate may move, not near home: after the jobs near home and before
# every other place. The numbers of the eight groups above stay as they are.
ACCEPTED_STATE = "accepted_state"
GROUP_ORDER = {name: number for number, name in enumerate(GROUPS, 1)} | {ACCEPTED_STATE: 5.5}
ORDERED_GROUPS = tuple(sorted(GROUP_ORDER, key=GROUP_ORDER.get))
GROUP_NAMES = {
    "remote_open": "Remote, open to you", "remote_check": "Remote, check where they hire",
    "hybrid_local": "Hybrid near home", "onsite_local": "On-site near home",
    "local_type_unknown": "Near home, type not stated", ACCEPTED_STATE: "In a state where you may move",
    "unclear": "Place or type not known",
    "elsewhere": "Not remote and elsewhere", "not_open": "Not open to you",
}

OFFICIAL_STATUSES = frozenset({"FOUND_VERIFIED", "MATCHED_UNVERIFIED"})
OFFICIAL_TEXT_SOURCES = frozenset({
    "greenhouse", "lever", "ashby", "workday", "icims", "smartrecruiters", "employer",
    "verified_official_direct", "matched_unverified_ats"})


# ---------------------------------------------------------------- the candidate
@dataclass(frozen=True)
class Candidate:
    """Home area (None: no reliable address), country (ISO code) and residency, from the resume."""
    home: object = None
    country: str = ""
    residency: Residency = Residency()

    @classmethod
    def of(cls, residency, home=None):
        residency = residency or Residency()
        return cls(home, _country_code(residency.country), residency)


def _country_code(name) -> str:
    text = str(name or "")
    if text in COUNTRY_NAMES:
        return text
    return next((code for code, label in COUNTRY_NAMES.items() if label.casefold() == text.casefold()), "")


def country_label(code) -> str:
    return {"US": "US", "GB": "UK"}.get(code) or COUNTRY_NAMES.get(code, code)


# ---------------------------------------------------------------- one location text
_EUROPE = frozenset("GB IE FR DE NL BE LU CH AT ES PT IT SE NO DK FI IS PL CZ HU RO BG RS HR SI SK UA LT LV EE GR "
                    "CY MT".split())
_LATIN_AMERICA = frozenset("MX BR AR CL PE CO EC VE UY PY BO CR PA GT SV HN NI DO".split())
_ASIA_PACIFIC = frozenset("IN PK BD LK NP CN HK MO TW JP KR SG MY TH ID PH VN AU NZ".split())
_MIDDLE_EAST_AFRICA = frozenset("IL AE SA QA KW BH OM JO LB EG TR ZA NG KE GH RW ET MA TN DZ UG TZ".split())
_REGIONS = (
    (r"worldwide|world wide|global|globally|anywhere in the world", frozenset(COUNTRY_NAMES)),
    (r"north america|(?<!latin )(?<!south )americas", frozenset({"US", "CA", "MX"})),
    (r"latam|latin america|south america", _LATIN_AMERICA),
    (r"emea", _EUROPE | _MIDDLE_EAST_AFRICA),
    (r"europe|european union|eu", _EUROPE),
    (r"apac|asia|asia pacific", _ASIA_PACIFIC),
)
_REGIONS = tuple((re.compile(rf"\b(?:{pattern})\b"), codes) for pattern, codes in _REGIONS)
_COUNTRY_BY_NAME = {fold(name): code for code, name in COUNTRY_NAMES.items()
                    if fold(name) not in US_REGIONS.values()} | {"uk": "GB", "usa": "US", "us": "US", "czech republic": "CZ"}
_US_NAMED = re.compile(r"\b(?:us|usa|united states)\b")
_CANADIAN_PROVINCES = frozenset({"ON", "BC", "AB", "QC", "MB", "SK", "NS", "NB", "NL", "PE"})
_PROVINCE_NAMES = frozenset({"ontario", "british columbia", "alberta", "quebec", "manitoba", "saskatchewan", "nova scotia",
                             "new brunswick", "newfoundland and labrador", "prince edward island"})
_OPTION = re.compile(r"[;/|]|\s+or\s+|,\s*or\s+")            # lower case only: "Portland, OR"
_PAIR = re.compile(r"([^,;|/()]+),\s*(" + "|".join(sorted(map(re.escape, _STATE_BY_LABEL), key=len, reverse=True))
                   + r")(?=\s*(?:[,;|/()]|$|\s-))", re.I)
_NEGATED = re.compile(r"\b(?:no|not|non)[\s‐‑–—-]+(?:an?\s+|fully\s+)?$", re.I)
_REMOTE_WEAK = re.compile(r"\bremote[\s-]*(?:friendly|eligible|optional|options?|flexible|possible|first)\b", re.I)
_NOT_A_PLACE = frozenset({"", "unavailable", "unknown", "virtual", "anywhere", "nationwide", "field", "home", "any",
                          "any location", "multiple locations", "various locations", "various", "n a", "na",
                          "remote", "location", "fully", "only", "work from home", "100"})
_WITHIN = re.compile(r"\b(?:anywhere\s+)?(?:with)?in\s+(?:the\s+)?(?=us\b|usa\b|united states|canada|europe|uk\b)|\bonly\b", re.I)
_SAVED_COUNTRIES = re.compile(r"\s*\(countries: [^)]*\)")


@dataclass(frozen=True)
class Place:
    """What one location text says."""
    modes: frozenset = frozenset()
    countries: frozenset = frozenset()
    remote_countries: frozenset = frozenset()       # of its remote or country-only alternatives
    cities: tuple = ()                              # "City, ST" or a city or metro name alone
    states: frozenset = frozenset()
    in_states: frozenset = frozenset()              # US states that hold one of the places for certain
    names: tuple = ()                               # its names without a state or country


def _in_canada(option) -> bool:
    """"Waterloo, Ontario, CA": here CA is the country. "Ontario, CA" alone is the city in California."""
    parts = _location_parts(option)
    return len(parts) > 2 and parts[-1] == "CA" and fold(parts[-2]) in _PROVINCE_NAMES


def _could_be_in(city, state) -> bool:
    """False for a name that is listed in other states but not in this one ("Vancouver, CA")."""
    known = us_metro.place_states(city)
    return (not known or state in known or neighborhoods.listed_in(city, state)
            or bool(us_metro.cbsa_for_county(city, state)))


@lru_cache(maxsize=65536)
def _state_of_name(name) -> str:
    """The state of a well-known city or metro area written without one: "San Francisco", "San Francisco
    Bay Area". Empty for a small place and for a name that is also a place in another state or country."""
    states = us_metro.place_states(name)
    if states:
        state = next(iter(states))
        code = us_metro.cbsa_for_place(name, state)
        known = (len(states) == 1 and not country_of_city(name) and code is not None
                 and us_metro.tables().cbsa[code][0] == "metro")
        return state if known else ""
    code = us_metro.cbsa_for_metro_label(name) or us_metro.cbsa_for_metro_label(
        re.sub(r"\s+bay\s+area$", " area", str(name), flags=re.I))
    states = us_metro.cbsa_title(code).rpartition(", ")[2].split("-") if code else ()
    return states[0] if len(states) == 1 else ""


_AREA_WORDS = re.compile(r"^greater\s+|\s+(?:metro(?:politan)?\s+)?area$|\s+metro$", re.I)


@lru_cache(maxsize=65536)
def _state_of_title_city(name) -> str:
    """The state whose metro titles, and no other state's, name this city: "Los Angeles", "Greater
    Sacramento". Other places may have the name too. Not "Ontario": the province is better known."""
    name = _AREA_WORDS.sub("", str(name))
    states = "-".join(sorted(us_metro.metro_title_states(name)))
    return states if states in US_REGIONS and fold(name) not in _PROVINCE_NAMES else ""


@lru_cache(maxsize=65536)
def _could_mean(name, state) -> bool:
    """A name without a state that may be a place in this state: "Pasadena" is in California and in
    Texas. False when it is better known elsewhere: a major foreign city, a Canadian province, or the
    first city in the title of another state's metro area ("Richmond, VA"). A USGS neighborhood counts
    only when no state has a Census place of that name, so "Plano" is not the one in California."""
    name = _AREA_WORDS.sub("", str(name))
    if country_of_city(name) or fold(name) in _PROVINCE_NAMES or any(
            state not in states.split("-") for states in us_metro.metro_title_states(name, first_only=True)):
        return False
    known = us_metro.place_states(name)
    return (state in known or (us_metro.normalize_place(name), state) in us_metro.tables().counties
            or (not known and neighborhoods.listed_in(name, state)))


def _names_without_state(option, named) -> list:
    """The names of this option that have no state or country beside them. "Pasadena, TX", "Pasadena -
    Texas" and "US, TX, Pasadena" have one; "Los Angeles, New York" is two cities."""
    if named - {"US"} or _US_NAMED.search(fold(re.sub(_US_DOTS, "US", option))):
        return []
    parts = [re.sub(r"\s+\d{5}(?:-\d{4})?$", "", part) for part in _location_parts(option)]     # "NY 11561"
    states = [_STATE_BY_LABEL[part.casefold()] if part in US_REGIONS or part.casefold() in US_REGIONS.values() else ""
              for part in parts]

    def has_state(number) -> bool:
        name, after = parts[number], next((at for at in range(number + 1, len(parts)) if states[at]), None)
        if after == number + 1 and parts[after] == states[after]:
            return True
        # "Westwood, Boston, MA" is one place. "Long Beach, Chicago, New York" is three.
        if after is not None and _could_be_in(name, states[after]) and (
                after == number + 1 or not us_metro.metro_title_states(parts[after], first_only=True)):
            return True
        return number > 0 and all(states[:number]) and (           # "TX, Pasadena"
            parts[number - 1] == states[number - 1] or _could_be_in(name, states[number - 1]))

    return [name for number, name in enumerate(parts)
            if not states[number] and fold(name) not in _NOT_A_PLACE and not has_state(number)]


def _certain_states(option, named, pairs, listed) -> set:
    """The US states where one of the places of this option is. ``listed``: every state it names."""
    if (named and "US" not in named) or _in_canada(option):
        return set()
    wrong = {state for city, state in pairs if not _could_be_in(city, state)}
    right = {state for city, state in pairs if _could_be_in(city, state)}
    # "San Francisco, New York" is two cities; "San Francisco, NY" is one.
    with_state = {fold(city) for city, state in pairs if re.search(rf",\s*{state}\b", option)}
    named_alone = {_state_of_name(part) for part in _location_parts(option) if fold(part) not in with_state}
    named_alone |= {_state_of_title_city(name) for name in _names_without_state(option, named)}
    return (listed - (wrong - right)) | named_alone - {""}


def _option_countries(option) -> set:
    option = re.sub(_US_DOTS, "US", option)
    countries, text = set(_countries(option)), fold(option)
    parts = _location_parts(option)
    for pattern, codes in _REGIONS:
        if pattern.search(text):
            countries |= codes
    countries |= {_COUNTRY_BY_NAME[fold(part)] for part in parts if fold(part) in _COUNTRY_BY_NAME}
    if countries == {"US"} and not _US_NAMED.search(text):
        # A two-letter country code can look like a state: "Hamburg, DE", "Toronto, ON, CA".
        if parts and parts[-1] == "CA" and _CANADIAN_PROVINCES & set(parts):
            return {"CA"}
        states = {part for part in parts if part in US_REGIONS}
        for part in parts:
            foreign = country_of_city(part)
            if foreign and states and not states & us_metro.place_states(part):
                return {foreign}
    return countries


def _modes(text) -> set:
    """Remote, hybrid or on-site as a location or title label. "Not remote" and "remote-friendly" say nothing."""
    text = _REMOTE_WEAK.sub(" ", text)
    found = set()
    for pattern in (_REMOTE, _ON_SITE):
        for match in pattern.finditer(text):
            if _NEGATED.search(text[:match.start()]):
                continue
            found.add(REMOTE if pattern is _REMOTE else HYBRID if match[0].casefold() == "hybrid" else ON_SITE)
    return found


@lru_cache(maxsize=65536)
def read_location(text) -> Place:
    text = " ".join(unescape(str(text or "")).split())
    if not text:
        return Place()
    modes, countries, remote_countries, cities, states, in_states, names = set(), set(), set(), [], set(), set(), []
    remote_place = False
    for option in _OPTION.split(_WITHIN.sub(" ", text)):
        found, named = _modes(option), _option_countries(option)
        bare = _ON_SITE.sub(" ", _REMOTE.sub(" ", option))
        pairs = [(city.strip(" .-–—"), _STATE_BY_LABEL[state.casefold()]) for city, state in _PAIR.findall(bare)
                 if len(state) > 2 or state.isupper()]
        pairs = [(city, state) for city, state in pairs if fold(city) not in _NOT_A_PLACE
                 and (fold(city) not in US_REGIONS.values() or state in us_metro.place_states(city))
                 and fold(city) not in _COUNTRY_BY_NAME]
        listed = {state for _, state in pairs} | {
            _STATE_BY_LABEL[part.casefold()] for part in _location_parts(bare) if part in US_REGIONS
            or part.casefold() in US_REGIONS.values()}
        states |= listed
        in_states |= _certain_states(bare, named, pairs, listed)
        names += _names_without_state(bare, named)
        here = [f"{city}, {state}" for city, state in pairs]
        if not here:
            here = [part for part in _location_parts(bare) if fold(part) not in _NOT_A_PLACE
                    and part not in US_REGIONS and part not in COUNTRY_NAMES and fold(part) not in US_REGIONS.values()
                    and fold(part) not in _COUNTRY_BY_NAME and not any(p.search(fold(part)) for p, _ in _REGIONS)][:1]
        modes |= found
        countries |= named
        if REMOTE in found or not here:
            remote_countries |= named
        if found == {REMOTE} and (named or here):
            remote_place = True
        cities += here
    if REMOTE in modes and len(modes) > 1 and remote_place:
        modes = {REMOTE}            # "San Francisco (Hybrid); Remote - US": remote is one of the places
    return Place(frozenset(modes), frozenset(countries), frozenset(remote_countries), tuple(dict.fromkeys(cities)),
                 frozenset(states), frozenset(in_states), tuple(dict.fromkeys(names)))


_TITLE_SUBJECT = re.compile(r"\bremote\s+(?:sensing|support|monitoring|access|desktop|patient|care|device|operations)\b", re.I)
_TITLE_HYBRID = re.compile(r"(?:[(\[|,–—-]\s*)hybrid\b(?!\s*(?:cloud|infrastructure|data|analyst|engineer))|\bhybrid\s*(?:[)\]|]|$)", re.I)


@lru_cache(maxsize=65536)
def title_modes(title) -> frozenset:
    text = _TITLE_SUBJECT.sub(" ", unescape(str(title or "")))
    found = _modes(text)
    if HYBRID in found and not _TITLE_HYBRID.search(text):
        found.discard(HYBRID)
    return frozenset(found)


# ---------------------------------------------------------------- the full description
# Other jobs listed under a saved page are not this job.
_OTHER_JOBS = re.compile(
    r"(?:Similar [Jj]obs|People also viewed|Related [Jj]obs|More jobs like this|Show more jobs like this|"
    r"Referrals increase your chances of interviewing|Get notified about new [^.\n]{0,80}? jobs|"
    r"Browse remote jobs|Keep exploring remote jobs|Recommended [Jj]obs|Jobs you may (?:like|be interested in))\b")
# Only lines with one of these words are read. Plain text checks: this runs over every description.
_KEYS = ("remote", "hybrid", "onsite", "on-site", "on site", "in-office", "in office", "the office", "our office",
         "in-person", "in person", "telework", "telecommut", "from home", "from-home", "any location", "anywhere",
         "candidate", "applicant", "reside", "based", "prefer", "location", "open to", "available to",
         "arrangement", "workplace", "work type", "work model", "work mode", "work setting", "work style",
         "work schedule", "working ")
_REMOTE_KEY = re.compile(r"remote|telework|telecommut|work(?:ing)?[- ]from|any location|anywhere", re.I)
_OFFICE_KEY = re.compile(r"hybrid|on[- ]?site|office|in[- ]person|days?\b[^.]{0,8}\bweek", re.I)
_APPLICANT_KEY = re.compile(r"candidates|applicants|anywhere", re.I)
_LABEL = (r"(?:work(?:place|ing)?\s+(?:arrangement|type|model|mode|setting|location|style)|(?:job\s+)?location(?:\s+type)?|"
          r"remote\s+status|telework|telecommuting)")
_VALUE = r"\s*[*_\"”’]*\s*[:–—-]\s*[*_\"“]*\s*"
_FULL = r"(?:fully\s+|full(?:[- ]time)?\s+|100\s*%\s+)?"
_REMOTE_WORK = r"(?:remote|telework(?:ing)?|telecommut(?:e|ing))"
_NOT_ONLY_REMOTE = (r"(?![\s-]*(?:friendly|eligible|optional|options?|flexib\w*|possible|first|or\b|and\b|/|\bnot\b))"
                    r"(?![^\n.;]{0,80}\b(?:hybrid|on-?site|in[- ]office|days?\s+(?:a|per)\s+week))")
_REMOTE_LABEL = re.compile(rf"(?<!additional )\b{_LABEL}{_VALUE}{_FULL}{_REMOTE_WORK}\b{_NOT_ONLY_REMOTE}", re.I)
_REMOTE_LINE = re.compile(
    rf"^[\W_]*(?:full[- ]time,?\s+)?{_FULL}{_REMOTE_WORK}\s+(?:position|role|job|opportunity)[\W_]*$"
    r"|^[\W_]*full(?:[- ]time)?\s+(?:telework|telecommuting)\b(?!\s+(?:options?|eligib\w*|possible))(?!.*\b(?:not|hybrid|office)\b)"
    r"|\b(?:position|role|job)\s+is\s+(?:a\s+)?full(?:[- ]time)?\s+(?:telework|telecommut\w*)\b", re.I)
# "Based out of Cincinnati, preferred; otherwise, remote": the city is preferred, remote is accepted.
_REMOTE_OTHERWISE = re.compile(r"\bpreferred\s*[;,.–—-]*\s*(?:but\s+|and\s+)?otherwise,?\s+(?:fully\s+)?remote\b", re.I)
_GENERAL = re.compile(
    r"\b(?:if|some|certain|specific|many|most|other|all)\s+(?:this\s+|of\s+our\s+|\w+\s+){0,5}?(?:positions?|roles?|jobs?|teams?)\b"
    r"|\b(?:roles?|positions?|jobs)\s+(?:that\s+)?(?:may|can)\s+(?:be|require)\b|\bdepending\s+on\b", re.I)
# "A hybrid role that combines analysis and engineering" is about skills, not about the place.
_SKILL_MIX = (r"(?!\s*(?:[–—-]\s*(?:deep|part|half|mix|blend|you)\w*|that\b|combin\w*|blend\w*|span\w*|between\b|"
              r"focus\w*|mix\w*|sit\w*|of\b|such\b|with\s+(?:two|three|a\s+mix)\b))")
_THIS_ROLE = r"(?:this|the)\s+(?:role|position|job|opportunity)"
_HYBRID_ROLE = re.compile(
    rf"\b(?:this\s+is|is\s+seeking|we\s+are\s+seeking)\s+an?\s+(?:[\w,-]+\s+){{0,3}}?hybrid\s+(?:[\w-]+\s+){{0,2}}?(?:role|position|job|opportunity)\b{_SKILL_MIX}"
    rf"|\b{_THIS_ROLE}\s+(?:is|will\s+be|will\s+(?:work|operate\s+as)|currently\s+has|offers)\s+(?:on\s+)?(?:an?\s+)?(?:currently\s+)?hybrid(?:\s+(?:role|position)\b|\b(?!\s+(?:role|position)\b)){_SKILL_MIX}"
    r"|^[\W_]*(?:full[- ]time,?\s+)?hybrid\s+(?:work(?:ing)?\s+)?(?:arrangement|schedule|position|role|job)\b" + _SKILL_MIX, re.I)
_HYBRID_LABEL = re.compile(rf"\b(?:{_LABEL}|telecommuting\s+options|work\s+schedule){_VALUE}hybrid\b(?!\s*(?:/|or\b))", re.I)
# "Work Mode: On-Site / Hybrid" is Hybrid (user decision, December 28, 2026). With remote as one more
# choice this says nothing, and the single labels around it decide as before.
_CHOICE = r"\s*(?:[/|]|,(?:\s*or\b)?|\bor\b)\s*"
_ON_SITE_OR_HYBRID_LABEL = re.compile(
    rf"\b(?:{_LABEL}|telecommuting\s+options|work\s+schedule){_VALUE}"
    rf"(?:on[- ]?site{_CHOICE}hybrid\b(?!\s+(?:cloud|infrastructure|data)\b)|hybrid{_CHOICE}on[- ]?site\b)"
    rf"(?!(?:[^\S\n]|[/|,(&+–—-]\n?){{0,12}}(?:\w+[^\S\n]+){{0,2}}?{_REMOTE_WORK}\b)", re.I)
# "Work Mode: Hybrid or Remote" states no single type, but it does offer remote.
_OFFICE_TYPE = r"(?:on[- ]?site|hybrid|in[- ]office)"
_REMOTE_CHOICE = re.compile(
    rf"\b(?:{_LABEL}|telecommuting\s+options|work\s+schedule){_VALUE}"
    rf"(?:(?:{_OFFICE_TYPE}{_CHOICE}){{1,2}}{_FULL}{_REMOTE_WORK}\b|{_FULL}{_REMOTE_WORK}{_CHOICE}{_OFFICE_TYPE}\b)", re.I)
_NUMBER = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_OFFICE_WORDS = r"(?:on[- ]?site|in[- ](?:the[- ]|our[- ]|an?[- ])?(?:\w+\s+)?office|in[- ]person|(?:from|to|into)\s+(?:the|our)\s+(?:\w+\s+)?office)"
_DAYS = rf"(?P<{{0}}>\d|one|two|three|four|five)(?:\s*(?:-|–|to|or)\s*(?:\d|two|three|four|five))?\s*(?:\+\s*)?days?\s*(?:/|(?:a|per|each|every)\s+)\s*week"
_OFFICE_DAYS = re.compile(
    rf"{_DAYS.format('a')}[^.\n]{{0,25}}?\b{_OFFICE_WORDS}|\b{_OFFICE_WORDS}[^.\n]{{0,30}}?{_DAYS.format('b')}", re.I)
_REMOTE_DAYS = re.compile(rf"\b(?:remote(?:ly)?|work(?:ing)?\s+from\s+home|telework)\s+(?:for\s+|up\s+to\s+)?{_DAYS.format('a')}", re.I)
# "Work from home" alone says that the job is remote (user decision, December 25, 2026), unless the sentence denies it,
# limits it to some days or people, or speaks of a benefit. It never outweighs stated hybrid or on-site work.
_FROM_HOME = re.compile(r"\bwork(?:ing)?[\s-]+from[\s-]+home\b", re.I)
_FROM_HOME_DENIED = re.compile(r"\b(?:no|never|without|nor|neither|non|don't|doesn't|won't)\b[^,;]*$", re.I)
_FROM_HOME_LIMITED = re.compile(
    r"\b(?:occasional\w*|sometimes|periodic\w*|partial\w*|days|(?:a|one|per|each)\s+(?:day|week)|(?:mon|tues|wednes|thurs|fri)days?"
    r"|may|might|could|if|when|where|depending|limited|ability|able|polic(?:y|ies)|benefits?|perks?|budget|needs|experience)\b|%", re.I)
_OPTIONAL_DAYS = re.compile(r"\b(?:option\w*|encourage\w*|as\s+many|welcome|consider\w*\s+remote|remote\s+candidates)\b", re.I)
_ON_SITE_ROLE = re.compile(
    rf"\bthis\s+is\s+an?\s+(?:[\w,-]+\s+){{0,3}}?(?:on[- ]?site|in[- ]office)(?:,?\s+[\w-]+){{0,2}}?\s+(?:role|position|job)\b"
    rf"|\b{_THIS_ROLE}\s+is\s+(?:an?\s+)?(?:(?:fully|100\s*%|full[- ]time|primarily|located)\s+)*(?:on[- ]?site|in[- ]office)\b"
    r"|\b(?:requires?|required)\s+(?:full[- ]time\s+)?(?:working\s+)?on[- ]?site\s+(?:work\b|monday\b)"
    r"|\b(?:100\s*%|fully|entirely|exclusively)\s+(?:on[- ]?site|in[- ]office)\b|\bon[- ]?site\s+only\b"
    r"|^[\W_]*(?:full[- ]time,?\s+)?on[- ]?site\s+(?:role|position|job)\b", re.I)
_ON_SITE_LABEL = re.compile(rf"\b{_LABEL}{_VALUE}(?:primarily\s+|100\s*%\s+|fully\s+)?on[- ]?site\b(?!\s*(?:/|or\b))", re.I)

# Where applicants may live, beyond ``posting_location_statement``.
_APPLICANTS_IN = re.compile(
    r"\b(?:candidates|applicants)\s+(?:from\s+)?(?:anywhere\s+)?(?:in|within|across|from)\s+" + _PLACE
    + r"|\bremote\b[^.;\n]{0,40}?\b(?:from\s+)?anywhere\s+(?:in|within|across)\s+" + _PLACE.replace("?P<place>", "?P<remote>"), re.I)
_PREFERENCE = re.compile(r"\bprefer\w*\b", re.I)
_PREFERENCE_CLAUSE = re.compile(r"[,;()]|\band\b|\bbut\b|\balthough\b", re.I)
_PREFERRED_PEOPLE = re.compile(r"\b(?:candidates?|applicants?|residents?|based|located|residing|location)\b", re.I)


@dataclass(frozen=True)
class TextFacts:
    """What a full description says about where the work is done and who may apply."""
    modes: frozenset = frozenset()
    countries: frozenset = frozenset()
    preferred: frozenset = frozenset()
    remote_choice: bool = False                     # remote is one of the choices of a labelled value


_NO_FACTS = TextFacts()
# Raise the number when the reading changes. The saved file is also bound to the source files, but an
# application that is still running during an update saves its old answers beside the new files.
_facts = TextResults("work 3", lambda facts: [sorted(facts.modes), sorted(facts.countries), sorted(facts.preferred),
                                              facts.remote_choice],
                     lambda saved: TextFacts(*map(frozenset, saved[:3]), saved[3]))


def read_description(text) -> TextFacts:
    """Read once per distinct text and process; only a digest and the facts are kept."""
    if not text:
        return _NO_FACTS
    return _facts.get(digest(text), lambda: _read_description(str(text)))


def has_word(text, words) -> bool:
    for word in words:
        if word in text:
            return True
    return False


def _day_count(match) -> int:
    groups = match.groupdict()
    value = (groups.get("a") or groups.get("b") or "").casefold()
    return _NUMBER.get(value) or int(value)


def _works_from_home(line, sentence) -> bool:
    found = _FROM_HOME.search(sentence)
    return bool(found and not _GENERAL.search(line) and not _WEAK.search(sentence)
                and not _FROM_HOME_LIMITED.search(sentence) and not _FROM_HOME_DENIED.search(sentence[:found.start()]))


def _read_description(text) -> TextFacts:
    other = _OTHER_JOBS.search(text, 300)
    text = re.sub(_US_DOTS, "US", text[:other.start()] if other else text)
    lines = [line for line in re.split(r"[!?;\n]+|(?<!\d)\.|\.(?!\d)", text) if has_word(line.casefold(), _KEYS)]
    if not lines:
        return _NO_FACTS
    kept, remote_lines = "\n".join(lines), "\n".join(line for line in lines if _REMOTE_KEY.search(line))
    modes = set()
    strong = remote_work_statement(remote_lines) if remote_lines else None
    if (strong is not None or (remote_lines and _REMOTE_LABEL.search(kept))
            or any(_REMOTE_LINE.search(part) and not _WEAK.search(part) for part in _sentences(remote_lines))
            or _REMOTE_OTHERWISE.search(text)):
        modes.add(REMOTE)
    # A label and its value can be on two lines.
    if _HYBRID_LABEL.search(kept) or _ON_SITE_OR_HYBRID_LABEL.search(kept):
        modes.add(HYBRID)
    if _ON_SITE_LABEL.search(kept):
        modes.add(ON_SITE)
    for line in lines:
        if not _OFFICE_KEY.search(line) or _GENERAL.search(line):
            continue
        parts = [line, *re.split(r":\s", line)[1:]]
        if any(_HYBRID_ROLE.search(part) for part in parts) or _REMOTE_DAYS.search(line):
            modes.add(HYBRID)
        if any(_ON_SITE_ROLE.search(part) for part in parts):
            modes.add(ON_SITE)
        days = _OFFICE_DAYS.search(line)
        if days and not _OPTIONAL_DAYS.search(line):
            modes.add(ON_SITE if _day_count(days) >= 5 else HYBRID)
    if not modes and any(_works_from_home(line, part) for line in lines for part in _sentences(line)):
        modes.add(REMOTE)
    countries = set(posting_location_statement(kept)) | (strong or set())
    preferred = set()
    for line in lines:
        if _APPLICANT_KEY.search(line) and not _STATEMENT_NEGATION.search(line):
            for match in _APPLICANTS_IN.finditer(line):
                countries |= _statement_countries(match["place"] or match["remote"])
        if _PREFERENCE.search(line):
            for clause in _PREFERENCE_CLAUSE.split(line):
                if _PREFERENCE.search(clause) and (_PREFERRED_PEOPLE.search(clause)
                                                   or fold(_PREFERENCE.sub(" ", clause)) in _COUNTRY_BY_NAME):
                    named = _countries(clause) | ({_COUNTRY_BY_NAME[name]} if (
                        name := fold(_PREFERENCE.sub(" ", clause))) in _COUNTRY_BY_NAME else set())
                    preferred |= named
    return TextFacts(frozenset(modes), frozenset(countries), frozenset(preferred),
                     bool(remote_lines and _REMOTE_CHOICE.search(kept)))


# ---------------------------------------------------------------- one job from its copies
@dataclass
class _Level:
    modes: set = field(default_factory=set)
    text_modes: set = field(default_factory=set)
    text_countries: set = field(default_factory=set)
    preferred: set = field(default_factory=set)
    places: list = field(default_factory=list)


@dataclass(frozen=True)
class Evidence:
    """One stored copy, reduced to what the classification needs. Holds no description text."""
    alert: Place
    title: frozenset
    text: TextFacts
    text_official: bool
    official: Place | None
    official_title: frozenset
    official_location: str
    page: Place | None
    residency_status: str
    alert_location: str


def evidence(job, residency=None) -> Evidence:
    """Read one row. A rejected page or an unproven link is never evidence."""
    status = job.get("enrichment_status") or job.get("previous_status")
    pasted = bool(job.get("manual_description_active"))
    rejected = status == "resolution_rejected"
    description = job.get("description")
    if (rejected and not pasted) or job.get("description_withheld"):
        description = None
    proven = not (rejected or job.get("link_unproven"))
    official_location = (str(job.get("official_resolved_location") or "").strip()
                         if proven and job.get("official_url_status") in OFFICIAL_STATUSES else "")
    page = job.get("resolved_candidate_location") if proven and description and not pasted and status == "enriched" else None
    residency_status = job.get("residency_status")
    if residency_status is None and residency is not None:
        residency_status = job_residency(dict(job, description=description), residency).status
    return Evidence(
        read_location(job.get("location")), title_modes(job.get("title")), read_description(description),
        bool(description and proven and not pasted and job.get("description_source") in OFFICIAL_TEXT_SOURCES),
        read_location(official_location) if official_location else None,
        title_modes(job.get("official_resolved_title")) if official_location else frozenset(),
        official_location, read_location(page) if page else None, residency_status or "",
        " ".join(str(job.get("location") or "").split()))


@dataclass(frozen=True)
class WorkLocation:
    work_type: str
    group: str
    label: str
    who: str
    type_from_text: bool = False                    # only the full description says it
    text_says_remote: bool = False
    official: Place | None = None
    official_location: str = ""
    # Not remote and elsewhere, no copy offers remote or is near, and no place is in an accepted state.
    far_from_home: bool = False

    @property
    def order(self) -> int:
        return GROUP_ORDER[self.group]


def _offers_remote(copy: Evidence) -> bool:
    """One copy names remote as a possibility, also when the employer's posting decides the type."""
    return (copy.text.remote_choice or REMOTE in copy.text.modes | copy.title | copy.official_title
            or any(place is not None and REMOTE in place.modes for place in (copy.alert, copy.official, copy.page))
            or any(_REMOTE_WEAK.search(text) for text in (copy.alert_location, copy.official_location)))


def _alert_near_home(copy: Evidence, home) -> bool:
    """A copy without an official place of its own, for a city near home. One page can serve several
    cities (J-04), so another copy's official place elsewhere never hides it."""
    return copy.official is None and _any_near(copy.alert.cities, home)


def _accepted_places(copies, candidate) -> tuple[list, bool]:
    """The places in a state where the candidate may move, within the state of the resume's home, and
    whether another name could be in one. As everywhere, a copy's official posting decides when it
    names a place; one such place is enough."""
    home = candidate.home
    states = residency_eligibility.accepted_states() if home is not None else frozenset()
    if (home and (home.state or candidate.residency.state)) not in states:
        return [], False
    places = []
    for copy in copies:
        named = copy.official is not None and (copy.official.cities or copy.official.states)
        places += [copy.official] if named else [place for place in (copy.page, copy.alert) if place is not None]
    return ([place for place in places if place.in_states & states],
            any(_could_mean(name, state) for place in places for name in place.names for state in states))


def _accepted_words(places, home) -> str:
    """"in California (not near you)", or "(place not clear)" when it could be near home."""
    states = residency_eligibility.accepted_states()
    names = sorted({US_REGIONS[state].title() for place in places for state in place.in_states & states})
    cities = [city for place in places for city in place.cities if (
        city.rpartition(", ")[2] if ", " in city else _state_of_name(city) or _state_of_title_city(city)) in states]
    # "San Francisco, Seattle, New York": the reader kept another city of the list.
    unnamed = any(place.in_states & states - place.states and not set(place.cities) & set(cities) for place in places)
    near = "not near you" if (cities or unnamed) and not any(_may_be_near(city, home) for city in cities) else "place not clear"
    return f"in {' or '.join(names)} ({near})"


def classify(copies, candidate: Candidate) -> WorkLocation:
    """The work type, group and plain words for one job. ``copies``: its ``Evidence`` rows."""
    official, other = _Level(), _Level()
    for copy in copies:
        level = official if copy.text_official else other
        level.text_modes |= copy.text.modes
        level.text_countries |= copy.text.countries
        level.preferred |= copy.text.preferred
        if copy.official is not None:
            official.modes |= copy.official.modes | copy.official_title
            official.places.append(copy.official)
        other.modes |= copy.alert.modes | copy.title | (copy.page.modes if copy.page else frozenset())
        other.places += [place for place in (copy.page, copy.alert) if place is not None]
    deciding = official if official.modes or official.text_modes else other
    modes = deciding.modes | deciding.text_modes
    work_type = (NOT_STATED if not modes else CONFLICTING if REMOTE in modes and len(modes) > 1 else
                 REMOTE if REMOTE in modes else HYBRID if HYBRID in modes else ON_SITE)
    from_text = bool(deciding.text_modes) and not deciding.modes

    who = _who(official, other, candidate.country, work_type)
    preferred = (official.preferred or other.preferred) - {candidate.country}
    if candidate.country in (official.preferred or other.preferred):
        preferred = set()
    residency_blocked = (any(copy.residency_status == INELIGIBLE for copy in copies)
                         and not any(copy.residency_status == "ELIGIBLE" for copy in copies))
    near, known = _near_home(official.places, other.places, candidate)
    accepted, maybe_accepted = _accepted_places(copies, candidate)
    known = known and not maybe_accepted            # "Pasadena": not certain, so not elsewhere
    if who == NOT_OPEN or residency_blocked:
        group = "not_open"
    elif work_type == REMOTE:
        group = "remote_open" if who == OPEN and not preferred else "remote_check"
    elif work_type == CONFLICTING:
        group = "unclear"
    elif near:
        group = {HYBRID: "hybrid_local", ON_SITE: "onsite_local"}.get(work_type, "local_type_unknown")
    elif accepted:
        group = ACCEPTED_STATE                      # so never far from home
    else:
        group = "elsewhere" if work_type != NOT_STATED and known else "unclear"
    label = _label(work_type, group, who, preferred, near, known, candidate,
                   _accepted_words(accepted, candidate.home) if group == ACCEPTED_STATE else "")
    named = next((copy for copy in copies if copy.official is not None), None)
    text_says_remote = REMOTE in official.text_modes | other.text_modes
    return WorkLocation(work_type, group, label, who, from_text, text_says_remote, named.official if named else None,
                        named.official_location if named else "",
                        group == "elsewhere" and candidate.home is not None and not any(
                            _offers_remote(copy) or _alert_near_home(copy, candidate.home) for copy in copies))


def _who(official, other, country, work_type) -> str:
    """Open, not open or not clear. The employer's words first; nothing is guessed."""
    if not country:
        return NOT_CLEAR
    stated = official.text_countries or other.text_countries
    from_official_text = bool(official.text_countries)

    def named(places):
        every = set().union(*(place.countries for place in places)) if places else set()
        remote = set().union(*(place.remote_countries for place in places)) if places else set()
        return every, (remote if work_type == REMOTE and remote else every)

    official_all, official_named = named(official.places)
    _, other_named = named(other.places)
    if stated:
        if country in stated:
            return OPEN
        located = official_all or (set() if from_official_text else other_named)
        return NOT_CLEAR if country in located else NOT_OPEN
    if official_all:
        if country in official_named:
            return OPEN
        return NOT_CLEAR if country in official_all else NOT_OPEN
    if other_named:
        return OPEN if country in other_named else NOT_OPEN
    return NOT_CLEAR


def _near_home(official, other, candidate) -> tuple[bool, bool]:
    """(near home, the place is known). The official place first, when it names one."""
    for places in (official, other):
        cities = {city for place in places for city in place.cities}
        if cities:
            near = _any_near(frozenset(cities), candidate.home)
            return near, near or not all(_may_be_near(city, candidate.home) for city in cities)
    states = set().union(*(place.states for place in [*official, *other])) if official or other else set()
    countries = set().union(*(place.countries for place in [*official, *other])) if official or other else set()
    elsewhere = bool(states and candidate.residency.state and candidate.residency.state not in states)
    return False, elsewhere or bool(countries and candidate.country and candidate.country not in countries)


@lru_cache(maxsize=65536)
def _any_near(cities, home) -> bool:
    return home is not None and any(home.contains(city) or neighborhoods.near_home(city, home) == neighborhoods.NEAR
                                    for city in cities)


@lru_cache(maxsize=65536)
def _may_be_near(city, home) -> bool:
    """The name could mean a place near home, so it is not "elsewhere": "Portland" without a state,
    a neighborhood name shared with another metro area, or a place of the home state that neither
    the metro tables nor the USGS populated places list."""
    if home is None or not home.state:
        return False
    verdict = neighborhoods.near_home(city, home)       # a neighborhood the metro tables do not list
    if verdict is not None:
        return verdict != neighborhoods.NOT_NEAR
    name, _, state = city.rpartition(", ")
    if name:
        return state == home.state and not (us_metro.place_states(name) or us_metro.cbsa_for_county(name, state)
                                            or us_metro.cbsa_for_title(city))
    bare = re.sub(r"^greater\s+|\s+(?:metro(?:politan)?\s+)?area$|\s+metro$", "", city.strip(), flags=re.I)
    return home.contains(f"{bare}, {home.state}")


def _label(work_type, group, who, preferred, near, known, candidate, accepted="") -> str:
    text = {NOT_STATED: "Work type not stated", CONFLICTING: "Work type unclear: sources disagree"}.get(work_type, work_type)
    if group == "not_open":
        if who == NOT_OPEN:
            return f"{text} · Not open to {country_label(candidate.country)} applicants"
        return f"{text} · Not open to applicants in your state"
    if work_type == REMOTE:
        if who != OPEN:
            return f"{text} · Check where they hire"
        return text + (f" · {', '.join(sorted(map(country_label, preferred)))} preferred" if preferred else "")
    if near:
        return f"{text}, near you" if work_type in (HYBRID, ON_SITE) else f"Near you · {text}"
    if accepted:
        return f"{text}, {accepted}" if work_type in (HYBRID, ON_SITE) else f"{accepted[0].upper()}{accepted[1:]} · {text}"
    if work_type in (HYBRID, ON_SITE) and candidate.home is not None:
        return f"{text}, not near you" if known else f"{text}, place not clear"
    return text


def outside_accepted() -> str:
    """", outside California", for the texts that say why a job is left out."""
    names = sorted(US_REGIONS[state].title() for state in residency_eligibility.accepted_states())
    return f", outside {' and '.join(names)}" if names else ""


# ---------------------------------------------------------------- the location shown on the card
def _tidy(text) -> str:
    text = _SAVED_COUNTRIES.sub("", unescape(str(text or "")))
    text = re.sub(r"\{[^{}]*\}", "", text)          # a raw structured value saved with the location
    text = re.sub(r"(?:\bUNAVAILABLE\b,?\s*)+", "", text).strip(" ,")
    text = re.sub(r"\s+,", ",", " ".join(text.split()))
    return text if len(text) <= 120 else text[:117].rsplit(" ", 1)[0] + "…"


_MODE_LABEL = re.compile(r"\s*\((?:hybrid|on-?\s?site|in-?\s?office)\)", re.I)


def shown_location(copy: Evidence, work: WorkLocation, country="") -> str:
    """The advertised location, or the official one when it says something else."""
    alert, official = copy.alert_location, work.official
    text, place = alert, copy.alert
    if official is not None and (shown := _tidy(work.official_location)):
        same_city = bool({fold(city) for city in official.cities} & {fold(city) for city in place.cities})
        same = same_city or (not official.cities and not place.cities and official.countries == place.countries)
        if not same or (official.modes and (REMOTE in official.modes) != (REMOTE in place.modes)):
            # Nothing to compare when the alert only said less: "Remote" and "Remote - US".
            adds_only = (not place.cities and place.countries <= official.countries
                         and (not country or country in official.countries)
                         and (place.modes <= official.modes or not official.cities))
            place = official
            # The text says remote: the official city is the reporting office, not a contradiction.
            office = work.text_says_remote and work.who == OPEN and REMOTE not in official.modes and official.cities
            text = shown if adds_only or office or not alert else f"{shown} (alert said {alert})"
    if (work.work_type == REMOTE and place.cities and REMOTE not in place.modes
            and text in (alert, _tidy(work.official_location))):
        return f"Remote (office in {_MODE_LABEL.sub('', text)})"
    return text


FIELDS = ("work_type", "work_group", "work_label", "work_location", "far_from_home")


def fields(copy: Evidence, work: WorkLocation, country="") -> dict:
    return {"work_type": work.work_type, "work_group": work.group, "work_label": work.label,
            "work_location": shown_location(copy, work, country), "far_from_home": work.far_from_home}


# ---------------------------------------------------------------- order
def newest(job) -> float:
    from datetime import datetime, timezone
    value = job.get("discovered_at")
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return float("-inf")
    if not isinstance(value, datetime):
        return float("-inf")
    return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).timestamp()


def order_key(job, group=None) -> tuple:
    """The group, then the highest AI score, then the newest."""
    score = job.get("ai_score")
    return (GROUP_ORDER.get(group or job.get("work_group"), GROUP_ORDER["unclear"]), score is None,
            -(score or 0), -newest(job))
