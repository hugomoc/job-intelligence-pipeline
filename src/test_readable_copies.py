"""Readable copies of a job on Built In or Dice, and one more search for recent failures.

The real planner, batch, resolver, search budget and save run against a scratch database and
a synthetic web. Nothing here contacts a live site, a paid API or the production database.
"""
from datetime import datetime, timedelta, timezone

import httpx

from src import database
from src.enrichment import official_job_resolver as resolver
from src.targeted_enrichment import plan_daily_enrichment
from src.test_enrichment_recovery import NOW as PLAN_NOW, retry
from src.test_p16_independent_budgets import attempt, loaded, planned, seed_attempt
from src.test_r01_employer_first_recovery import ALERT, World, alert_job, card_job, page, recovery, run, stored
from src.test_streamlit_labels import compact_card_app
from src.ui.job_links import select_job_open_target

TITLE = "Lead Data Engineer, Enterprise Platforms"
COMPANY = "Raymond James Financial"
CITY = "Saint Petersburg, FL"
COPY = "https://builtin.com/job/lead-data-engineer-enterprise-platforms/12252943"
CLOSED = "<h1>Lead Data Engineer</h1><p>Sorry, this job was removed and is no longer accepting applications.</p>"


def job(n=1, **extra):
    return alert_job(n=n, **{**dict(title=TITLE, company=COMPANY, location=CITY), **extra})


def copy_page(**changes):
    return page(**{**dict(title=TITLE, company="Raymond James", location=CITY), **changes})


def recover(monkeypatch, hits, pages, name="job1", **fields):
    world = World({ALERT: httpx.Response(403), **pages}, hits=hits)      # the alert site refuses unless given
    with recovery(monkeypatch, [job(**fields)]):
        run(world)
        return world, dict(card_job(name), attempt=attempt(name), state=stored(name))


def assert_not_used(world, row):
    """The copy gave nothing. It was read last, after the alert's own link (December 28, 2026)."""
    assert row["state"] != "FULL_JD" and not row["description"]
    assert world.order[-2:] == ["alert", "search_result"] and world.urls("alert") == [ALERT]


def test_raymond_james_copy_on_built_in_gives_the_description(monkeypatch):
    glassdoor = "https://www.glassdoor.com/job-listing/lead-data-engineer-enterprise-platforms-raymond-james-JV_1.htm"
    unrelated = "https://builtin.com/job/senior-product-manager/555"
    same_copy = "https://www.builtinaustin.com/job/lead-data-engineer-enterprise-platforms/12252943"
    world, row = recover(monkeypatch, [glassdoor, unrelated, COPY, same_copy], {COPY: copy_page(), ALERT: page()})
    assert row["state"] == "FULL_JD" and row["description_source"] == "copy_builtin"
    assert world.order[-2:] == ["alert", "search_result"] and world.trace[-1][2] == COPY    # the alert showed another job
    assert not {glassdoor, unrelated, same_copy} & {url for _, _, url in world.trace}


def test_general_motors_short_name_is_an_employer_site():
    url = "https://search-careers.gm.com/en/jobs/jr-202621798/data-analytics-engineer-trp"
    accepted = (True, "employer_hostname_token_discovery_only")
    for name in ("General Motors (GM)", "General Motors GM", "General Motors"):
        assert resolver.discovery_url_decision(url, name) == accepted
    assert resolver.discovery_url_decision(
        "https://www.gdit.com/careers/job/831661f8b/senior-data-engineer",
        "General Dynamics Information Technology") == accepted
    for other in ("https://jobs.gmr.com/en/jobs/1/x", "https://gm.jobs.example.com/jobs/1/x", "https://egm.com/jobs/1/x"):
        assert resolver.discovery_url_decision(other, "General Motors (GM)")[0] is False


def test_md_anderson_job_details_page_is_a_job_page():
    site = "https://jobs.mdanderson.org/search/jobdetails"
    url = site + "/data-engineer---data--ai-solution/0b1c2d3e-1111-4222-8333-444455556666"
    assert resolver.discovery_url_decision(url, "MD Anderson Cancer Center")[0] is True
    for generic in (site, site + "/data-engineer", "https://jobs.mdanderson.org/search"):
        assert resolver.discovery_url_decision(generic, "MD Anderson Cancer Center") == (
            False, "unsupported_posting_path")


def test_same_title_at_another_company_is_rejected(monkeypatch):
    first, second, third = (f"https://builtin.com/job/data-engineer/{n}" for n in (1, 2, 3))
    fields = dict(title="Data Engineer", company="Harris Computer")
    pages = {first: copy_page(title="Data Engineer", company="Harris"),
             second: copy_page(title="Data Engineer", company="Raymond James"),
             third: copy_page(title="Data Engineer", company="Harris Computer")}
    world, row = recover(monkeypatch, [first, second, third], pages, **fields)
    assert_not_used(world, row)
    assert {first, second} <= set(world.urls("search_result"))
    assert third not in {url for _, _, url in world.trace}      # at most two results are read


def test_copy_in_another_city_is_rejected(monkeypatch):
    world, row = recover(monkeypatch, [COPY], {COPY: copy_page(location="Denver, CO")})
    assert COPY in world.urls("search_result")
    assert_not_used(world, row)


def test_closed_copy_is_rejected(monkeypatch):
    world, row = recover(monkeypatch, [COPY], {COPY: copy_page(extra=CLOSED)})
    assert COPY in world.urls("search_result")
    assert_not_used(world, row)


def test_blocked_copy_is_not_retried_and_the_job_goes_on(monkeypatch):
    other = COPY.replace("12252943", "12252944")
    for refusal in (httpx.Response(403), httpx.Response(429, headers={"retry-after": "600"}),
                    "<title>Just a moment...</title><h1>Verify you are human</h1><div id='captcha'>captcha</div>"):
        world, row = recover(monkeypatch, [COPY, other], {COPY: refusal, other: copy_page()})
        assert_not_used(world, row)
        assert world.urls("search_result").count(COPY) == 1 and other not in world.urls("search_result")
        assert row["attempt"]["official_url_status"] == "OFFICIAL_NOT_FOUND"


def test_dice_copy_link_is_never_official_and_the_card_names_the_site(monkeypatch):
    dice = "https://www.dice.com/job-detail/0b1c2d3e-1111-4222-8333-444455556666"
    monkeypatch.setattr("src.test_r01_employer_first_recovery.TITLE", TITLE + " - Raymond James | Dice.com")
    _, row = recover(monkeypatch, [dice], {dice: copy_page()})
    assert row["state"] == "FULL_JD" and row["description_source"] == "copy_dice"
    assert row["attempt"]["official_url_status"] == "OFFICIAL_NOT_FOUND" and not row["official_job_url"]
    assert not row["resolved_candidate_url"] and not row["verified_posting_key"]
    assert select_job_open_target(row).url != dice
    for source, note in (("copy_dice", "Description from Dice"), ("copy_builtin", "Description from Built In")):
        captions = [item.value for item in compact_card_app(description_source=source).caption]
        assert any(note in text for text in captions)
    assert not any("Description from" in item.value for item in compact_card_app().caption)


def test_a_recent_failure_is_searched_only_once_more(monkeypatch):
    yesterday = datetime.now(timezone.utc) - timedelta(days=1)
    world = World({COPY: copy_page(location="Denver, CO")}, hits=[COPY])
    old = datetime.now(timezone.utc) - timedelta(days=20)
    with recovery(monkeypatch, [job(1), job(2, title="Data Engineer", discovered_at=old)]):
        for key in ("job1", "job2"):
            seed_attempt(key, status="blocked", http_status=403, official_status="OFFICIAL_NOT_FOUND",
                         official_source="search", official_at=yesterday, attempted_at=yesterday)
        assert [row["record_key"] for row in planned()[0]] == ["job1"]      # job2: no alert in 14 days
        run(world, budget=0)                                                # no search left: nothing is spent or saved
        assert world.trace == [] and attempt("job1")["official_url_resolved_at"] == yesterday
        run(world)
        assert world.order.count("search") == 1 and COPY in world.urls("search_result")
        assert world.urls("alert") == []                                    # it refused yesterday: not asked again
        assert attempt("job1")["status"] == "blocked" and stored() != "FULL_JD"
        assert planned()[0] == []
        with database.get_connection() as connection:                       # also when nothing newer was stored
            connection.execute("UPDATE job_enrichment_attempts SET official_url_resolved_at = ?", [yesterday])
        assert planned()[0] == [] and loaded("job1")["copies_searched"]


def test_second_searches_are_the_newest_hundred():
    recent = PLAN_NOW - timedelta(days=1)
    rows = [retry(f"r{n:03}", status="OFFICIAL_NOT_FOUND", when=recent, company_name=f"Example {n}",
                  discovered_at=PLAN_NOW - timedelta(hours=n)) for n in range(120)]
    selected, stats = plan_daily_enrichment(rows[::-1], now=PLAN_NOW)
    assert [row["record_key"] for row in selected] == [f"r{n:03}" for n in range(100)]
    assert stats["second_search"] == 100 and stats["cooldown"] == 20
    assert plan_daily_enrichment([dict(row, copies_searched=True) for row in rows], now=PLAN_NOW)[0] == []
