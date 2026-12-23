"""The search box on the Jobs page, and one remote job that was posted for several states."""
from __future__ import annotations

import duckdb
import pytest

from src import database
from src.residency_eligibility import Residency
from src.test_duplicate_jobs import act, add, cards, db, jd, job, run, same  # noqa: F401 (fixture)
from src.test_p5b_duplicate_identity import isolated_db  # noqa: F401 (fixture)
from src.test_p6b_similar_role_history import jobs_app  # noqa: F401 (fixture)

CALIFORNIA = Residency("US", "CA")
TEXT = jd("remote in several states")
CA, TX, OH = "San Diego, CA (Remote)", "Austin, TX (Remote)", "Ohio, United States (Remote)"


def both_ways(a, b, **options):
    forward = same(a, b, **options)
    assert same(dict(b, key="a", group="a"), dict(a, key="b", group="b"), **options) is forward
    return forward


# --- B. One remote job posted for several states ----------------------------------------------

@pytest.mark.parametrize("left, right", [
    (CA, TX),
    ("California (Remote)", "Texas (Remote)"),
    ("Remote, CA", "Remote, TX"),
])
def test_a_remote_job_posted_for_two_states_is_one_job(left, right):
    result = run(job("a", location=left, text=TEXT), job("b", location=right, text=TEXT))
    assert result.jobs["a"] == result.jobs["b"] and not result.other_cities
    (match,) = result.accepted
    assert match.reason == "jd" and "remote" in match.detail


def test_the_title_may_say_remote_when_the_location_does_not():
    title = "Senior Data Platform Engineer"
    assert both_ways(job("a", title=title + " (Remote)", location="San Diego, CA", text=TEXT),
                     job("b", title=title + " - Remote", location="Austin, TX", text=TEXT))


@pytest.mark.parametrize("left, right", [
    ("San Diego, CA", "Seattle, WA"),                          # neither says how: Amazon's two jobs
    ("San Diego, CA (Hybrid)", "Seattle, WA (Hybrid)"),
    ("San Diego, CA (On-site)", "Seattle, WA (On-site)"),
    (CA, "Austin, TX"),                                        # only one says remote
    (CA, "Austin, TX (Hybrid)"),
    (CA, "Toronto, Canada (Remote)"),
    (CA, "Los Angeles, CA (Remote)"),                          # the same state: not this rule
])
def test_other_jobs_in_two_places_stay_two_jobs(left, right):
    assert not both_ways(job("a", location=left, text=TEXT), job("b", location=right, text=TEXT))


@pytest.mark.parametrize("declared", ["This is a hybrid role.", "Work arrangement: On-site"])
def test_a_description_that_says_otherwise_is_not_clearly_remote(declared):
    assert not both_ways(job("a", location=CA, text=TEXT + "\n" + declared),
                         job("b", location=TX, text=TEXT + "\n" + declared))


@pytest.mark.parametrize("changed, expected", [(0.05, True), (0.20, False)])
def test_at_least_ninety_percent_of_the_description_is_the_same(changed, expected):
    other = jd("remote in several states", changed=changed)
    assert both_ways(job("a", location=CA, text=TEXT), job("b", location=TX, text=other)) is expected


def test_both_copies_need_a_full_description():
    assert not both_ways(job("a", location=CA, text=TEXT), job("b", location=TX))
    assert not both_ways(job("a", location=CA), job("b", location=TX))


@pytest.mark.parametrize("other", ["Data Platform Engineer", "Senior Data Platform Engineer, Healthcare"])
def test_the_title_words_must_be_the_same(other):
    assert not both_ways(job("a", location=CA, text=TEXT), job("b", title=other, location=TX, text=TEXT))


def test_a_state_named_in_the_title_is_a_title_word():
    """"Account Engineer - Texas" and "- Ohio" are one opening for each territory."""
    assert not both_ways(job("a", title="Senior Account Engineer - Texas", location="Texas (Remote)", text=TEXT),
                         job("b", title="Senior Account Engineer - Ohio", location="Ohio (Remote)", text=TEXT))


def test_the_company_must_be_the_same():
    assert not both_ways(job("a", "Sony", location=CA, text=TEXT), job("b", "Sony Electronics", location=TX, text=TEXT))
    assert not both_ways(job("a", "", location=CA, text=TEXT), job("b", "", location=TX, text=TEXT))


@pytest.mark.parametrize("numbers, expected", [(("R-1001", "R-1002"), False), (("R-1001", "R-1001"), True)])
def test_a_conflicting_requisition_keeps_them_apart(numbers, expected):
    a, b = (job(key, location=where, text=f"{TEXT}\nRequisition ID: {number}")
            for key, where, number in zip("ab", (CA, TX), numbers))
    assert both_ways(a, b) is expected


@pytest.mark.parametrize("left, right, expected", [
    ("Candidates must reside in California.", "Candidates must reside in Texas.", False),
    ("", "Candidates must reside in Texas.", False),           # never hide the copy open to my state
    ("", "Candidates must reside in California.", True),
    ("Candidates must reside in Ohio.", "Candidates must reside in Texas.", True),
])
def test_a_copy_closed_to_my_state_never_joins_one_that_is_not(left, right, expected):
    assert both_ways(job("a", location=CA, text=f"{TEXT}\n{left}"), job("b", location=TX, text=f"{TEXT}\n{right}"),
                     residency=CALIFORNIA) is expected


def test_separated_copies_stay_apart():
    assert not same(job("a", location=CA, text=TEXT), job("b", location=TX, text=TEXT), separated=[("a", "b")])


def test_every_state_joins_with_the_copies_each_already_had():
    """A copy without a description follows the copy in its own state, as before."""
    jobs = [job("ca", location=CA, text=TEXT), job("la", location="Los Angeles, CA (Remote)", text=TEXT),
            job("tx", location=TX, text=TEXT), job("tx-thin", location=TX, source="bebee"),
            job("oh", location=OH, text=TEXT), job("us", location="United States (Remote)", text=TEXT)]
    assert same(*jobs)


def test_a_copy_without_a_description_never_connects_two_states():
    result = run(job("ca", location=CA, text=TEXT), job("tx", location=TX), job("open", location="Remote"))
    assert result.jobs["ca"] != result.jobs["tx"]


def test_a_countrywide_copy_never_connects_two_states_with_other_titles():
    result = run(job("ca", location=CA, text=TEXT), job("us", location="United States (Remote)", text=TEXT),
                 job("tx", title="Senior Data Platform Engineer, Healthcare", location=TX, text=TEXT))
    assert result.jobs["ca"] != result.jobs["tx"]


def test_another_description_in_a_third_state_stays_apart():
    result = run(job("a", location=CA, text=TEXT), job("b", location=TX, text=TEXT), job("c", location=OH, text=jd("else")))
    assert result.jobs["a"] == result.jobs["b"] != result.jobs["c"]


@pytest.mark.parametrize("status", ["applied", "removed"])
def test_my_action_covers_every_state_and_a_later_one(db, status):  # noqa: F811
    add("ca", location=CA, text=TEXT, days=9)
    add("tx", location=TX, text=TEXT, days=5)
    act("ca", status, days=3)
    (shown,) = cards().values()
    assert shown["application_status"] == status and len(shown["job_copies"]) == 1
    add("oh", location=OH, text=TEXT, days=1)
    (shown,) = cards().values()
    assert shown["application_status"] == status
    assert {copy["location"] for copy in [shown, *shown["job_copies"]]} == {CA, TX, OH}


def test_stored_groups_made_by_the_earlier_rules_are_rebuilt_once(db, monkeypatch):  # noqa: F811
    from src import job_groups
    add("ca", location=CA, text=TEXT)
    add("tx", location=TX, text=TEXT)
    def jobs():
        with database.get_connection() as connection:
            return connection.execute("SELECT count(DISTINCT job_group) FROM job_groups").fetchone()[0]
    with monkeypatch.context() as earlier:
        earlier.setattr(job_groups, "RULES", "earlier")
        earlier.setattr("src.duplicate_jobs.Matcher._one_remote_job", lambda *args: None)
        job_groups.refresh()
        assert jobs() == 2
    job_groups.refresh()
    assert jobs() == 1
    assert job_groups.refresh() is None                       # nothing left to rebuild


# --- A. Search --------------------------------------------------------------------------------

ROWS = [dict(record_key="1", title="Senior Data Engineer", company_name="Sony Electronics"),
        dict(record_key="2", title="Data Analyst", company_name="AT&amp;T"),
        dict(record_key="3", title="Análisis Lead", company_name="Nestlé",
             job_copies=[dict(title="Analytics Lead", company_name="Nestle USA")]),
        dict(record_key="4", title=None, company_name=None)]


@pytest.mark.parametrize("typed, found", [
    ("sony", "1"), ("SONY data", "1"), ("engineer sony", "1"), ("data", "12"), ("data sony analyst", ""),
    ("at&t", "2"), ("nestle", "3"), ("analytics usa", "3"), ("  ", "1234"), ("", "1234"),
])
def test_all_words_typed_are_in_the_company_or_title(typed, found):
    from src.ui.job_search import search_jobs
    assert "".join(row["record_key"] for row in search_jobs(ROWS, typed)) == found


def shown_titles(app):
    return [heading.value for heading in app.tabs[0].subheader][1:]


def type_search(app, text):
    next(box for box in app.tabs[0].text_input if box.key == "jobs-search").set_value(text).run()
    assert not app.exception


def captions(app):
    return " ".join(item.value for item in app.tabs[0].caption)


def test_the_search_covers_every_page_and_says_what_the_filters_hide(db, jobs_app, monkeypatch):  # noqa: F811
    from src.ui.pagination import PAGE_SIZE_OPTIONS
    size = min(PAGE_SIZE_OPTIONS)
    for n in range(size + 5):
        add(f"new{n}", company=f"Company {n:02}", text=jd(f"page {n}"), days=n % 9 + 1)
    for n, status in enumerate(["applied", "applied", "removed"]):
        add(f"done{n}", company="Northwind Trading", title=f"Data Engineer {['Search', 'Payments', 'Billing'][n]}",
            text=jd(f"done {n}"), days=2)
        act(f"done{n}", status)
    add("fresh", company="Northwind Trading", title="Senior Data Engineer Growth", text=jd("fresh"), days=30)
    add("thin", company="Northwind Trading", title="Senior Data Analyst", days=3)
    opened, connect = [], duckdb.connect

    def counted(*args, **kwargs):
        opened.append(args)
        return connect(*args, **kwargs)
    app = jobs_app()
    assert len(shown_titles(app)) == size and "Senior Data Engineer Growth" not in shown_titles(app)
    monkeypatch.setattr(duckdb, "connect", counted)
    app.run()
    usual = len(opened)
    opened.clear()
    type_search(app, "northwind DATA")
    assert len(opened) <= usual                               # the page's own rerun, no query for the search
    assert shown_titles(app) == ["Senior Data Engineer Growth"]
    text = captions(app)
    assert "2 more in Applied" in text and "1 more in Removed" in text and "1 more in Waiting for description" in text
    next(box for box in app.tabs[0].selectbox if box.label == "Status").set_value("Applied").run()
    assert len(shown_titles(app)) == 2 and "1 more in New" in captions(app)
    type_search(app, "")
    assert "more in" not in captions(app)


def test_a_search_starts_at_the_first_page(db, jobs_app):  # noqa: F811
    from src.ui.pagination import PAGE_SIZE_OPTIONS
    for n in range(2 * min(PAGE_SIZE_OPTIONS) + 2):
        add(f"new{n}", company=f"{'Alpha' if n % 2 else 'Beta'} {n:02}", text=jd(f"page {n}"))
    app = jobs_app()
    next(button for button in app.button if button.key == "jobs-page-next").click().run()
    type_search(app, "alpha")
    assert "Page 1 of" in captions(app) and len(shown_titles(app)) == min(PAGE_SIZE_OPTIONS)


def test_other_filters_that_hide_a_match_are_named():
    from src.ui.job_search import hidden_note
    a, b, c, d = (dict(record_key=key, application_status="new") for key in "abcd")
    low = dict(d, job_review_bucket="low_fit")
    note = hidden_note([(None, [a, b, c, low]), ("Status", [a, b, c, low]), ("City", [a, b, low]), ("Review view", [a, b])])
    assert note == "1 more hidden by City, 1 more in Low fit"
    assert hidden_note([(None, [a]), ("Status", [a])]) == ""
