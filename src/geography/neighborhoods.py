"""Could a neighborhood name be near home? Offline, from the USGS GNIS populated places.

The Census metro tables list cities and Census places, not neighborhoods such as La Jolla,
Rancho Bernardo or Buckhead. ``places.tsv.gz`` (built by scripts/build_gnis_places.py, see
gnis/SOURCES.md) adds every other USGS populated place with its counties, and each county is
mapped to the existing metro areas.

Decided by the candidate's home (user decision, December 24, 2026), only for the location
order, the card and the filter. Never use this to decide that two postings are the same job
or that a job board posting matches an alert.

- "Name, ST": near home when one of the same-named places in that state lies in the home
  metro area, also when the name is shared; not near home when none does.
- A name alone: near home only when one copy lies in the home metro area and the name is not
  also a city or neighborhood in another metropolitan area; "not known" when it is.
- A name that is a Census place in that state means the Census place: the same rule is applied
  to its Census copies only (Buckhead, GA, in Morgan County, Atlanta metro, and in Bryan County),
  and the metro tables decide otherwise, as before. A USGS neighborhood of the same name does not
  count: Mountain View, CA is the city near San Jose, not the San Diego neighborhood.
"""
from __future__ import annotations

import gzip
from functools import lru_cache
from pathlib import Path

from src.geography import us_metro

GNIS_TABLE = Path(__file__).resolve().parent / "gnis" / "places.tsv.gz"
NEAR, NOT_NEAR, NOT_KNOWN = "near", "not_near", "not_known"
_STATES = frozenset(state for _, state, _ in us_metro.tables().county_by_id.values())


@lru_cache(maxsize=1)
def _places() -> dict:
    """(normalized name, state) -> frozenset(county GEOIDs) the Census place table does not list.

    For a name that is also a Census place, these extra copies count only for a name alone."""
    if not GNIS_TABLE.exists():
        return {}
    with gzip.open(GNIS_TABLE, "rt", encoding="utf-8") as handle:
        rows = (line.rstrip("\n").split("\t") for line in handle if line.strip())
        return {(name, state): frozenset(ids.split(",")) for name, state, ids in rows}


def _areas(counties) -> frozenset:
    """The metro or micro area of each county: a CBSA code, "-" outside every area, "?" unknown."""
    by_id = us_metro.tables().county_by_id
    return frozenset(by_id.get(geoid, ("", "", "?"))[2] for geoid in counties)


@lru_cache(maxsize=1)
def _areas_by_name() -> dict:
    """Normalized name -> the areas of every same-named Census place or GNIS place, in any state."""
    found: dict = {}
    for (name, _), counties in us_metro.tables().place_counties.items():
        found.setdefault(name, set()).update(_areas(counties))
    for (name, _), counties in _places().items():
        found.setdefault(name, set()).update(_areas(counties))
    return found


@lru_cache(maxsize=1024)
def _metro_states(cbsa) -> frozenset:
    return frozenset(state for _, state, code in us_metro.tables().county_by_id.values() if code == cbsa)


def listed_in(name, state) -> bool:
    """USGS lists a populated place of this name in the state, besides the Census places."""
    return (us_metro.normalize_place(name), state) in _places()


def available() -> bool:
    return bool(_places())


def near_home(label, home) -> str | None:
    """NEAR, NOT_NEAR or NOT_KNOWN for a work-location label; None when this table says nothing.

    ``home`` is a ``candidate_location.HomeArea``; only a metro-area home is used.
    """
    if home is None or getattr(home, "basis", None) != "metro" or not home.cbsa:
        return None
    text = " ".join(str(label or "").split())
    name, comma, state = text.rpartition(", ")
    if comma and state in _STATES:
        name = us_metro.normalize_place(name)
        census = us_metro.counties_for_place(name, state) if name else None
        if census is not None:
            return NEAR if home.cbsa in _areas(census) else None   # otherwise the metro tables decide
        counties = _places().get((name, state))
        if not counties:
            return None
        areas = _areas(counties)
        if home.cbsa in areas:
            return NEAR
        # A county with no known area (Connecticut) could be near only if the home metro reaches that state.
        return NOT_KNOWN if "?" in areas and state in _metro_states(home.cbsa) else NOT_NEAR
    return _name_alone(us_metro.normalize_place(text), home.cbsa)


def _name_alone(name, home_cbsa) -> str | None:
    from src.enrichment.job_identity import US_REGIONS
    if not name or name in US_REGIONS.values():
        return None
    areas = _areas_by_name().get(name, set())
    if home_cbsa not in areas:
        return None
    elsewhere = {area for area in areas - {home_cbsa}
                 if area == "?" or us_metro.tables().cbsa.get(area, ("",))[0] == "metro"}
    return NOT_KNOWN if elsewhere else NEAR
