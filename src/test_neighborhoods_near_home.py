"""Neighborhoods near home (user request and decision, December 24, 2026).

La Jolla, CA went to "Place or type not known" for a San Diego resume: the Census metro tables
list cities, not neighborhoods. The USGS GNIS populated places add them with their counties.
Decided by the candidate's home, only for the location order, the card and the filter.
Offline: no network, no model calls.
"""
from pathlib import Path

import pytest

from src.candidate_location import ResumeLocation, resolve_home_area
from src.residency_eligibility import Residency
from src.test_location_order import ME, result, row
from src.work_location import Candidate


def nb():
    """Imported per test, so the tests that read the groups also run (and fail) without the module."""
    from src.geography import neighborhoods
    return neighborhoods


def resume(city, state):
    return Candidate.of(Residency("US", state), resolve_home_area(ResumeLocation(city, state)))


ATLANTA, LOS_ANGELES, SEATTLE = resume("Atlanta", "GA"), resume("Los Angeles", "CA"), resume("Seattle", "WA")


# ---------------------------------------------------------------- the places the user named
@pytest.mark.parametrize("location, expected", [
    ("La Jolla, CA (On-site)", (4, "On-site, near you")),
    ("La Jolla, CA (Hybrid)", (3, "Hybrid, near you")),
    ("La Jolla, CA", (5, "Near you · Work type not stated")),
    ("Rancho Bernardo, CA (On-site)", (4, "On-site, near you")),
    ("Rancho Bernardo, California (Hybrid)", (3, "Hybrid, near you")),
])
def test_san_diego_neighborhoods_are_near_a_san_diego_home(location, expected):
    assert result(row(location))[1:3] == expected


def test_sorrento_valley_is_not_in_the_usgs_file_and_stays_not_known():
    assert nb().near_home("Sorrento Valley, CA", ME.home) is None
    assert result(row("Sorrento Valley, CA (On-site)"))[1:3] == (5.5, "On-site, in California (place not clear)")


# ---------------------------------------------------------------- a name shared by two counties
def test_a_shared_name_is_near_when_one_copy_is_in_the_home_metro():
    # La Jolla, CA: San Diego County and Orange County (Los Angeles metro area).
    assert result(row("La Jolla, CA (On-site)"))[1] == 4
    assert result(row("La Jolla, CA (On-site)"), me=LOS_ANGELES)[1] == 4
    # Buckhead, GA: Census places in Morgan County (Atlanta metro) and Bryan County (Savannah).
    assert result(row("Buckhead, GA (Hybrid)"), me=ATLANTA)[1:3] == (3, "Hybrid, near you")
    assert result(row("Buckhead, GA (Hybrid)"), me=resume("Athens", "GA"))[1] == 7


def test_a_shared_name_with_no_copy_in_the_home_metro_is_not_near_home():
    assert result(row("La Jolla, CA (On-site)"), me=SEATTLE)[1:3] == (7, "On-site, not near you")
    assert result(row("Buckhead, GA (On-site)"))[1:3] == (7, "On-site, not near you")
    assert result(row("Brooklyn, NY (Hybrid)"))[1] == 7


# ---------------------------------------------------------------- a name without a state
def test_a_name_alone_counts_only_when_no_other_metro_has_it():
    assert result(row("Rancho Bernardo (On-site)"))[1:3] == (4, "On-site, near you")
    # Orange County, in the Los Angeles metro area, has a La Jolla too.
    assert result(row("La Jolla (On-site)"))[1:3] == (6, "On-site, place not clear")
    assert nb().near_home("La Jolla", ME.home) == nb().NOT_KNOWN


def test_a_name_alone_with_no_copy_near_home_keeps_todays_reading():
    assert nb().near_home("Buckhead", ME.home) is None
    assert nb().near_home("Washington", resume("Washington", "DC").home) is None    # a state name


# ---------------------------------------------------------------- what stays as it was
def test_a_census_place_is_not_taken_for_a_usgs_neighborhood_of_the_same_name():
    # USGS also lists Mountain View and Roseville neighborhoods in San Diego County (seen on the backup copy).
    assert result(row("Mountain View, CA (Hybrid)"))[1:3] == (5.5, "Hybrid, in California (not near you)")
    assert result(row("Roseville, CA (Hybrid)"))[1] == 5.5
    assert result(row("Fremont, CA (On-site)"), me=resume("Riverside", "CA"))[1] == 5.5
    assert result(row("Los Angeles, CA (On-site)"))[1] == 5.5


def test_a_census_place_shared_by_two_counties_is_near_when_one_copy_is():
    # Spring Valley, CA: Census places in San Diego County and elsewhere in California.
    assert result(row("Spring Valley, CA (On-site)"))[1:3] == (4, "On-site, near you")
    assert nb().near_home("Fremont, CA", resume("Oakland", "CA").home) == nb().NEAR
    assert nb().near_home("Mountain View, CA", ME.home) is None      # the metro tables decide
    assert result(row("Rancho Santa Fe, CA (On-site)"))[1] == 4


def test_a_place_in_another_state_with_unknown_counties_stays_elsewhere():
    # Connecticut's planning regions are not in the 2020 county table (seen on the backup copy).
    assert result(row("Darien, CT (On-site)"))[1:3] == (7, "On-site, not near you")


def test_only_a_metro_area_home_is_used():
    city_only = resolve_home_area(ResumeLocation("Hartford", "CT"))
    assert nb().near_home("La Jolla, CA", city_only) is None
    assert nb().near_home("La Jolla, CA", None) is None


def test_never_used_to_match_jobs_or_postings():
    """The neighborhood table is for the location order, the card and the filter only."""
    root = Path(__file__).resolve().parent
    users = sorted(str(path.relative_to(root)) for path in root.rglob("*.py")
                   if not path.name.startswith("test_") and path.name != "neighborhoods.py"
                   and "neighborhoods" in path.read_text(encoding="utf-8"))
    assert users == ["work_location.py"]


def test_the_table_is_offline_and_small():
    assert nb().available()
    assert nb().GNIS_TABLE.is_relative_to(Path(nb().__file__).resolve().parent)
    assert nb().GNIS_TABLE.stat().st_size < 1_000_000
    assert nb()._places()[("la jolla", "CA")] == frozenset({"06059", "06073"})
