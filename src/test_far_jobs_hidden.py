"""J-11: jobs the user cannot take are hidden in the New lists (user decision, December 28, 2026).

He will not relocate. This file is about the page: nothing is removed or rescored. What is no longer
searched or scored since December 29, 2026 is in test_far_jobs_not_searched.py.
Offline, on scratch databases.
"""
import duckdb
import pytest

from src import database
from src.candidate_location import ResumeLocation, resolve_home_area
from src.residency_eligibility import Residency
from src.test_duplicate_jobs import act, add, db, jd  # noqa: F401 (fixture)
from src.test_location_order import ME, NO_ADDRESS, _resume, read, row
from src.test_p5b_duplicate_identity import isolated_db  # noqa: F401 (fixture)
from src.test_p6b_similar_role_history import jobs_app  # noqa: F401 (fixture)
from src.work_location import Candidate, fields

NEW_YORK = Candidate.of(Residency("US", "NY"), resolve_home_area(ResumeLocation("New York", "NY")))


def far(*rows, me=ME):
    copies, work = read(*rows, me=me)
    return fields(copies[0], work, me.country)["far_from_home"]


# ---------------------------------------------------------------- which jobs
@pytest.mark.parametrize("job, expected", [
    (row("New York, NY (Hybrid)"), True),
    (row("Charlotte, NC (On-site)"), True),
    (row("Dallas, TX", "Work Mode: On-Site / Hybrid"), True),                    # J-02
    (row("Remote - US"), False),
    (row("San Diego, CA (Hybrid)"), False),
    (row("San Diego, CA"), False),                                               # near home, type not stated
    (row("Denver, CO"), False),                                                  # type not stated
    (row("Hybrid"), False),                                                      # place not known
    (row("Sorrento Valley, CA (On-site)"), False),                               # could be near home
    (row("Remote - Mexico"), False),                                             # another group: not changed here
])
def test_only_hybrid_and_on_site_jobs_elsewhere_are_far(job, expected):
    assert far(job) is expected


def test_any_copy_that_offers_remote_keeps_the_job_visible():
    official = row("Denver, CO", official="Denver, CO (Hybrid)", description_source="greenhouse")
    assert far(official) is True
    assert far(official, row("Remote")) is False                                 # the official posting decides the type
    assert far(official, row("Denver, CO", title="Data Engineer (Remote)")) is False
    assert far(official, row("Denver, CO", "This is a fully remote position.")) is False
    hybrid = row("Denver, CO (Hybrid)")
    assert far(hybrid, row("Denver, CO", "Work Mode: Hybrid or Remote")) is False
    assert far(hybrid, row("Denver, CO", "Work Mode: On-Site / Hybrid / Remote")) is False
    assert far(hybrid, row("Denver, CO", "Workplace type: Remote or On-site")) is False
    assert far(row("Denver, CO (Hybrid, remote optional)")) is False
    assert far(hybrid, row("Denver, CO", "Work Mode: Hybrid\nRemote support experience.")) is True


def test_home_comes_from_the_resume_and_without_one_nothing_is_far():
    assert far(row("New York, NY (Hybrid)"), me=NEW_YORK) is False
    assert far(row("San Diego, CA (Hybrid)"), me=NEW_YORK) is True
    assert far(row("New York, NY (Hybrid)"), me=NO_ADDRESS) is False


def test_only_open_new_jobs_are_hidden():
    from src.ui.job_copies import hide_far_jobs
    jobs = [dict(record_key="new", far_from_home=True), dict(record_key="near", far_from_home=False),
            dict(record_key="unknown"), dict(record_key="closed", far_from_home=True, job_closed=True),
            *(dict(record_key=status, far_from_home=True, application_status=status) for status in ("applied", "removed"))]
    shown, hidden = hide_far_jobs(jobs, False)
    assert [job["record_key"] for job in hidden] == ["new"] and len(shown) == 5
    assert hide_far_jobs(jobs, True) == (jobs, [])


# ---------------------------------------------------------------- the page
PLACES = {"Remote": "Remote - US", "Near": "San Diego, CA (Hybrid)", "Untyped": "San Diego, CA", "Unclear": "Denver, CO",
          "Hybridfar": "New York, NY (Hybrid)", "Onsitefar": "Charlotte, NC (On-site)"}


@pytest.fixture
def page(db, jobs_app, monkeypatch):  # noqa: F811
    def start(header="San Diego, CA 92101"):
        monkeypatch.setattr("src.candidate_location._active_resume_text", lambda *args: _resume(header))
        for name, place in PLACES.items():
            add(name, company=f"{name} Company", title=f"Data Engineer {name}", location=place, text=jd(name))
        for name, status in (("Appliedfar", "applied"), ("Removedfar", "removed")):
            add(name, company=f"{name} Company", title=f"Data Engineer {name}", location="New York, NY (Hybrid)", text=jd(name))
            act(name, status)
        add("Waitingfar", company="Waitingfar Company", title="Data Engineer Waitingfar", location="New York, NY (Hybrid)")
        add("Waitingnear", company="Waitingnear Company", title="Data Engineer Waitingnear", location="San Diego, CA (Hybrid)")
        return jobs_app()
    return start


def names(app, tab=0):
    return {head.value.split()[-1] for head in app.tabs[tab].subheader if head.value.startswith("Data Engineer ")}


def text(app, tab=0):
    return " ".join(item.value for item in app.tabs[tab].caption)


def switch(app):
    return next(item for item in app.toggle if item.label == "Show jobs far from home")


def choose(app, label, value, tab=0):
    next(box for box in app.tabs[tab].selectbox if box.label == label).set_value(value).run()
    assert not app.exception


def test_far_jobs_are_hidden_by_default_and_the_switch_shows_them(page):
    app = page()
    assert switch(app).value is False
    assert names(app) == {"Remote", "Near", "Untyped", "Unclear"}
    assert "2 jobs far from home are hidden" in text(app) and "4 jobs match filters" in text(app)
    switch(app).set_value(True).run()
    assert not app.exception
    assert names(app) == set(PLACES) and "far from home" not in text(app)
    switch(app).set_value(False).run()
    assert names(app) == {"Remote", "Near", "Untyped", "Unclear"}


def test_the_count_is_what_the_switch_adds_to_this_list(page):
    app = page()
    choose(app, "Work type", "Hybrid")
    assert names(app) == {"Near"} and "1 job far from home is hidden" in text(app)
    choose(app, "Work type", "Remote")
    assert names(app) == {"Remote"} and "far from home" not in text(app)


def test_applied_and_removed_lists_do_not_change(page):
    app = page()
    for status, name in (("Applied", "Appliedfar"), ("Removed", "Removedfar")):
        choose(app, "Status", status)
        assert names(app) == {name} and "far from home" not in text(app)
    choose(app, "Status", "All")
    assert names(app) == {"Remote", "Near", "Untyped", "Unclear", "Appliedfar", "Removedfar"}


def test_a_search_says_how_many_matches_are_hidden(page):
    app = page()
    search = next(box for box in app.tabs[0].text_input if box.key == "jobs-search")
    search.set_value("hybridfar").run()
    assert names(app) == set() and "0 found here; 1 more hidden as far from home." in text(app)
    search = next(box for box in app.tabs[0].text_input if box.key == "jobs-search")
    search.set_value("waitingfar").run()
    assert "1 more hidden as far from home in Waiting for description" in text(app)
    choose(app, "Status", "Applied")
    search = next(box for box in app.tabs[0].text_input if box.key == "jobs-search")
    search.set_value("onsitefar").run()
    assert "1 more hidden as far from home." in text(app)                         # not "in New", where it is not shown
    switch(app).set_value(True).run()
    assert "1 more in New" in text(app)


def test_the_waiting_list_follows_the_same_switch(page):
    app = page()
    assert names(app, 1) == {"Waitingnear"} and "1 job far from home is hidden" in text(app, 1)
    switch(app).set_value(True).run()
    assert names(app, 1) == {"Waitingnear", "Waitingfar"} and "hidden" not in text(app, 1)


def test_without_a_home_in_the_resume_nothing_is_hidden(page):
    app = page(header="[EMAIL REDACTED]")
    assert names(app) == set(PLACES) and "far from home" not in text(app)


def test_the_switch_reads_nothing_and_changes_no_data(page, monkeypatch):
    app = page()
    before = _saved()
    opened, connect = [], duckdb.connect

    def counted(*args, **kwargs):
        opened.append(args)
        return connect(*args, **kwargs)
    monkeypatch.setattr(duckdb, "connect", counted)
    app.run()
    usual = len(opened)
    opened.clear()
    switch(app).set_value(True).run()
    assert len(opened) <= usual
    monkeypatch.setattr(duckdb, "connect", connect)
    assert _saved() == before


def _saved():
    with database.get_connection() as connection:
        return [connection.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall() for table in ("raw_jobs", "application_status")]


def test_the_search_plan_leaves_out_a_job_marked_far_and_counts_it():
    from src.targeted_enrichment import plan_daily_enrichment
    from src.test_enrichment_recovery import NOW as QUEUE_NOW, job
    rows = [job("far", location="New York, NY (Hybrid)", far_from_home=True), job("near", location="San Diego, CA (Hybrid)")]
    planned, stats = plan_daily_enrichment(rows, now=QUEUE_NOW, candidate=ME)
    assert [item["record_key"] for item in planned] == ["near"]
    assert (stats["far_from_home"], stats["excluded"], stats["runnable"]) == (1, 1, 1)
