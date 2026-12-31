"""J-11: California cities written without a state (user decision, December 30, 2026).

"Los Angeles (Hybrid)" was still far from home, because Texas has a Los Angeles too. A city in the
title of a California metro area now counts as California; a name that California only shares is
"place not clear". Neither is hidden. Offline: scratch databases, invented companies, no AI.
"""
import pytest

from src import residency_eligibility
from src.geography import us_metro
from src.test_california_jobs import HYBRID_TEXT, ON_SITE_TEXT, UNTYPED_TEXT, group, shown
from src.test_duplicate_jobs import db, isolated_db, rule_matches  # noqa: F401
from src.test_far_jobs_hidden import NEW_YORK
from src.test_far_jobs_not_searched import far_on_the_page, home, job, to_score, to_search  # noqa: F401
from src.test_location_order import NO_ADDRESS, row

FAR, UNSURE = (True, "Hybrid, not near you"), (False, "Hybrid, place not clear")


# ---------------------------------------------------------------- certainly California
@pytest.mark.parametrize("name", ["Los Angeles", "San Jose", "Oakland", "Sacramento", "Long Beach", "Fremont", "Riverside",
                                  "Santa Clara", "Sunnyvale", "Anaheim", "Santa Barbara"])
def test_a_city_of_a_california_metro_title_is_in_california(name):
    assert shown(row(f"{name} (Hybrid)")) == (False, HYBRID_TEXT)
    assert shown(row(f"{name} (On-site)")) == (False, ON_SITE_TEXT)
    assert shown(row(name)) == (False, UNTYPED_TEXT)


@pytest.mark.parametrize("place", [
    "Hybrid - Los Angeles", "In office, Oakland", "New York; Los Angeles (Hybrid)", "Seattle, San Jose, Boston (Hybrid)",
    "Los Angeles, New York (Hybrid)", "New York, Los Angeles (Hybrid)", "Austin, TX, Oakland (Hybrid)", "Austin, TX; Oakland (Hybrid)",
    "Los Angeles, Denver, CO (Hybrid)", "Long Beach, Chicago, New York (Hybrid)"])
def test_one_such_city_among_several_places_is_enough(place):
    assert shown(row(place)) in ((False, HYBRID_TEXT), (False, ON_SITE_TEXT))


def test_every_city_of_the_california_titles_is_shown_except_ontario():
    names = {city for kind, title in us_metro.tables().cbsa.values() if kind == "metro" and title.endswith(", CA")
             for city in title.removesuffix(", CA").split("-")}
    assert len(names) > 40
    assert {name for name in names if shown(row(f"{name} (Hybrid)"))[0]} == {"Ontario"}


def test_an_area_label_names_its_city():
    for place in ("Greater Sacramento", "Sacramento Metropolitan Area", "Oakland Metropolitan Area"):
        assert shown(row(f"{place} (Hybrid)")) == (False, HYBRID_TEXT)
    assert shown(row("Greater Pasadena Area (Hybrid)")) == UNSURE
    assert shown(row("Greater Richmond Area (Hybrid)")) == FAR


def test_a_title_city_that_may_be_near_home_does_not_say_not_near_you():
    """Texas has a Chula Vista too and San Diego has a Stockton neighborhood: sure is only the state."""
    for name in ("Chula Vista", "Carlsbad", "Stockton"):
        assert shown(row(f"{name} (Hybrid)")) == (False, "Hybrid, in California (place not clear)")


# ---------------------------------------------------------------- California or elsewhere: not certain
@pytest.mark.parametrize("name", [
    "Pasadena",                                     # also the second city of Houston's metro title
    "Glendale", "Burbank", "Irvine", "Palo Alto", "Santa Monica", "Orange", "San Mateo", "Orange County",
    "Truckee",                                      # only in California, outside every metro area
    "Playa Vista", "Sherman Oaks",                  # neighborhoods of the USGS list; no state has a city of this name
])
def test_a_name_that_california_shares_is_not_hidden_and_not_clear(name):
    assert shown(row(f"{name} (Hybrid)")) == UNSURE and group(row(f"{name} (Hybrid)")) == "unclear"
    assert shown(row(f"New York, NY; {name} (Hybrid)")) == UNSURE


# ---------------------------------------------------------------- well known elsewhere: as before
@pytest.mark.parametrize("name", ["Ontario", "Vancouver", "Portland", "Richmond", "Columbia", "Cleveland", "New York", "Austin",
                                  "Atlanta", "Denver", "Washington", "Springfield", "Plano", "Nashua", "Seattle"])
def test_a_city_that_is_well_known_elsewhere_stays_hidden(name):
    assert shown(row(f"{name} (Hybrid)")) == FAR


@pytest.mark.parametrize("name", ["Dublin", "London", "Paris", "Johannesburg", "Brisbane"])
def test_a_major_foreign_city_stays_abroad(name):
    assert group(row(f"{name} (Hybrid)")) == "not_open"
    assert shown(row(f"New York, NY; {name} (Hybrid)")) == FAR


# ---------------------------------------------------------------- with a state or country: as before
@pytest.mark.parametrize("place", [
    "Los Angeles, TX (Hybrid)", "Los Angeles, Texas (Hybrid)", "San Jose, Illinois (Hybrid)", "Oakland, NJ (Hybrid)",
    "Long Beach, New York (Hybrid)", "Long Beach (Hybrid), NY", "Pasadena, TX (Hybrid)", "Pasadena, Texas (Hybrid)",
    "Pasadena - TX (Hybrid)", "Texas - Pasadena (Hybrid)", "US, TX, Pasadena (Hybrid)", "Glendale, AZ (Hybrid)",
    "Orange County, FL (Hybrid)", "Long Beach, NY 11561 (Hybrid)", "Pasadena, TX 77502-1234 (Hybrid)",
    "Westwood, Boston, MA (Hybrid)", "Riverside, Jacksonville, Florida (Hybrid)", "Los Angeles, United States (Hybrid)", "Pasadena, United States (Hybrid)"])
def test_a_name_with_a_state_or_country_is_read_as_before(place):
    assert shown(row(place)) == FAR


def test_a_name_with_california_near_home_or_remote_is_read_as_before():
    assert shown(row("Pasadena, CA (Hybrid)")) == (False, HYBRID_TEXT)
    assert shown(row("San Diego (Hybrid)")) == (False, "Hybrid, near you")
    assert shown(row("San Marcos (Hybrid)")) == UNSURE                      # near home or in Texas
    assert shown(row("Pasadena")) == (False, "Work type not stated") and group(row("Pasadena")) == "unclear"
    assert shown(row("Los Angeles (Remote)", "You will work from anywhere within the US.")) == (False, "Remote")


def test_the_employers_posting_still_decides():
    for name in ("Los Angeles", "Pasadena"):
        assert shown(row(name, official="Houston, TX (Hybrid)", description_source="greenhouse")) == FAR
    assert shown(row("Houston, TX", official="Pasadena (Hybrid)")) == UNSURE


def test_another_home_or_no_accepted_state_is_read_as_before(monkeypatch):
    for name in ("Los Angeles", "Pasadena"):
        assert shown(row(f"{name} (Hybrid)"), me=NEW_YORK) == FAR
        assert shown(row(f"{name} (Hybrid)"), me=NO_ADDRESS) == (False, "Hybrid")
    monkeypatch.setattr(residency_eligibility, "accepted_states", lambda: frozenset())
    assert shown(row("Los Angeles (Hybrid)")) == shown(row("Pasadena (Hybrid)")) == FAR


# ---------------------------------------------------------------- the page and the queues
def test_the_page_the_search_queue_and_scoring_give_the_same_answer(db, home):  # noqa: F811
    from src import database
    seen = {"Lajob": "Los Angeles (Hybrid)", "Oakjob": "Oakland (On-site)", "Pasjob": "Pasadena (Hybrid)"}
    hidden = {"Richjob": "Richmond (Hybrid)", "Ontjob": "Ontario (Hybrid)"}
    for name, place in {**seen, **hidden}.items():
        job(name, place, described=False)
    assert far_on_the_page() == set(hidden) and to_search() == set(seen)
    with database.get_connection() as connection:
        connection.execute("DELETE FROM raw_jobs")
    for name, place in {**seen, **hidden}.items():
        job(name, place, described=True)
    rule_matches(*seen, *hidden)
    assert far_on_the_page() == set(hidden) and to_score() == set(seen)
