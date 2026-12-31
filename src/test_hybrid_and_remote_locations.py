"""J-34: a location that offers hybrid and remote as choices states no single work type.

Remote against On-site or Hybrid alone stays separate, also with the same company, title and
description (J-33, user decision, December 31, 2026). Offline: scratch databases, made-up companies.
"""
from itertools import permutations

import pytest

from src import database, job_groups
from src.duplicate_jobs import place
from src.residency_eligibility import Residency
from src.test_duplicate_jobs import (  # noqa: F401 (fixtures)
    act, add, cards, db, isolated_db, jd, job, run, same, scoring_keys, stored_groups,
)

COMPANY, TITLE = "Quillmark", "Senior Data Engineer"
TEXT = jd("quillmark data platform")
BOTH, REMOTE = "United States (Hybrid and Remote)", "Remote"

CHOICES = [
    "Hybrid and Remote", "Remote and Hybrid", "Remote or Hybrid", "Hybrid or Remote",
    "On-site or Remote", "Remote or On-site", "Onsite or remote", "Remote or in-office",
    "Remote/Hybrid", "Hybrid/Remote", "Remote / On-site", "Hybrid, Remote", "Remote, Hybrid",
    "Hybrid & Remote", "Remote and/or Hybrid", "On-site, Hybrid, or Remote", "Hybrid or fully remote",
]
ONE_WORK_TYPE = ["Hybrid remote", "Remote hybrid", "Hybrid-Remote", "Remote - Hybrid", "Hybrid", "On-site",
                 "Hybrid or On-site", "On-site / Hybrid remote"]


def copy(key, location, **values):
    return job(key, COMPANY, values.pop("title", TITLE), location, **{"text": TEXT, **values})


def both_ways(left, right, **options):
    """The answer for one pair, which may not depend on the order in which the copies arrived."""
    answers = {same(dict(a, key=x, group=x, days=first), dict(b, key=y, group=y, days=last), **options)
               for a, b in ((left, right), (right, left)) for x, y in (("a", "b"), ("b", "a"))
               for first, last in ((9, 1), (1, 9))}
    assert len(answers) == 1
    return answers.pop()


# --- How a location is read ---------------------------------------------------------------------

@pytest.mark.parametrize("form", ["{}", "United States ({})", "San Diego, CA ({})", "{}, San Diego, CA", "San Diego, CA - {}"])
@pytest.mark.parametrize("words", CHOICES)
def test_a_location_offering_both_states_no_single_work_type(words, form):
    found, plain = place(form.format(words)), place(form.format("Remote").replace("(Remote)", ""))
    assert not found.remote and not found.office
    # The words that offer the choice never become a city.
    assert found.options == plain.options and found.countries == plain.countries


@pytest.mark.parametrize("words", ONE_WORK_TYPE)
def test_hybrid_remote_without_a_choice_is_hybrid(words):
    for location in (words, f"San Diego, CA ({words})"):
        assert place(location).office and not place(location).remote


@pytest.mark.parametrize("location, city, countries", [
    ("Onsite or remote, Larkspur, Remote (United States)", {("larkspur", "")}, {"us"}),
    ("Onsite or remote, Texas, Remote (United States)", {("", "tx")}, {"us"}),
    ("Hybrid or Remote, Austin, TX", {("austin", "tx")}, {"us"}),
])
def test_the_city_after_the_choice_is_kept(location, city, countries):
    found = place(location)
    assert (found.remote, found.office, found.options, found.countries) == (False, False, city, countries)


@pytest.mark.parametrize("location", ["Remote, Austin, TX (Hybrid)", "Austin, TX (Hybrid) or Boston, MA (Remote)"])
def test_two_work_types_for_different_places_stay_as_they_were(location):
    assert place(location).office and not place(location).remote


def test_the_title_still_fills_in_what_the_location_leaves_open():
    assert place(BOTH, "Data Engineer (Hybrid)").office
    assert place(BOTH, "Data Engineer - Remote").remote
    neither = place(BOTH, "Data Engineer (Remote or Hybrid)")
    assert not neither.remote and not neither.office
    assert place("Remote", "Data Engineer (Hybrid)").remote           # a stated work type still comes first


# --- Which copies join --------------------------------------------------------------------------

@pytest.mark.parametrize("words", CHOICES)
def test_a_choice_joins_a_remote_copy_and_an_office_copy(words):
    for form in ("{}", "United States ({})"):
        offered = copy("a", form.format(words))
        assert both_ways(offered, copy("b", REMOTE))
        assert both_ways(offered, copy("b", "United States (Hybrid)"))
        assert both_ways(offered, copy("b", "United States (On-site)"))


@pytest.mark.parametrize("words", ONE_WORK_TYPE)
def test_one_work_type_never_joins_a_remote_copy(words):
    assert not both_ways(copy("a", f"United States ({words})"), copy("b", REMOTE))
    assert not both_ways(copy("a", f"San Diego, CA ({words})"), copy("b", REMOTE))


def test_copies_without_a_description_join_by_title():
    assert both_ways(copy("a", BOTH, text=None), copy("b", REMOTE, text=None))
    assert not both_ways(copy("a", "United States (Hybrid)", text=None), copy("b", REMOTE, text=None))


def test_remote_and_on_site_with_the_same_text_stay_separate():
    """J-33: two copies, one text, "Remote" and "San Diego, CA (On-site)"."""
    assert not both_ways(copy("a", REMOTE), copy("b", "San Diego, CA (On-site)"))
    assert not both_ways(copy("a", "San Diego, CA (Remote)"), copy("b", "San Diego, CA (Hybrid)"))


@pytest.mark.parametrize("office", ["United States (Hybrid)", "United States (On-site)"])
@pytest.mark.parametrize("days", list(permutations((9, 5, 1))))
def test_a_copy_offering_both_never_connects_remote_with_an_office(office, days):
    result = run(*(copy(key, where, days=day) for key, where, day in zip("rbo", (REMOTE, BOTH, office), days)))
    assert result.jobs["r"] != result.jobs["o"]


def test_different_cities_stay_separate():
    for words in ("Hybrid and Remote", "Remote/Hybrid"):
        assert not both_ways(copy("a", f"San Diego, CA ({words})"), copy("b", "Austin, TX (Remote)"))
        assert not both_ways(copy("a", f"San Diego, CA ({words})"), copy("b", f"Austin, TX ({words})"))
        assert not both_ways(copy("a", f"{words}, San Diego, CA"), copy("b", f"{words}, Austin, TX"))
        assert not both_ways(copy("a", f"San Diego, CA ({words})"), copy("b", "Austin, TX (Hybrid)"))


def test_a_copy_offering_both_never_enters_a_remote_job_in_another_state():
    """December 23: only copies that clearly say remote are one job in several states."""
    result = run(copy("ca", "San Diego, CA (Remote)", days=3), copy("tx", "Austin, TX (Hybrid and Remote)", days=2),
                 copy("oh", "Ohio (Remote)", days=1))
    assert result.jobs["ca"] == result.jobs["oh"] != result.jobs["tx"]


@pytest.mark.parametrize("numbers, expected", [((101, 102), False), ((101, 101), True)])
def test_different_requisitions_stay_separate(numbers, expected):
    a, b = (copy(key, where, text=f"{TEXT}\nRequisition ID: R-{number}")
            for key, where, number in zip("ab", (REMOTE, BOTH), numbers))
    assert both_ways(a, b) is expected


@pytest.mark.parametrize("left, right, expected", [
    ("Candidates must reside in California.", "Candidates must reside in Texas.", False),
    ("Candidates must reside in Texas.", "Candidates must reside in Texas.", True),
])
def test_a_different_residency_rule_stays_separate(left, right, expected):
    assert both_ways(copy("a", REMOTE, text=f"{TEXT}\n{left}"), copy("b", BOTH, text=f"{TEXT}\n{right}"),
                     residency=Residency("US", "CA")) is expected


def test_another_description_or_company_stays_separate():
    assert not both_ways(copy("a", REMOTE), copy("b", BOTH, text=jd("another job")))
    assert not both_ways(copy("a", REMOTE), dict(copy("b", BOTH), company="Fernhollow"))


# --- Stored groups, and what I did with one copy ------------------------------------------------

def jobs():
    found = {}
    for key, group in stored_groups().items():
        found.setdefault(group["job"], set()).add(key)
    return sorted(map(sorted, found.values()))


def handled(*keys):
    with database.get_connection() as connection:
        return {job_groups.handled(connection, key) for key in keys}


@pytest.mark.parametrize("status", ["removed", "applied"])
@pytest.mark.parametrize("first, second", [(REMOTE, BOTH), (BOTH, REMOTE)])
def test_a_handled_job_does_not_come_back_as_new(db, first, second, status):  # noqa: F811
    add("old", COMPANY, TITLE, first, text=TEXT, days=15, source="ladders")
    act("old", status, days=10)
    add("new", COMPANY, TITLE, second, text=TEXT, days=1, source="builtin")
    shown, = cards().values()
    assert shown["application_status"] == status and handled("old", "new") == {status}
    assert not {"old", "new"} & set(scoring_keys())


def test_applied_wins_over_removed(db):  # noqa: F811
    add("a", COMPANY, TITLE, REMOTE, text=TEXT, days=15)
    add("b", COMPANY, TITLE, BOTH, text=TEXT, days=9)
    act("a", "applied", days=8)
    act("b", "removed", days=1)
    shown, = cards().values()
    assert shown["application_status"] == "applied"


@pytest.mark.parametrize("office", ["United States (Hybrid)", "San Diego, CA (On-site)", "United States (Hybrid remote)"])
def test_a_removed_remote_copy_says_nothing_about_an_office_copy(db, office):  # noqa: F811
    add("old", COMPANY, TITLE, REMOTE, text=TEXT, days=15)
    act("old", "removed", days=10)
    add("new", COMPANY, TITLE, office, text=TEXT, days=1)
    assert jobs() == [["new"], ["old"]] and handled("old") == {"removed"} and handled("new") != {"removed"}


def test_my_separation_is_permanent(db):  # noqa: F811
    add("a", COMPANY, TITLE, REMOTE, text=TEXT, days=9)
    add("b", COMPANY, TITLE, BOTH, text=TEXT, days=1)
    assert jobs() == [["a", "b"]]
    assert job_groups.separate("b")
    job_groups.refresh(force=True)
    assert jobs() == [["a"], ["b"]]


def test_groups_stored_by_the_earlier_rules_are_rebuilt_once(db, monkeypatch):  # noqa: F811
    assert job_groups.RULES != "2026-12-29 same company page"
    add("a", COMPANY, TITLE, REMOTE, text=TEXT, days=9)
    add("b", COMPANY, TITLE, BOTH, text=TEXT, days=1)
    with monkeypatch.context() as earlier:
        earlier.setattr(job_groups, "RULES", "2026-12-29 same company page")
        job_groups.refresh()
        with database.get_connection() as connection:       # as the earlier version left them
            connection.execute("UPDATE job_groups SET job_group = posting_group, match_reason = NULL")
        assert job_groups.refresh() is None
    assert job_groups.refresh() is not None and jobs() == [["a", "b"]]
    assert job_groups.refresh() is None                     # nothing left to rebuild
