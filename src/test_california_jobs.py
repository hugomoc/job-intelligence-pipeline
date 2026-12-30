"""J-11: a job in California is never far from home (user decision, December 30, 2026).

He may move within California, depending on the job. Outside California nothing changed: see
test_far_jobs_hidden.py and test_far_jobs_not_searched.py. Offline: scratch databases, invented
companies, and no AI.
"""
from datetime import datetime, timedelta, timezone

import pytest

from src import database, residency_eligibility, work_location
from src.enrichment import jsearch_copies
from src.test_duplicate_jobs import RESUME, db, isolated_db, rule_matches, snapshot  # noqa: F401
from src.test_far_jobs_hidden import NEW_YORK, names, switch, text
from src.test_far_jobs_not_searched import far_on_the_page, home, job, to_score, to_search  # noqa: F401
from src.test_location_order import ME, NO_ADDRESS, read, row
from src.test_p16_independent_budgets import seed_attempt
from src.test_p6b_similar_role_history import jobs_app  # noqa: F401 (fixture)
from src.work_location import GROUP_ORDER, fields

HYBRID_TEXT, ON_SITE_TEXT = "Hybrid, in California (not near you)", "On-site, in California (not near you)"
UNTYPED_TEXT = "In California (not near you) · Work type not stated"
UNSURE_TEXT = "On-site, in California (place not clear)"


def shown(*rows, me=ME):
    """(far from home, the words on the card)."""
    copies, work = read(*rows, me=me)
    found = fields(copies[0], work, me.country)
    return found["far_from_home"], found["work_label"]


def group(*rows, me=ME):
    return read(*rows, me=me)[1].group


# ---------------------------------------------------------------- which jobs
@pytest.mark.parametrize("place, words", [
    ("San Francisco, CA (Hybrid)", HYBRID_TEXT), ("Los Angeles, CA (On-site)", ON_SITE_TEXT),
    ("Fresno, CA", UNTYPED_TEXT), ("Sacramento, California, United States (Hybrid)", HYBRID_TEXT),
    ("Los Angeles County, CA (On-site)", ON_SITE_TEXT),
    # Several places: one in California is enough.
    ("New York, NY; San Francisco, CA (Hybrid)", HYBRID_TEXT), ("Bellevue, Washington; Irvine, California (On-site)", ON_SITE_TEXT),
    ("Hybrid - Seattle, San Francisco, or New York", HYBRID_TEXT), ("San Francisco, Chicago, Boston (Hybrid)", HYBRID_TEXT),
    ("San Francisco, New York (Hybrid)", HYBRID_TEXT),
    # No state: a city whose name no other state has, or the name of a metro area.
    ("San Francisco (Hybrid)", HYBRID_TEXT), ("In office, San Francisco", ON_SITE_TEXT), ("San Francisco", UNTYPED_TEXT),
    ("San Francisco Bay Area (Hybrid)", HYBRID_TEXT), ("Los Angeles Metropolitan Area (On-site)", ON_SITE_TEXT),
    # In California, but maybe near home: the card does not say "not near you".
    ("California (On-site)", UNSURE_TEXT), ("Sorrento Valley, CA (On-site)", UNSURE_TEXT),
    ("New York, NY; California (On-site)", UNSURE_TEXT),
])
def test_a_job_in_california_is_shown_and_the_card_says_where(place, words):
    assert shown(row(place)) == (False, words)


@pytest.mark.parametrize("place", [
    "New York, NY (Hybrid)", "Charlotte, NC (On-site)", "San Francisco, TX (On-site)",
    # "CA" is Canada.
    "Toronto, ON, CA (Hybrid)", "Toronto, CA (Hybrid)", "Vancouver, BC, CA (On-site)", "Waterloo, Ontario, CA (Hybrid)",
    "Vancouver, British Columbia, CA (Hybrid)", "Laval, Quebec, CA (On-site)", "Vancouver, CA (Hybrid)",
])
def test_a_place_outside_california_never_counts(place):
    copies, work = read(row(place))
    assert "California" not in work.label and work.group in ("elsewhere", "not_open", "unclear")
    assert work.far_from_home is (work.group == "elsewhere")


@pytest.mark.parametrize("place", ["New York, NY (Hybrid)", "Charlotte, NC (On-site)", "Austin, TX (Hybrid)"])
def test_a_job_outside_california_stays_hidden(place):
    far, words = shown(row(place))
    assert far and words.endswith(", not near you")


@pytest.mark.parametrize("name", ["San Jose", "Pasadena", "Glendale", "Ontario", "Long Beach", "Oakland", "Los Angeles"])
def test_a_name_that_other_states_have_too_is_read_as_before(name):
    assert shown(row(f"{name} (Hybrid)")) == (True, "Hybrid, not near you")
    assert shown(row(f"{name}, CA (Hybrid)")) == (False, HYBRID_TEXT)


def test_johannesburg_california_is_a_real_town_and_the_name_alone_is_abroad():
    """Seen in the run of December 30, 2026. Census lists Johannesburg in Kern County, California."""
    assert shown(row("Johannesburg, CA (On-site)")) == (False, ON_SITE_TEXT)
    for place in ("Johannesburg (On-site)", "Johannesburg, Gauteng, ZA (On-site)"):
        assert group(row(place)) == "not_open"


def test_near_home_remote_and_unclear_jobs_do_not_change():
    assert shown(row("San Diego, CA (Hybrid)")) == (False, "Hybrid, near you")
    assert shown(row("La Mesa, CA (On-site)")) == (False, "On-site, near you")
    assert shown(row("San Diego, CA")) == (False, "Near you · Work type not stated")
    assert shown(row("San Francisco, CA; San Diego, CA (Hybrid)")) == (False, "Hybrid, near you")
    assert shown(row("San Francisco, CA (Remote)", "You will work from anywhere within the US.")) == (False, "Remote")
    assert group(row("Remote - California")) == group(row("Remote - US"))
    assert group(row("San Francisco, CA (Remote)", "This role is hybrid.")) == "unclear"      # sources disagree
    assert shown(row("Denver, CO")) == (False, "Work type not stated")
    assert shown(row("San Francisco, CA (Hybrid)", "You must reside in Texas."))[1] == "Hybrid · Not open to applicants in your state"


def test_the_employers_posting_decides_the_place_and_any_other_copy_can_add_one():
    elsewhere = row("San Francisco, CA", official="New York, NY (Hybrid)", description_source="greenhouse")
    assert shown(elsewhere) == (True, "Hybrid, not near you")
    assert shown(elsewhere, row("San Francisco, CA")) == (False, HYBRID_TEXT)       # another copy, for another city
    assert shown(row("New York, NY", official="San Francisco, CA (Hybrid)")) == (False, HYBRID_TEXT)
    assert shown(row("San Francisco, CA", official="United States (Hybrid)")) == (False, HYBRID_TEXT)   # names no city


# ---------------------------------------------------------------- one setting
def test_the_state_is_one_setting(monkeypatch):
    assert residency_eligibility.accepted_states() == {"CA"}
    monkeypatch.setattr(residency_eligibility, "accepted_states", lambda: frozenset())
    assert shown(row("San Francisco, CA (Hybrid)")) == (True, "Hybrid, not near you")


def test_the_setting_is_read_from_the_configuration(monkeypatch):
    states = residency_eligibility.accepted_states
    for value, expected in ((None, set()), (["CA", "OR"], {"CA", "OR"}), ("CA", {"CA"})):
        states.cache_clear()
        monkeypatch.setattr(residency_eligibility, "load_searches",
                            lambda: ({"actionability": {"candidate_accepted_states": value}}, []))
        assert states() == expected
    states.cache_clear()
    monkeypatch.setattr(residency_eligibility, "load_searches",
                        lambda: ({"actionability": {"candidate_accepted_states": ["California"]}}, []))
    with pytest.raises(ValueError, match="candidate_accepted_states"):
        states()
    states.cache_clear()


def test_it_is_about_moving_within_the_state_of_the_resume():
    assert shown(row("San Francisco, CA (Hybrid)"), me=NEW_YORK) == (True, "Hybrid, not near you")
    assert shown(row("San Francisco, CA (Hybrid)"), me=NO_ADDRESS) == (False, "Hybrid")


# ---------------------------------------------------------------- the order
def test_the_order_of_the_groups():
    assert sorted(GROUP_ORDER, key=GROUP_ORDER.get) == [
        "remote_open", "remote_check", "hybrid_local", "onsite_local", "local_type_unknown", "accepted_state",
        "unclear", "elsewhere", "not_open"]
    assert set(work_location.GROUP_NAMES) == set(GROUP_ORDER) == set(work_location.ORDERED_GROUPS)


# ---------------------------------------------------------------- the page and the queues
CALIFORNIA = {"Cahybrid": "San Francisco, CA (Hybrid)", "Caonsite": "Los Angeles, CA (On-site)", "Cauntyped": "Fresno, CA",
              "Catwo": "New York, NY; San Francisco, CA (Hybrid)", "Cabare": "San Francisco (Hybrid)"}
OTHERS = {"Remote": "Remote - US", "Near": "San Diego, CA (Hybrid)", "Denver": "Denver, CO"}
HIDDEN = {"Hybridfar": "New York, NY (Hybrid)", "Onsitefar": "Charlotte, NC (On-site)"}


def seed(described):
    for name, place in {**HIDDEN, **CALIFORNIA, **OTHERS}.items():
        job(name, place, described=described)
    if described:
        rule_matches(*HIDDEN, *CALIFORNIA, *OTHERS)


def test_the_page_the_search_queue_and_scoring_give_the_same_answer(db, home):  # noqa: F811
    seed(described=False)
    assert far_on_the_page() == set(HIDDEN)
    assert to_search() == {*CALIFORNIA, *OTHERS}
    with database.get_connection() as connection:
        connection.execute("DELETE FROM raw_jobs")
    seed(described=True)
    assert far_on_the_page() == set(HIDDEN)
    assert to_score() == {*CALIFORNIA, *OTHERS}


def test_jsearch_gives_the_same_answer(db, home):  # noqa: F811
    seed(described=False)
    recent = datetime.now(timezone.utc) - timedelta(days=1)
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET discovered_at = ?", [recent])
    for name in (*HIDDEN, *CALIFORNIA, *OTHERS):                 # their site refused us after a finished search
        seed_attempt(name, status="blocked", http_status=403, official_status="OFFICIAL_NOT_FOUND",
                     official_source="search", official_at=recent, attempted_at=recent)
    waiting, _, far = jsearch_copies._waiting_jobs(RESUME)
    assert {item["record_key"] for item in waiting} == {*CALIFORNIA, *OTHERS} and far == len(HIDDEN)


def test_the_queues_put_california_after_near_home_and_before_elsewhere(db, home):  # noqa: F811
    from src.repositories import recommendation_repository as repo
    from src.ui import daily_workflow_service as service
    order = {"Denver": "Denver, CO", "Sf": "San Francisco, CA (Hybrid)", "Near": "San Diego, CA (Hybrid)", "Remote": "Remote - US"}
    for number, (name, place) in enumerate(order.items()):       # the newest is the last one of the order
        job(name, place, days=1 + number)
    rule_matches(*order)
    expected = ["Remote", "Near", "Sf", "Denver"]
    assert [item["record_key"] for item in repo.load_candidate_jobs(RESUME, None, 100, 0, reuse_any_model=True)] == expected
    assert [item["record_key"] for item in repo.prepare_job_display(snapshot())] == expected
    with database.get_connection() as connection:
        connection.execute("DELETE FROM raw_jobs")
    for number, (name, place) in enumerate(order.items()):
        job(name, place, described=False, days=1 + number)
    planned = service.load_daily_enrichment_plan(resume_hash=RESUME)[0]
    assert [item["record_key"] for item in planned] == expected


def test_the_jobs_page_shows_them_without_the_switch(db, home, jobs_app):  # noqa: F811
    seed(described=True)
    app = jobs_app()
    assert switch(app).value is False
    assert names(app) == {*CALIFORNIA, *OTHERS} and "2 jobs far from home are hidden" in text(app)
    assert "California" in switch(app).help and "still searched and scored" not in switch(app).help
    assert f"**{HYBRID_TEXT}**" in {item.value for item in app.tabs[0].markdown}
    switch(app).set_value(True).run()
    assert not app.exception and names(app) == {*CALIFORNIA, *OTHERS, *HIDDEN}


# ---------------------------------------------------------------- the texts
def test_the_run_texts_name_california():
    from types import SimpleNamespace
    from src import run_journal
    from src.run_journal_summary import _far_lines
    from src.targeted_enrichment import _irrelevant_reason
    far = dict(record_key="far", title="Data Engineer", far_from_home=True)
    # In brackets: the run log takes what stands before "(", ":" or ";" as the reason.
    assert _irrelevant_reason(far, [far]) == "far from home (outside California)"
    line, = _far_lines(SimpleNamespace(far={name: {"far": "far"} for name, _ in run_journal.FAR_STEPS}, group_of={}))
    assert line.startswith("Left out because they are far from home, outside California: ") and "relocate" not in line
