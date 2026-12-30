"""Offline US metropolitan/micropolitan area lookups from vendored Census tables.

No network access. Tables are built by scripts/build_us_metro_tables.py from the
public US Census Bureau files listed in src/geography/census/SOURCES.md. Every
lookup returns a CBSA code only when the answer is unambiguous; otherwise None.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

CENSUS_DIR = Path(__file__).resolve().parent / "census"
_TOKEN = {"st": "saint", "ste": "sainte", "ft": "fort", "mt": "mount"}


def normalize_place(text) -> str:
    """Case-folded place name with periods removed, dashes unified and common
    abbreviations expanded (St./Saint, Ft./Fort, Mt./Mount)."""
    text = re.sub(r"[‐-―]", "-", str(text or "")).casefold().replace(".", " ").replace(",", " ")
    words = [_TOKEN.get(word, word) for word in text.split()]
    return " ".join(words)


@dataclass(frozen=True)
class _Tables:
    cbsa: dict          # code -> (kind, title)
    zips: dict          # zip5 -> code (majority of land area)
    zip_counties: dict  # zip5 -> frozenset(county GEOIDs)
    county_by_id: dict  # county GEOID -> (name, state, code | "-" | "?")
    places: dict        # (place, state) -> code, only when every county is in that one CBSA
    place_counties: dict  # (place, state) -> frozenset(county GEOIDs)
    place_areas: dict   # place -> {CBSA codes or "?"} of same-named places in metropolitan areas
    counties: dict      # (county, state) -> code or ""
    county_states: dict  # county -> {(state, code or "")}
    principal: dict     # principal-city name -> {codes}
    titles: dict        # normalized CBSA title -> {codes}


def _rows(name):
    path = CENSUS_DIR / name
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as handle:
        return [line.rstrip("\n").split("\t") for line in handle if line.strip()]


def _principal_names(title):
    """All hyphen-joined runs of the city part of a CBSA title.

    "San Diego-Chula Vista-Carlsbad, CA" -> san diego, chula vista, carlsbad,
    san diego-chula vista, ...; "Winston-Salem, NC" -> winston, salem, winston-salem.
    """
    cities = title.split(",", 1)[0].split("-")
    return {normalize_place("-".join(cities[start:end]))
            for start in range(len(cities)) for end in range(start + 1, len(cities) + 1)}


@lru_cache(maxsize=1)
def tables() -> _Tables:
    cbsa = {row[0]: (row[1], row[2]) for row in _rows("cbsa.tsv")}
    county_by_id = {geoid: (name, state, code) for geoid, name, state, code in _rows("county_cbsa.tsv")}
    counties, county_states = {}, {}
    for name, state, code in county_by_id.values():
        code = code if code not in ("-", "?") else ""
        counties[(name, state)] = code
        county_states.setdefault(name, set()).add((state, code))
    place_counties, places, place_areas = {}, {}, {}
    for name, state, ids in _rows("place_county.tsv"):
        ids = frozenset(ids.split(","))
        place_counties[(name, state)] = ids
        codes = {county_by_id.get(geoid, ("", "", "?"))[2] for geoid in ids}
        if len(codes) == 1 and codes <= cbsa.keys():
            places[(name, state)] = next(iter(codes))
        for code in codes:
            if code == "?" or cbsa.get(code, ("",))[0] == "metro":
                place_areas.setdefault(name, set()).add(code)
    principal, titles = {}, {}
    for code, (_, title) in cbsa.items():
        titles.setdefault(normalize_place(title), set()).add(code)
        for name in _principal_names(title):
            principal.setdefault(name, set()).add(code)
    return _Tables(cbsa, {zip_code: code for zip_code, code in _rows("zip_cbsa.tsv")},
                   {zip_code: frozenset(ids.split(",")) for zip_code, ids in _rows("zip_county.tsv")},
                   county_by_id, places, place_counties, place_areas, counties, county_states,
                   principal, titles)


def available() -> bool:
    return bool(tables().cbsa)


def cbsa_title(code):
    entry = tables().cbsa.get(code)
    return entry[1] if entry else None


def _zip5(zip_code):
    match = re.fullmatch(r"\s*(\d{5})(?:-\d{4})?\s*", str(zip_code or ""))
    return match[1] if match else None


def cbsa_for_zip(zip_code):
    return tables().zips.get(_zip5(zip_code))


def counties_for_zip(zip_code):
    """Every county the ZIP Code's ZCTA overlaps, or None when no ZCTA is known."""
    return tables().zip_counties.get(_zip5(zip_code))


def counties_for_place(city, state):
    """Every county of every same-named Census place in the state, or None if no such place."""
    return tables().place_counties.get((normalize_place(city), str(state or "").upper()))


def county_state(geoid):
    entry = tables().county_by_id.get(geoid)
    return entry[1] if entry else None


def cbsa_for_place(city, state):
    return tables().places.get((normalize_place(city), str(state or "").upper())) or None


def cbsa_for_county(name, state=None):
    """A county label; without a state only when the county name is unique nationally."""
    name = normalize_place(name)
    if state:
        return tables().counties.get((name, str(state).upper())) or None
    found = tables().county_states.get(name, set())
    return next(iter(found))[1] or None if len(found) == 1 else None


_METRO_LABEL = re.compile(
    r"^(?:greater\s+)?(?P<name>.+?)\s+(?:metropolitan|metro)(?:\s+area)?$"
    r"|^greater\s+(?P<greater>.+?)(?:\s+area)?$"
    r"|^(?P<area>.+?)\s+area$", re.IGNORECASE)
_AREA_SUFFIX = re.compile(r"\s+(?:(?:metropolitan|micropolitan)(?:\s+statistical)?|metro|micro)(?:\s+area)?$")


def cbsa_for_title(label):
    """An exact CBSA title, state suffix included ("Seattle-Tacoma-Bellevue, WA"),
    optionally followed by "Metropolitan Statistical Area", "Metro Area" and the like.
    None unless exactly one CBSA has that title."""
    text = normalize_place(label)
    for candidate in (text, _AREA_SUFFIX.sub("", text)):
        codes = tables().titles.get(candidate, set())
        if len(codes) == 1:
            return next(iter(codes))
    return None


def metro_title_states(name, first_only=False) -> set:
    """The states ("CA", "NC-SC") of every metropolitan area whose title names this city; with
    ``first_only``, of those that name it first: "Richmond, VA", not "Houston-Pasadena-..., TX"."""
    name, found = normalize_place(name), set()
    for code in tables().principal.get(name, ()):
        kind, title = tables().cbsa[code]
        cities, _, states = title.rpartition(", ")
        if kind == "metro" and (not first_only or normalize_place(cities.split("-")[0]) == name):
            found.add(states)
    return found


def cbsa_for_name(name):
    """The one CBSA a bare place name refers to, or None if it is ambiguous.

    The name must be a principal city of exactly one CBSA title and must not be a
    state name. It is ambiguous when a same-named Census place anywhere in the
    country lies in a different metropolitan area, or in an area that cannot be
    determined. Same-named places in micropolitan areas or outside every CBSA do
    not count unless they are themselves principal cities.
    """
    from src.enrichment.job_identity import US_REGIONS
    name = normalize_place(name)
    if not name or name in US_REGIONS.values():
        return None
    codes = tables().principal.get(name, set())
    if len(codes) != 1:
        return None
    code = next(iter(codes))
    return code if tables().place_areas.get(name, set()) <= {code} else None


def cbsa_for_metro_label(label):
    """"Greater X Area", "X Metropolitan Area", "X Metro", an exact CBSA title, or a
    bare X with no state. X must name one CBSA (see cbsa_for_name)."""
    titled = cbsa_for_title(label)
    if titled:
        return titled
    text = normalize_place(label)
    match = _METRO_LABEL.match(text)
    name = (match["name"] or match["greater"] or match["area"]).strip() if match else text
    return cbsa_for_name(name)


@lru_cache(maxsize=1)
def _place_states() -> dict:
    states: dict = {}
    for name, state in tables().place_counties:
        states.setdefault(name, set()).add(state)
    return states


def place_states(name) -> frozenset:
    """Every state with a Census place of this exact (normalized) name; empty if none."""
    return frozenset(_place_states().get(normalize_place(name), ()))
