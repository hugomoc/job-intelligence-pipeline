"""The candidate's home area, read from the active resume. Scheduling hint only.

The residential city, state and ZIP Code are parsed deterministically from the
contact header of the active resume's stored text (the existing resume
extraction output, resume_profiles.redacted_resume_text). No AI call, no network
request and no question to the user. The home area is resolved offline:

1. metropolitan/micropolitan area (CBSA) from the ZIP Code or the city/state;
2. otherwise the unambiguous city/state itself;
3. otherwise none: no local preference.

Nothing here grants or removes eligibility (residency_eligibility is unchanged).
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from src.enrichment.job_identity import US_REGIONS, _city_state
from src.geography import us_metro

_STATE_NAMES = {name: code for code, name in US_REGIONS.items()}
_STATE = "|".join(sorted(map(re.escape, [*US_REGIONS, *(name.title() for name in US_REGIONS.values())]),
                         key=len, reverse=True))
_HEADER_LINES = 15
_HEADING_WORD = (r"(?:professional|work|career|relevant|selected|technical|core|key|summary|profile|objective|"
                 r"experience|employment|history|education|skills|projects|certifications?|publications|awards|"
                 r"qualifications|competencies|highlights)")
# A heading is a line made only of heading words ("Employment History", "Experience & Projects"),
# optionally followed by a colon and inline content ("Professional Experience: Example Corp").
_SECTION = re.compile(rf"^\s*{_HEADING_WORD}(?:\s*(?:&|and|/|,)?\s*{_HEADING_WORD})*\s*(?::.*)?$", re.IGNORECASE)
# An employment or education entry ("2019 - Present", "Jan 2020 – Dec 2022") ends the contact header.
_DATE_RANGE = re.compile(
    r"\b(?:19|20)\d{2}\s*(?:-|–|—|to)\s*(?:[A-Za-z]{3,9}\.?\s+)?(?:(?:19|20)\d{2}|present|current|now)\b",
    re.IGNORECASE)
_SEGMENTS = re.compile(r"\s*(?:\||•|·|•|●|\t|\s{3,}|;)\s*")
_CITY_STATE_ZIP = re.compile(
    rf"(?P<city>[A-Za-z][A-Za-z .'\-]{{0,40}}?),\s*(?P<state>{_STATE})\.?(?:\s+(?P<zip>\d{{5}})(?:-\d{{4}})?)?")
_ZIP_ONLY = re.compile(r"(?P<zip>\d{5})(?:-\d{4})?")
# Relocation, preference and work-authorization text never states where the candidate lives.
_NOT_RESIDENCE = re.compile(
    r"\b(?:remote|relocat\w*|moving|move to|open to|willing|seeking|target\w*|prefer\w*|desired|interested|"
    r"available|visa|citizen\w*|authori[sz]\w*)\b", re.IGNORECASE)


@dataclass(frozen=True)
class ResumeLocation:
    city: str | None = None
    state: str | None = None
    zip_code: str | None = None


def _state_code(value):
    if len(value) == 2:
        return value if value.isupper() and value in US_REGIONS else None
    return _STATE_NAMES.get(value.casefold())


def parse_resume_location(text) -> ResumeLocation | None:
    """One residential location from the contact header, or None if absent or conflicting."""
    found = set()
    skip_next = False
    for number, line in enumerate(str(text or "").splitlines()):
        if number >= _HEADER_LINES or (_SECTION.match(line) and number) or _DATE_RANGE.search(line):
            break
        if skip_next:                       # the value line under "Open to relocation:"
            skip_next = bool(not line.strip())
            continue
        for segment in _SEGMENTS.split(line.strip()):
            segment = segment.strip(" ,")
            if _NOT_RESIDENCE.search(segment):
                # Everything after relocation or preference text on the same line is a
                # destination ("Relocating to: Seattle, WA | Denver, CO"); a trailing
                # label ("Open to relocation:") governs the next line.
                skip_next = segment.endswith(":")
                break
            if not segment or "REDACTED" in segment:
                continue
            match = _CITY_STATE_ZIP.fullmatch(segment)
            if match:
                state = _state_code(match["state"])
                if state:
                    found.add(ResumeLocation(" ".join(match["city"].split()), state, match["zip"]))
                continue
            match = _ZIP_ONLY.fullmatch(segment)
            if match:
                found.add(ResumeLocation(zip_code=match["zip"]))
    if len(found) == 2:
        # "San Diego, CA" and a separate "92101" segment describe one address.
        full, bare = sorted(found, key=lambda loc: loc.city is None)
        if full.city and not full.zip_code and bare.city is None:
            return ResumeLocation(full.city, full.state, bare.zip_code)
    return next(iter(found)) if len(found) == 1 else None


@dataclass(frozen=True)
class HomeArea:
    """Where the candidate lives, at the most specific unambiguous level."""
    basis: str                  # "metro" (CBSA) or "city"
    cbsa: str | None = None
    city: str | None = None     # normalized; set for the city basis and when known
    state: str | None = None

    @property
    def key(self):
        """Stable, non-identifying-in-isolation scheduling context for restart tokens."""
        return f"cbsa:{self.cbsa}" if self.basis == "metro" else f"city:{self.city}|{self.state}"

    def contains(self, place) -> bool:
        """Is a work-location label (mode words removed) inside the home area?"""
        place = str(place or "").strip()
        pair = _city_state(place)
        if pair:
            city, state = us_metro.normalize_place(pair[0]), pair[1]
            if self.basis == "metro":
                code = us_metro.cbsa_for_place(city, state)
                if code is None and city.endswith((" county", " parish", " borough")):
                    code = us_metro.cbsa_for_county(city, state)
                if code is not None:
                    return code == self.cbsa
                code = us_metro.cbsa_for_title(place)     # "Seattle-Tacoma-Bellevue, WA"
                if code is not None:
                    return code == self.cbsa
            return bool(self.city) and (city, state) == (self.city, self.state)
        if self.basis != "metro" or not place:
            return False
        return self.cbsa in {us_metro.cbsa_for_metro_label(place), us_metro.cbsa_for_county(place)}


def resolve_home_area(location: ResumeLocation | None) -> HomeArea | None:
    if location is None:
        return None
    city = us_metro.normalize_place(location.city) if location.city else None
    by_zip = us_metro.cbsa_for_zip(location.zip_code) if location.zip_code else None
    by_place = us_metro.cbsa_for_place(city, location.state) if city else None
    if city and location.zip_code and _conflicting(city, location.state, location.zip_code):
        return None                                         # conflicting evidence: not reliable
    if by_zip and by_place and by_zip != by_place:
        return None
    code = by_zip or by_place
    if code:
        return HomeArea("metro", code, city, location.state if city else None)
    if city and location.state and us_metro.counties_for_place(city, location.state) is not None:
        return HomeArea("city", None, city, location.state)   # a real Census place only
    return None


def _conflicting(city, state, zip_code) -> bool:
    """City/state and ZIP Code disagree, whether or not either resolves to a metro.

    The ZIP Code's area must lie in the stated state, and must share a county with
    the named place when that place is known. A ZIP Code with no Census area is not
    evidence either way.
    """
    zip_counties = us_metro.counties_for_zip(zip_code)
    if zip_counties is None:
        return False
    if state not in {us_metro.county_state(geoid) for geoid in zip_counties}:
        return True
    place_counties = us_metro.counties_for_place(city, state)
    return place_counties is not None and not (zip_counties & place_counties)


def _active_resume_text(resume_hash, connection=None):
    if not resume_hash:
        return None
    from contextlib import nullcontext
    from src import database
    with (nullcontext(connection) if connection is not None else database.get_connection()) as c:
        try:
            from src.candidate_assessments import latest_candidate_resume
            active = latest_candidate_resume(c, resume_hash)
        except Exception:
            active = resume_hash
        try:
            row = c.execute("SELECT redacted_resume_text FROM resume_profiles WHERE resume_hash = ?",
                            [active]).fetchone()
        except Exception:
            return None
    return row[0] if row else None


def home_area_for_resume(resume_hash, connection=None) -> HomeArea | None:
    """The active resume's home area; None when there is no reliable location."""
    return resolve_home_area(parse_resume_location(_active_resume_text(resume_hash, connection)))


_COUNTRY_LINE_PARTS = 3


def parse_resume_country(text) -> str:
    """The country (ISO code) of an address outside the US in the contact header ("Toronto, ON, Canada"),
    or an empty string. A US address needs no country: its state names it (``parse_resume_location``)."""
    from src.geography.world_cities import COUNTRY_NAMES, fold
    codes = {fold(name): code for code, name in COUNTRY_NAMES.items()} | {"uk": "GB", "usa": "US"}
    found = set()
    for number, line in enumerate(str(text or "").splitlines()):
        if number >= _HEADER_LINES or (_SECTION.match(line) and number) or _DATE_RANGE.search(line):
            break
        for segment in _SEGMENTS.split(line.strip()):
            if _NOT_RESIDENCE.search(segment):
                break
            parts = [part.strip() for part in segment.strip(" ,").split(",")]
            if 2 <= len(parts) <= _COUNTRY_LINE_PARTS and fold(parts[-1]) in codes:
                found.add(codes[fold(parts[-1])])
    return next(iter(found)) if len(found) == 1 else ""


def candidate_for_resume(resume_hash, connection=None):
    """Home area, country and residency of the active resume (src/work_location.py).

    A resume without an address gives no home area; its country and residency then stay the
    configured ones, which the residency rules already use.
    """
    from src.geography.world_cities import COUNTRY_NAMES
    from src.residency_eligibility import Residency, configured_residency
    from src.work_location import Candidate
    text = _active_resume_text(resume_hash, connection)
    location = parse_resume_location(text)
    if location is not None and location.state:
        return Candidate.of(Residency("US", location.state), resolve_home_area(location))
    home, country = resolve_home_area(location), parse_resume_country(text)
    if country and country != "US":
        return Candidate(home, country, Residency(COUNTRY_NAMES[country] if country != "GB" else "GB"))
    return Candidate.of(configured_residency(), home)
