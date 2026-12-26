"""JazzHR company names, Tavily's page text, EU Greenhouse boards and work from home, from made-up answers."""
import json

import pytest

from src import database, work_location
from src.ats_search import boards, page_text, store
from src.ats_search.boards import FROM_PAGE, Listing
from src.enrichment import search_credits
from src.repositories import recommendation_repository as repository
from src.test_ats_search import (  # noqa: F401
    DAY, SERPER, TAVILY, alert, as_html, greenhouse, posting, stored, text, world,
)
from src.test_ats_search_sites import HTML, reader  # noqa: F401
from src.test_streamlit_labels import compact_card_app

HOST = "dataideology.applytojob.com"
LIST = f"https://{HOST}/apply"
OLD, NEW = f"{LIST}/OLDjob1234/Sr-Data-Engineer-Snowflake", f"{LIST}/NEWjob1234/Lead-Data-Engineer-Snowflake"
LEAD = "Lead Data Engineer (Snowflake)"
WITHHELD = "Company name withheld"


def list_page(*jobs, title="Data Ideology - Career Page"):
    """``jobs``: (link, title, location)."""
    entries = "".join(
        f'<li class="list-group-item"><h3 class="list-group-item-heading"><a href="{link}">{name}</a></h3>'
        f'<ul class="list-inline list-group-item-text"><li><i class="fa fa-map-marker"></i>{place}</li>'
        '<li><i class="fa fa-sitemap"></i>Delivery</li></ul></li>' for link, name, place in jobs)
    return f"<html><head><title>{title}</title></head><body><ul class='list-group'>{entries}</ul></body></html>"


def job_page(company=WITHHELD, title=LEAD, country="United States", jd=None):
    data = {"@context": "https://schema.org", "@type": "JobPosting", "title": title, "description": as_html(jd or text()),
            "jobLocation": {"@type": "Place", "address": {"@type": "PostalAddress", "addressCountry": country}}}
    if company is not None:
        data["hiringOrganization"] = {"@type": "Organization", "name": company}
    return f'<html><head><script type="application/ld+json">{json.dumps(data)}</script></head><body><h1>{title}</h1></body></html>'


def markdown(title=LEAD, company="Data Ideology", place="United States", jd=None):
    return (f"[Home](https://{HOST}/)\n\n# {title}\n\n**{company}**\n\n* {place}\n* Full Time\n\n"
            f"{jd or text() + chr(10) + 'This is a fully remote position.'}\n\n[Apply]({NEW}/apply)")


def ideology(world, page=None, copy=None, **listed):  # noqa: F811
    """The company's list has the lead job; the search finds it, with or without Tavily's text."""
    world.web.found = {"applytojob.com": [NEW]}
    world.web.pages = {LIST: list_page((NEW, LEAD, listed.pop("place", "United States")), **listed), NEW: page or job_page()}
    if copy:
        world.web.markdown = {NEW: copy}


def opened(world, url=NEW):  # noqa: F811
    return [str(request.url) for request in world.web.requests].count(url)


def source_of(world):  # noqa: F811
    return world.rows("SELECT description_source, official_url_status, http_status FROM job_enrichment_attempts")


# --- The whole step ------------------------------------------------------------------------

def test_a_closed_result_leads_to_the_lead_job_of_a_company_that_withholds_its_name(world):  # noqa: F811
    jd = text() + "\nRemote work from home"
    world.web.found = {"applytojob.com": [OLD]}
    world.web.pages = {LIST: list_page((NEW, LEAD, "United States")), NEW: job_page(jd=jd),
                       OLD: "<html><body><h1>This position is no longer available</h1></body></html>"}
    # An old copy of the closed job proves nothing: the company's list no longer has it.
    world.web.markdown = {OLD: markdown("Sr. Data Engineer (Snowflake)")}
    report = world.run()
    (job,) = repository.load_all_jobs(None)
    assert (job["title"], job["company_name"], job["location"], job["source"]) == (LEAD, "Data Ideology", "United States", "jazzhr")
    description = world.rows("SELECT description FROM raw_jobs")[0][0]
    assert job["apply_url"] == NEW and "Remote work from home" in description and "Snowflake" in description
    with database.get_connection() as connection:
        row = store.load_rows(connection)["jazzhr:dataideology:newjob1234"]
    assert (job["work_type"], job["work_group"]) == ("Remote", "remote_open") and not row["reason_kind"]
    assert world.to_score() == {LEAD}
    assert report.sites["jazzhr"]["new"] == 1 and report.sites["jazzhr"]["removed"] == {"closed": 1}
    assert WITHHELD not in str(world.rows("SELECT company, title FROM ats_jobs") + world.rows("SELECT company FROM ats_boards"))


# --- 1. JazzHR company names -----------------------------------------------------------------

@pytest.mark.parametrize("on_page, saved", [
    (WITHHELD, "Data Ideology"), (" COMPANY NAME WITHHELD. ", "Data Ideology"), (None, "Data Ideology"), ("", "Data Ideology"),
    ("Harbor Freight Lines", "Harbor Freight Lines")])
def test_the_list_names_the_company_only_when_the_job_page_does_not(world, on_page, saved):  # noqa: F811
    ideology(world, job_page(on_page))
    world.run()
    assert world.jobs() == [(LEAD, saved, "jazzhr")]


@pytest.mark.parametrize("title", [f"{WITHHELD} - Career Page", "Careers", ""])
def test_a_job_without_any_company_name_is_not_saved(world, title):  # noqa: F811
    ideology(world, title=title)
    world.run()
    assert not world.jobs() and world.rows("SELECT company FROM ats_jobs") == [("",)]


def test_no_site_can_save_a_withheld_name():
    assert Listing("greenhouse", "acme", "1", "u", company=WITHHELD).company == ""
    assert Listing("greenhouse", "acme", "1", "u", company="Withheld Systems").company == "Withheld Systems"


# --- 2. Work from home ---------------------------------------------------------------------------

@pytest.mark.parametrize("sentence, modes", [
    ("Remote work from home", {"Remote"}), ("Work from home", {"Remote"}), ("This is a work from home position.", {"Remote"}),
    ("Work from home 2 days a week", {"Hybrid"}), ("Work from home two days per week.", {"Hybrid"}),
    ("no work from home", set()), ("There is no work from home for this role.", set()), ("This is not a work from home role.", set()),
    ("No remote work or work from home.", set()), ("Occasionally work from home.", set()), ("Work from home stipend", set()),
    ("Flexible work from home options available.", set()), ("Some roles may work from home.", set()),
    ("Work from home\nHybrid role: 3 days in the office per week.", {"Hybrid"})])
def test_work_from_home(sentence, modes):
    assert work_location.read_description(text() + "\n" + sentence).modes == modes


# --- 3. Tavily's page text -------------------------------------------------------------------------

def test_the_request_asks_for_page_text_and_its_cost(world):  # noqa: F811
    world.run()
    for body in world.web.searches():
        assert (body["include_raw_content"], body["include_usage"]) == ("markdown", True)
        assert "max_age_hours" not in body              # Tavily's own default
        assert body["search_depth"] == "basic"


def test_a_good_text_is_used_without_opening_the_page_and_is_marked(world):  # noqa: F811
    ideology(world, copy=markdown())
    world.run()
    (job,) = repository.load_all_jobs(None)
    assert not opened(world) and opened(world, LIST) == 1
    assert (job["title"], job["company_name"], job["location"], job["apply_url"]) == (LEAD, "Data Ideology", "United States", NEW)
    description = world.rows("SELECT description FROM raw_jobs")[0][0]
    assert description.startswith(LEAD) and "](" not in description and "**" not in description
    # The link is the company list's, matched but not verified; nothing says that the page was opened.
    assert source_of(world) == [(page_text.SOURCE, "MATCHED_UNVERIFIED", None)]
    assert job["description_source"] == page_text.SOURCE and world.to_score() == {LEAD}
    world.today += DAY
    world.run()
    assert not opened(world) and len(world.jobs()) == 1


@pytest.mark.parametrize("copy", [
    None, "", "# Lead Data Engineer (Snowflake)\n\nData Ideology\n\nUnited States\n\nShort.",
    markdown(title="Senior Java Developer"), markdown(company="Harbor Freight Lines"), markdown(place="Location: London, United Kingdom"),
    markdown(jd="This position is no longer available.\n\n" + text()), markdown(jd=text() + "\nWe are looking for...") + " ...",
], ids=["none", "empty", "short", "title", "company", "location", "closed", "cut off"])
def test_a_text_that_fails_a_check_means_the_page_is_opened_as_before(world, copy):  # noqa: F811
    ideology(world, copy=copy)
    world.run()
    assert opened(world) == 1 and world.jobs() == [(LEAD, "Data Ideology", "jazzhr")]
    assert source_of(world) == [("matched_unverified_ats", "MATCHED_UNVERIFIED", 200)]


def test_text_of_a_job_that_left_the_list_opens_nothing_and_saves_nothing(world):  # noqa: F811
    ideology(world, copy=markdown())
    world.web.pages[LIST] = list_page((f"{LIST}/OTHER12345/Clerk", "Clerk", "United States"))
    world.run()
    assert not world.jobs() and world.reasons()[""] == "closed"


def test_public_json_is_still_preferred(world):  # noqa: F811
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1)]
    world.web.markdown = {greenhouse("acme", 1): markdown("Senior Data Engineer", "Acme Analytics", "Remote - United States")}
    world.run()
    assert source_of(world) == [("matched_unverified_ats", "MATCHED_UNVERIFIED", 200)]
    assert not FROM_PAGE & {"greenhouse", "lever", "ashby", "workday", "smartrecruiters", "workable", "bamboohr", "oracle", "pinpoint",
                            "teamtailor", "gem"}


@pytest.mark.parametrize("own, source", [(text("Oracle"), None), (None, page_text.SOURCE)], ids=["full text", "no text"])
def test_a_copy_fills_an_empty_description_but_never_replaces_a_full_one(world, own, source):  # noqa: F811
    alert(company="Data Ideology", title=LEAD, location="United States", description=own)
    ideology(world, copy=markdown())
    world.run()
    assert not opened(world) and len(world.jobs()) == 1
    assert (stored(world)[2] == own) if own else stored(world)[2].startswith(LEAD)
    assert source_of(world)[0][0] == source


def test_the_card_says_where_the_text_comes_from():
    app = compact_card_app(description_source=page_text.SOURCE)
    assert any("Description from Tavily, not verified" in item.value for item in app.caption)
    assert not any("Tavily" in item.value for item in compact_card_app().caption)


def test_postings_saved_before_this_column_existed_can_still_be_kept(world):  # noqa: F811
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1, title="Account Manager")]
    world.run()
    world.rows("ALTER TABLE ats_jobs DROP COLUMN text_from")
    store.keep("greenhouse:acme:1")
    assert world.jobs() == [("Account Manager", "Acme Analytics", "greenhouse")]


def test_a_refusing_site_is_not_read_through_tavily(world):  # noqa: F811
    ideology(world, copy=markdown())
    world.web.status[HOST] = 403
    world.run()
    assert not world.jobs()


def test_more_than_one_credit_turns_page_text_off_and_the_summary_says_so(world):  # noqa: F811
    ideology(world, copy=markdown())
    world.web.credits = 2
    report = world.run()
    bodies = world.web.searches()
    assert bodies[0]["include_raw_content"] == "markdown" and len(bodies) > 1
    assert all(body["include_raw_content"] is False for body in bodies[1:])
    assert any("page text was turned off" in line for line in report.lines)
    assert report.credits["tavily"] == 2 * len(bodies) == search_credits.used("tavily") and opened(world) == 1


def test_one_credit_or_no_answer_about_it_keeps_page_text_on(world):  # noqa: F811
    for credits in (1, None):
        world.web.credits = credits
        report = world.run(again=True)
        assert all(body["include_raw_content"] == "markdown" for body in world.web.searches())
        assert not any("page text" in line for line in report.lines)


def test_a_busy_tavily_hands_over_to_serper_without_being_taken_for_a_bad_key(world):  # noqa: F811
    world.web.status[TAVILY] = 434
    report = world.run()
    assert len(world.web.searches()) == 3 and world.web.searches(SERPER) and not any("key" in line for line in report.lines)


# --- 4. Greenhouse EU boards ----------------------------------------------------------------------

MAIN, EU = "https://boards-api.greenhouse.io/v1/boards/acme", "https://boards-api.eu.greenhouse.io/v1/boards/acme"
JOB = {"id": 1, "title": "Data Engineer", "company_name": "Acme", "location": {"name": "Berlin"}, "content": HTML}


@pytest.mark.parametrize("answers, statuses, hosts", [
    ({MAIN: {"jobs": [JOB]}, EU: {"jobs": []}}, {}, ["boards-api.greenhouse.io"]),
    ({EU: {"jobs": [JOB]}}, {}, ["boards-api.greenhouse.io", "boards-api.eu.greenhouse.io"]),
    ({EU: {"jobs": [JOB]}}, {"boards-api.greenhouse.io": 500}, ["boards-api.greenhouse.io", "boards-api.eu.greenhouse.io"])],
    ids=["main has it", "main does not know it", "main fails"])
def test_an_eu_board_is_asked_for_at_the_main_address_first(reader, answers, statuses, hosts):  # noqa: F811
    page = reader(answers, statuses)
    (job,), complete = boards.read_list(page, boards.Board("greenhouse", "eu/acme"), ())
    assert complete and job.url == "https://job-boards.eu.greenhouse.io/acme/jobs/1"
    assert [request.url.host for request in page.handler.requests] == hosts


def test_an_eu_posting_is_read_the_same_way(reader):  # noqa: F811
    listing = boards.named("https://job-boards.eu.greenhouse.io/acme/jobs/1")
    page = reader({f"{MAIN}/jobs/1": JOB})
    assert boards.read(page, listing).company == "Acme" and len(page.handler.requests) == 1
    page = reader({f"{EU}/jobs/1": JOB})
    assert boards.read(page, listing).company == "Acme" and len(page.handler.requests) == 2


@pytest.mark.parametrize("status", [403, 429])
def test_a_refusal_is_no_reason_to_try_the_eu_address(reader, status):  # noqa: F811
    page = reader({EU: {"jobs": [JOB]}}, {"boards-api.greenhouse.io": status})
    with pytest.raises(boards.Unreadable):
        boards.read_list(page, boards.Board("greenhouse", "eu/acme"), ())
    assert len(page.handler.requests) == 1


def test_a_standard_board_never_uses_the_eu_address(reader):  # noqa: F811
    page = reader({EU: {"jobs": [JOB]}})
    with pytest.raises(boards.Unreadable):
        boards.read_list(page, boards.Board("greenhouse", "acme"), ())
    assert len(page.handler.requests) == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
