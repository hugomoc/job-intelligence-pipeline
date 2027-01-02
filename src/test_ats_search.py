"""The job board search: boxes, dates, credits, reading, filters, matching and saving.

The real step on a scratch database. Every page, feed and search result is made up: a request to
any other address fails the test.
"""
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import html
import json

import httpx
import pytest

from src import database, run_summary
from src.ats_search import boards, filters, run as board_search, settings, store
from src.ats_search.search import due, query
from src.ats_search.settings import Settings, entries
from src.enrichment import host_pauses, job_description, search_credits
from src.enrichment.public_search import PublicSearchError
from src.repositories import recommendation_repository as repository
from src.residency_eligibility import Residency
from src.test_aggregator_visibility import create_supporting_tables
from src.test_p16_independent_budgets import disposable_enrichment_database, new_job, seed
from src.test_r01_employer_first_recovery import FULL_JD
from src.ui import daily_workflow_service as service
from src.work_location import Candidate

TODAY = date(2026, 12, 25)
DAY = timedelta(days=1)
TAVILY, SERPER = "api.tavily.com", "google.serper.dev"
JD = FULL_JD.strip() + "\n\n{}"
OTHER_JD = " ".join(f"We repair turbine number {n} and write its report for the harbour crew." for n in range(30))


def text(requirement="Snowflake"):
    return JD.format(f"Requirements\n5+ years with {requirement}\n")


def as_html(value):
    return "".join(f"<p>{html.escape(line)}</p>" for line in value.split("\n") if line.strip())


def posting(n=1, title="Senior Data Engineer", company="Acme Analytics", location="Remote - United States", jd=None):
    return dict(id=n, title=title, company_name=company, location={"name": location},
                content=html.escape(as_html(jd if jd is not None else text())), first_published="2026-12-20T00:00:00Z")


def greenhouse(slug, n):
    return f"https://job-boards.greenhouse.io/{slug}/jobs/{n}"


def lever_id(n):
    return f"{n:08d}-1111-2222-3333-444444444444"


def lever_posting(n=1, title="Data Engineer", location="Remote - United States", jd=None):
    return dict(id=lever_id(n), text=title, categories={"location": location}, description=as_html(jd or text()),
                lists=[], additional="", workplaceType="remote")


def job_page(company, title="Data Engineer", jd=None):
    data = {"@context": "https://schema.org", "@type": "JobPosting", "title": title, "description": as_html(jd or text()),
            "hiringOrganization": {"@type": "Organization", "name": company}, "datePosted": "2026-12-20",
            "jobLocation": {"@type": "Place", "address": {"addressLocality": "Austin", "addressRegion": "TX", "addressCountry": "US"}}}
    return f'<html><head><script type="application/ld+json">{json.dumps(data)}</script></head><body><h1>{title}</h1></body></html>'


class Web:
    """Made-up job boards and search providers."""

    def __init__(self):
        self.boards = {}            # greenhouse slug -> postings
        self.lever = {}             # lever slug -> (company, postings)
        self.found = {}             # site domain -> links the search finds
        self.pages = {}             # other address -> HTML
        self.status = {}            # host -> HTTP status
        self.serper_pages = None    # list of pages of links, for every site
        self.markdown = {}          # link -> the page text Tavily has
        self.credits = 1            # what Tavily says a search cost
        self.requests = []

    def __call__(self, request):
        host, path = request.url.host, request.url.path
        self.requests.append(request)
        if host in self.status:
            return httpx.Response(self.status[host], json={"message": "no"})
        if host == TAVILY:
            body = json.loads(request.content)
            rows = [{"url": url, "title": "Wrong Company - wrong title", "content": "x"}
                    for domain in body["include_domains"] for url in self.found.get(domain, ())]
            if body["include_raw_content"]:
                rows = [dict(row, raw_content=self.markdown.get(row["url"])) for row in rows]
            return httpx.Response(200, json={"results": rows, "usage": {"credits": self.credits}})
        if host == SERPER:
            body = json.loads(request.content)
            pages = self.serper_pages if self.serper_pages is not None else [
                [url for domain, urls in self.found.items() if f"site:{domain}" in body["q"] for url in urls]]
            links = pages[body["page"] - 1] if body["page"] <= len(pages) else []
            return httpx.Response(200, json={"organic": [{"link": url, "title": "Wrong Company", "snippet": "x"} for url in links]})
        if host == "boards-api.greenhouse.io":
            slug = path.split("/")[3]
            if slug not in self.boards:
                return httpx.Response(404)
            if path.endswith("/jobs"):
                return httpx.Response(200, json={"jobs": self.boards[slug]})
        if host == "api.lever.co":
            company, jobs = self.lever.get(path.split("/")[3], ("", []))
            return httpx.Response(200, json=jobs)
        if host == "jobs.lever.co":
            company, jobs = self.lever[path.split("/")[1]]
            return httpx.Response(200, text=job_page(company))
        if str(request.url) in self.pages:
            return httpx.Response(200, text=self.pages[str(request.url)])
        return httpx.Response(404)

    @property
    def hosts(self):
        return Counter(request.url.host for request in self.requests)

    def searches(self, host=TAVILY):
        return [json.loads(request.content) for request in self.requests if request.url.host == host]


class World:
    def __init__(self, monkeypatch):
        self.web, self.today, self.monkeypatch = Web(), TODAY, monkeypatch
        self.report = None

    def boxes(self, **changes):
        settings.save(**changes)

    def run(self, **options):
        self.web.requests.clear()
        self.report = service.run_job_board_search("resume", **options)
        return self.report

    def rows(self, sql, *parameters):
        with database.get_connection() as connection:
            return connection.execute(sql, list(parameters)).fetchall()

    def jobs(self):
        return self.rows("SELECT title, company_name, source FROM raw_jobs ORDER BY ALL")

    def reasons(self):
        return dict(self.rows("SELECT title, reason_kind FROM ats_jobs"))

    def dates(self):
        return {key: day for key, day in ((f"{site}/{role}", day) for site, role, day in self.rows("SELECT * FROM ats_search_dates"))}

    def to_score(self):
        with database.get_connection() as connection:
            store.initialize(connection)
        service.refresh_rule_matches()
        return {job["title"] for job in repository.load_candidate_jobs("resume", None, 100, 0)}


@pytest.fixture
def world(monkeypatch, tmp_path):
    with disposable_enrichment_database():
        create_supporting_tables()
        world = World(monkeypatch)
        create = job_description.create_http_client

        def offline():
            client = create()
            client._transport, client._mounts = httpx.MockTransport(world.web), {}
            return client
        monkeypatch.setattr(board_search, "create_http_client", offline)
        monkeypatch.setattr(board_search, "_today", lambda: world.today)
        monkeypatch.setattr(host_pauses, "_sleep", lambda seconds: None)
        monkeypatch.setattr("src.candidate_location.candidate_for_resume",
                            lambda *args, **options: Candidate.of(Residency("US", "CA")))
        monkeypatch.setattr(run_summary, "folder", lambda: tmp_path / "runs")
        monkeypatch.setenv("TAVILY_API_KEY", "made-up")
        monkeypatch.setenv("SERPER_API_KEY", "made-up")
        monkeypatch.setenv("PUBLIC_SEARCH_PROVIDER", "")
        world.boxes(roles="data engineer")
        yield world


def alert(n=1, company="Acme Analytics", title="Senior Data Engineer", location="Remote - United States", description=None, status=None, **fields):
    job = new_job(n, source="linkedin", company=company, title=title, location=location, **fields)
    seed([job])
    with database.get_connection() as connection:
        if description:
            connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = ?", [description, f"job{n}"])
        if status:
            connection.execute("INSERT INTO application_status (record_key, status, updated_at) VALUES (?, ?, now())", [f"job{n}", status])
    return f"job{n}"


def stored(world, key="job1"):
    return world.rows("SELECT title, location, description, source, apply_url FROM raw_jobs WHERE record_key = ?", key)[0]


# --- The boxes ---------------------------------------------------------------------------

def test_entries_ignore_case_spaces_and_repeats_but_keep_what_was_typed():
    typed = " Data  Engineer, analytics engineer\nDATA ENGINEER\r\n\n,Analytics Engineer ,  dbt"
    assert entries(typed) == ("Data Engineer", "analytics engineer", "dbt")
    assert Settings(roles=typed).key("roles") == Settings(roles="DBT\nAnalytics engineer,data engineer").key("roles")


def test_boxes_and_checkbox_are_remembered_as_typed(world):
    typed = "Data Engineer,\n  data engineer "
    world.boxes(roles=typed, must_have="SQL", enabled=False)
    world.boxes(nice_to_have="dbt")
    saved = settings.load()
    assert (saved.roles, saved.must_have, saved.nice_to_have, saved.enabled) == (typed, "SQL", "dbt", False)


def test_a_damaged_settings_file_is_not_fatal(world):
    settings.path().write_text("{torn")
    assert settings.load() == Settings()


# --- On and off --------------------------------------------------------------------------

@pytest.mark.parametrize("off", ["checkbox", "flag"])
def test_off_means_no_request_at_all(world, off):
    if off == "checkbox":
        world.boxes(enabled=False)
    report = world.run(**({"enabled": False} if off == "flag" else {}))
    assert report.lines == ["Job board search was off"] and not world.web.requests


def test_the_button_works_with_the_checkbox_off(world):
    world.boxes(enabled=False)
    assert world.run(again=True).status == "done" and world.web.searches()


def test_empty_roles_skip_the_step_and_say_so(world):
    world.boxes(roles=" ,\n ")
    report = world.run(again=True)
    assert "Roles box is empty" in report.lines[0] and not world.web.requests


# --- Search dates --------------------------------------------------------------------------

def window(world, domain="jobs.ashbyhq.com"):
    return [(body["start_date"], body["end_date"]) for body in world.web.searches() if domain in body["include_domains"]]


def test_the_first_search_goes_back_thirty_days_or_as_set(world, monkeypatch):
    world.run()
    assert window(world) == [("2026-11-25", "2026-12-25")]
    monkeypatch.setenv("ATS_SEARCH_FIRST_DAYS", "10")
    world.boxes(roles="data engineer, analytics engineer")
    world.run()
    assert window(world) == [("2026-12-15", "2026-12-25")]                  # only the new role is searched again today


@pytest.mark.parametrize("gap", [1, 20])
def test_a_search_covers_the_gap_and_one_day_more(world, gap):
    world.run()
    world.today += gap * DAY
    world.run()
    assert window(world) == [(str(TODAY - DAY), str(TODAY + gap * DAY))]


def test_a_new_role_starts_at_thirty_days_and_the_old_one_does_not(world):
    world.run()
    world.today += DAY
    world.boxes(roles="data engineer\nanalytics engineer")
    world.run()
    by_role = {body["query"]: body["start_date"] for body in world.web.searches() if "jobs.ashbyhq.com" in body["include_domains"]}
    assert by_role == {'"data engineer" job': "2026-12-24", '"analytics engineer" job': "2026-11-26"}
    (combined,) = [body for body in world.web.searches() if body["include_domains"] == ["bamboohr.com"]]
    assert combined["start_date"] == "2026-11-26" and "analytics engineer" in combined["query"] and "data engineer" in combined["query"]


def test_the_same_search_is_made_once_a_day_unless_the_button_is_used(world):
    world.run()
    first = len(world.web.searches())
    world.run()
    assert first == len(boards.SITES) and not world.web.searches()
    world.run(again=True)
    assert len(world.web.searches()) == first


def test_one_failing_site_keeps_its_date_and_the_others_save_theirs(world):
    world.run()
    world.today += 3 * DAY
    answer = world.web.__call__

    def ashby_fails(request):
        if b"ashbyhq" in request.content:
            world.web.requests.append(request)
            return httpx.Response(500)
        return answer(request)
    world.monkeypatch.setattr(Web, "__call__", lambda self, request: ashby_fails(request))
    report = world.run()
    dates = world.dates()
    assert dates.pop("ashby/data engineer") == TODAY
    assert set(dates.values()) == {TODAY + 3 * DAY}
    assert report.sites["ashby"]["search_failed"] and not report.sites["lever"]["search_failed"]


# --- Credits -------------------------------------------------------------------------------

def test_tavily_is_asked_first_with_the_agreed_request(world):
    world.run()
    bodies = {tuple(body["include_domains"]): body for body in world.web.searches()}
    assert all(body["search_depth"] == "basic" and body["max_results"] == 20 for body in bodies.values())
    assert any("job-boards.eu.greenhouse.io" in domains for domains in bodies) and not world.web.searches(SERPER)
    assert world.report.credits == {"tavily": len(boards.SITES), "serper": 0}


def test_searches_per_role():
    searches = due(("data engineer", "analytics engineer"), {}, TODAY, 30)
    count = Counter(search.site.key for search in searches)
    assert {key for key, n in count.items() if n == 2} == {"greenhouse", "lever", "ashby", "workday"}
    assert query(next(search for search in searches if search.site.key == "breezy")) == '("data engineer" OR "analytics engineer") job'


@pytest.mark.parametrize("status", [432, 401, 500])
def test_serper_takes_over_when_tavily_fails(world, status):
    world.web.status[TAVILY] = status
    world.web.found = {"jobs.lever.co": [f"https://jobs.lever.co/acme/{lever_id(1)}"]}
    world.web.lever["acme"] = ("Acme Analytics", [lever_posting()])
    report = world.run()
    assert report.credits["serper"] and world.jobs() == [("Data Engineer", "Acme Analytics", "lever")]
    assert set(world.dates().values()) == {TODAY}
    body = next(body for body in world.web.searches(SERPER) if "site:jobs.lever.co" in body["q"])
    assert body["tbs"] == "cdr:1,cd_min:11/25/2026,cd_max:12/25/2026" and body["page"] == 1


def test_serper_pages_go_on_until_one_brings_no_new_link(world):
    world.web.status[TAVILY] = 432
    link = "https://jobs.lever.co/acme/{}".format
    world.web.serper_pages = [[link(lever_id(1))], [link(lever_id(1)), link(lever_id(2))], [link(lever_id(2))], [link(lever_id(3))]]
    world.run()
    pages = [body["page"] for body in world.web.searches(SERPER) if "site:jobs.lever.co" in body["q"]]
    assert pages == [1, 2, 3]


def test_all_credits_gone_ends_normally_and_keeps_every_date(world):
    world.run()
    before = world.dates()
    world.today += 2 * DAY
    world.web.status.update({TAVILY: 432, SERPER: 400})
    world.monkeypatch.setattr("src.ats_search.search.serper_request", lambda *args: (_ for _ in ()).throw(
        PublicSearchError("serper", "quota_exhausted")))
    report = world.run()
    assert board_search.CREDITS_GONE in report.notes and world.dates() == before
    world.web.status.clear()
    world.today += DAY
    world.run()
    assert window(world) == [(str(TODAY - DAY), str(TODAY + 3 * DAY))]


def test_descriptions_leave_the_last_hundred_tavily_credits_to_the_board_search(world):
    for _ in range(3):
        search_credits.count("tavily", search_credits.DESCRIPTIONS)
    world.monkeypatch.setenv("TAVILY_MONTHLY_CREDITS", "103")
    assert not search_credits.available("tavily", search_credits.DESCRIPTIONS)
    assert search_credits.available("tavily", search_credits.BOARDS)
    world.run()
    assert len(world.web.searches()) == len(boards.SITES) and not world.web.searches(SERPER)


def test_the_months_own_count_stops_tavily_for_the_board_search_too(world):
    world.monkeypatch.setenv("TAVILY_MONTHLY_CREDITS", "2")
    world.run()
    assert len(world.web.searches()) == 2 and world.web.searches(SERPER)


def test_no_key_reads_the_known_boards_only(world):
    world.monkeypatch.setenv("TAVILY_API_KEY", "")
    world.monkeypatch.setenv("SERPER_API_KEY", "")
    alert(apply_url=greenhouse("acme", 9), title="Office Manager")
    world.web.boards["acme"] = [posting(1)]
    report = world.run()
    assert board_search.NO_KEYS in report.notes and not world.dates()
    assert ("Senior Data Engineer", "Acme Analytics", "greenhouse") in world.jobs()


# --- Boards and postings ---------------------------------------------------------------------

@pytest.mark.parametrize("url, key", [
    ("https://tbc.wd12.myworkdayjobs.com/en-US/LyricCareers/job/Remote/Data-Engineer_R1?q=1",
     "workday:tbc.wd12.myworkdayjobs.com/lyriccareers:data-engineer_r1"),
    ("https://job-boards.eu.greenhouse.io/acme/jobs/12", "greenhouse:eu/acme:12"),
    (f"https://jobs.lever.co/acme/{lever_id(1)}/apply", f"lever:acme:{lever_id(1)}"),
    ("https://acme.bamboohr.com/careers/12", "bamboohr:acme:12"),
    ("https://careers-acme.icims.com/jobs/5774/data-engineer/job?mode=view", "icims:careers-acme:5774"),
    ("https://jobs.smartrecruiters.com/Acme/743999123456-data-engineer", "smartrecruiters:acme:743999123456"),
    ("https://acme.breezy.hr/p/0123456789ab-data-engineer", "breezy:acme:0123456789ab"),
    ("https://eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/1234",
     "oracle:eeho.fa.us2.oraclecloud.com/cx_1:1234"),
])
def test_links_name_their_board_and_posting(url, key):
    assert boards.named(url).key == key


@pytest.mark.parametrize("url", ["https://www.bamboohr.com/careers/12", "https://example.com/jobs/1", "", None,
                                 "https://greenhouse.io.evil.test/acme/jobs/1", "https://user@jobs.lever.co/acme"])
def test_other_links_name_nothing(url):
    assert boards.named(url) is None


def test_known_boards_are_read_whole_once_a_day_with_older_jobs(world):
    alert(apply_url=greenhouse("acme", 9), title="Office Manager")
    old = posting(1)
    old["first_published"] = "2025-01-10T00:00:00Z"
    world.web.boards["acme"] = [old, posting(2, title="Account Manager")]
    world.run()
    assert ("Senior Data Engineer", "Acme Analytics", "greenhouse") in world.jobs()
    # J-40: a new job keeps the page of its description.
    assert world.rows("""SELECT count(*) FROM company_page_links JOIN raw_jobs USING (record_key)
                         WHERE url = apply_url AND source = 'greenhouse' AND company_name = 'Acme Analytics'""")[0][0] >= 1
    world.run(again=True)
    assert not world.web.hosts["boards-api.greenhouse.io"]
    world.today += DAY
    world.run()
    assert world.web.hosts["boards-api.greenhouse.io"] == 1


def test_a_closed_result_leads_to_the_companys_other_opening(world):
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(2, title="Data Engineer II")]
    report = world.run()
    assert world.jobs() == [("Data Engineer II", "Acme Analytics", "greenhouse")]
    assert report.sites["greenhouse"]["removed"]["closed"] == 1
    world.today += DAY
    world.web.found = {}
    world.run()
    assert world.web.hosts["boards-api.greenhouse.io"] == 1                       # the new board is known now


def test_company_and_text_come_from_the_posting_never_from_the_link_or_snippet(world):
    """tbc.wd12.myworkdayjobs.com is Lyric."""
    base = "https://tbc.wd12.myworkdayjobs.com/wday/cxs/tbc/LyricCareers"
    path = "/job/Remote-US/Data-Engineer_R1"
    world.web.found = {"myworkdayjobs.com": ["https://tbc.wd12.myworkdayjobs.com/en-US/LyricCareers" + path]}
    answer = Web.__call__

    def workday(self, request):
        if str(request.url) == base + "/jobs":
            self.requests.append(request)
            return httpx.Response(200, json={"total": 1, "jobPostings": [
                {"title": "Data Engineer", "externalPath": path, "locationsText": "Remote, US"}]})
        if str(request.url) == base + path:
            self.requests.append(request)
            return httpx.Response(200, json={
                "jobPostingInfo": {"title": "Data Engineer", "location": "Remote, US", "jobDescription": as_html(text()),
                                   "startDate": "2026-12-20", "country": {"descriptor": "United States of America"}},
                "hiringOrganization": {"name": "Lyric - Health"}})
        return answer(self, request)
    world.monkeypatch.setattr(Web, "__call__", workday)
    world.run()
    assert world.jobs() == [("Data Engineer", "Lyric - Health", "workday")]


def test_a_posting_that_states_no_company_is_not_saved_and_says_why(world):
    url = "https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL/jobs/55"
    world.web.found = {"jobs.dayforcehcm.com": [url]}
    world.web.pages[url] = "<html><body><h1>Data Engineer</h1><p>Loading</p></body></html>"
    for _ in range(store.MAX_READS):
        world.run()
        world.today += DAY
    assert not world.jobs()
    (row,) = world.rows("SELECT reason_kind, reason FROM ats_jobs")
    assert row[0] == filters.UNREAD and "company name" in row[1]


def test_a_posting_page_is_read_when_the_site_has_no_list(world):
    url = "https://jobs.dayforcehcm.com/en-US/acme/CANDIDATEPORTAL/jobs/55"
    world.web.found = {"jobs.dayforcehcm.com": [url]}
    world.web.pages[url] = job_page("Harbor Freight Lines")
    world.run()
    assert world.jobs() == [("Data Engineer", "Harbor Freight Lines", "dayforce")]


@pytest.mark.parametrize("status, words", [(403, "refused"), (429, "limited")])
def test_a_refusing_site_is_left_alone_and_the_others_go_on(world, status, words):
    alert(1, apply_url=f"https://jobs.lever.co/acme/{lever_id(9)}", title="Office Manager")
    alert(2, apply_url=f"https://jobs.lever.co/other/{lever_id(8)}", title="Shop Manager", company="Other Works")
    alert(3, apply_url=greenhouse("acme", 9), title="Store Manager", company="Third Works")
    world.web.status["api.lever.co"] = status
    world.web.boards["acme"] = [posting(1)]
    report = world.run()
    assert world.web.hosts["api.lever.co"] == 1                       # not asked again after its refusal
    assert ("Senior Data Engineer", "Acme Analytics", "greenhouse") in world.jobs()
    assert any("Lever was left alone" in note and words in note for note in report.notes)
    assert world.rows("SELECT count(*) FROM ats_boards WHERE site = 'lever' AND read_on IS NOT NULL") == [(0,)]


def test_a_broken_board_never_stops_the_run(world):
    alert(1, apply_url=greenhouse("broken", 9), title="Office Manager")
    alert(2, apply_url=greenhouse("acme", 9), title="Store Manager", company="Third Works")
    world.web.boards = {"broken": "not a list", "acme": [posting(1)]}
    world.run()
    assert ("Senior Data Engineer", "Acme Analytics", "greenhouse") in world.jobs()


# --- Filters -----------------------------------------------------------------------------------

@pytest.mark.parametrize("title, fits", [
    ("Senior Data Engineer", True), ("Sr. Data Engineer", True), ("Data Engineer II", True), ("DATA ENGINEER (Remote)", True),
    ("Lead Data Engineer, Payments", True), ("Data Center Engineer", False), ("Data Engineering Manager", False),
    ("Database Engineer", False), ("Account Manager", False)])
def test_role(title, fits):
    assert filters.matches_role(title, ("data engineer",)) is fits


def test_must_have_is_a_whole_word_in_any_case():
    said = "We use POSTGRESQL, C++ and Power  BI."
    assert filters.mentioned(said, ("sql", "C", "c++", "power bi", "R")) == ("c++", "power bi")


@pytest.mark.parametrize("words, dropped", [
    ("Databricks required", True), ("Databricks preferred", False), ("Snowflake or Databricks", False),
    ("Requirements\nSnowflake or Databricks", False), ("Requirements\nExperience with Snowflake/Databricks", False),
    ("Requirements\n5+ years with Databricks", True), ("Requirements\nPython\n\nNice to have\nDatabricks", False),
    ("Requirements\nTools such as Databricks", False), ("You will work with Databricks every day.", False),
    ("Must have Databricks experience.", True), ("Databricks is not required", False)])
def test_skip_only_when_clearly_required(words, dropped):
    assert filters.clearly_required(words, "databricks") is dropped


def test_filters_run_in_order_and_only_passing_jobs_are_saved_and_scored(world):
    world.boxes(must_have="Fivetran, BigQuery", skip_if_required="Databricks")
    alert(apply_url=greenhouse("acme", 99), title="Office Manager", company="Desk Works")
    world.web.boards["acme"] = [
        posting(1, title="Data Engineer Good", jd=text("Fivetran")), posting(2, title="Data Engineer Paris", location="Paris, France"),
        posting(3, title="Account Manager"), posting(4, title="Data Engineer Oracle", jd=text("Oracle")),
        posting(5, title="Data Engineer Spark", jd=text("Fivetran") + "\nDatabricks is required\n")]
    report = world.run()
    assert world.reasons() == {"Data Engineer Good": "", "Data Engineer Paris": "location", "Account Manager": "role",
                               "Data Engineer Oracle": "must_have", "Data Engineer Spark": "skip_if_required"}
    assert report.sites["greenhouse"]["new"] == 1
    assert report.sites["greenhouse"]["found"] == 5
    assert world.to_score() == {"Data Engineer Good"}
    with database.get_connection() as connection:
        assert len(store.filtered_out(connection)) == 4


def test_a_typed_role_is_scored_even_when_the_built_in_titles_do_not_know_it(world):
    world.boxes(roles="marketing manager")
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1, title="Marketing Manager")]
    world.run()
    assert world.to_score() == {"Marketing Manager"}
    assert "Marketing Manager" in {job["title"] for job in repository.load_all_jobs(None)}


def test_changing_a_skill_box_filters_again_without_requests_or_new_scores(world):
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1, title="Data Engineer A", jd=text("Snowflake")),
                                posting(2, title="Data Engineer B", jd=OTHER_JD + "\n\nRequirements\nOracle required\n")]
    world.run()
    assert len(world.jobs()) == 2
    retired = []
    world.monkeypatch.setattr(store, "_retire_score", lambda *args: retired.append(args))
    world.web.requests.clear()
    world.boxes(skip_if_required="Oracle")
    assert board_search.refilter_if_needed()
    assert world.reasons() == {"Data Engineer A": "", "Data Engineer B": "skip_if_required"}
    assert world.to_score() == {"Data Engineer A"} and len(world.jobs()) == 2             # hidden, never deleted
    assert {job["title"] for job in repository.load_all_jobs(None)} == {"Data Engineer A"}
    world.boxes(skip_if_required="")
    assert board_search.refilter_if_needed() and not board_search.refilter_if_needed()
    assert world.to_score() == {"Data Engineer A", "Data Engineer B"}
    assert not world.web.requests and not retired


def test_retyping_the_same_entries_is_no_change(world):
    world.run()
    world.boxes(roles="DATA   ENGINEER,\ndata engineer")
    assert not board_search.refilter_if_needed()


def test_emptying_the_roles_leaves_the_saved_jobs_as_they_are(world):
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1), posting(2, title="Account Manager")]
    world.run()
    world.boxes(roles="")
    assert not board_search.refilter_if_needed()
    assert world.reasons() == {"Senior Data Engineer": "", "Account Manager": "role"}


def test_keep_this_one(world):
    world.boxes(must_have="BigQuery")
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1)]
    world.run()
    assert not world.jobs()
    with database.get_connection() as connection:
        (row,) = store.filtered_out(connection)
    assert row["reason"] == "The description mentions none of: BigQuery"
    board_search.keep(row["posting_key"])
    assert world.to_score() == {"Senior Data Engineer"}
    world.today += DAY
    world.run()
    assert world.to_score() == {"Senior Data Engineer"}
    with database.get_connection() as connection:
        assert not store.filtered_out(connection)


def test_nice_to_have_orders_equal_scores_and_shows_on_the_job(world):
    world.boxes(nice_to_have="dbt, Airflow")
    jobs = [dict(record_key=key, title=key, company_name=key, location="", description=words, ai_score=score, application_status="new",
                 discovered_at=datetime(2026, 12, 20, tzinfo=timezone.utc)) for key, words, score in (
                     ("one", "dbt", 80), ("none", "Excel", 80), ("both", "Airflow and DBT", 80), ("top", "Excel", 90))]
    shown = repository.prepare_job_display(jobs)
    assert [job["title"] for job in shown] == ["top", "both", "one", "none"]
    assert shown[1]["nice_to_have"] == ("dbt", "Airflow") and "nice_to_have" not in shown[3]


# --- Comparing and saving ------------------------------------------------------------------------

def test_the_same_job_on_two_sites_is_saved_once(world):
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)], "jobs.lever.co": [f"https://jobs.lever.co/acme/{lever_id(1)}"]}
    world.web.boards["acme"] = [posting(1)]
    world.web.lever["acme"] = ("Acme Analytics", [lever_posting(1, title="Senior Data Engineer")])
    report = world.run()
    assert len(world.jobs()) == 1
    assert sum(row["new"] for row in report.sites.values()) == 1 and sum(row["already"] for row in report.sites.values()) == 1


def test_an_alert_without_description_gets_the_board_text_and_keeps_its_own_facts(world):
    key = alert(title="Sr Data Engineer", location="United States")
    found_at = world.rows("SELECT discovered_at, job_fingerprint FROM raw_jobs")
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1)]
    report = world.run()
    title, location, description, source, link = stored(world, key)
    assert (title, location, source, link) == ("Senior Data Engineer", "Remote - United States", "linkedin", "https://jobs.example-source.test/view/1")
    assert "Snowflake" in description and len(world.jobs()) == 1
    assert world.rows("SELECT discovered_at, job_fingerprint FROM raw_jobs") == found_at
    assert world.rows("SELECT final_url, official_url_status, official_job_url FROM job_enrichment_attempts") == [
        (greenhouse("acme", 1), "MATCHED_UNVERIFIED", None)]
    assert report.sites["greenhouse"]["updated"] == 1 and report.sites["greenhouse"]["new"] == 0
    assert world.to_score() == {"Senior Data Engineer"}
    world.today += DAY
    assert world.run().sites["greenhouse"]["already"] == 1


def test_a_link_already_in_the_database_matches_before_the_words(world):
    key = alert(title="Data Wizard", company="A Trade Name", apply_url=greenhouse("acme", 1))
    world.web.boards["acme"] = [posting(1)]
    world.run()
    assert len(world.jobs()) == 1 and stored(world, key)[0] == "Senior Data Engineer"
    assert world.jobs()[0][1] == "A Trade Name"


def test_an_uncertain_match_is_not_merged(world):
    alert(title="Senior Data Engineer", location="Austin, TX", description=OTHER_JD)
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1, title="Staff Data Engineer", location="Denver, CO, United States (Remote)")]
    world.run()
    assert len(world.jobs()) == 2


@pytest.mark.parametrize("status", ["removed", "applied"])
@pytest.mark.parametrize("by_link", [True, False])
def test_a_removed_or_applied_job_never_comes_back(world, status, by_link):
    key = alert(description=text(), status=status, **({"apply_url": greenhouse("acme", 1)} if by_link else {}))
    before = stored(world, key)
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1)]
    report = world.run()
    assert len(world.jobs()) == 1 and stored(world, key) == before and not world.to_score()
    assert report.sites["greenhouse"]["already"] == 1
    assert world.rows("SELECT status FROM application_status") == [(status,)]


def test_a_saved_job_the_user_removed_stays_removed(world):
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1)]
    world.run()
    ((key,),) = world.rows("SELECT record_key FROM raw_jobs")
    world.rows("INSERT INTO application_status (record_key, status, updated_at) VALUES (?, 'removed', now())", key)
    world.today += DAY
    world.web.boards["acme"] = [posting(1, jd=OTHER_JD)]
    world.run()
    assert len(world.jobs()) == 1 and not world.to_score()


@pytest.mark.parametrize("new_text, scored_again", [
    (text().replace("\n", "\n\n").replace("with Snowflake", "with  SNOWFLAKE."), False), (text("Oracle"), True), (OTHER_JD, True)],
    ids=["layout", "one requirement", "another text"])
def test_a_job_is_scored_again_only_when_its_description_changed(world, new_text, scored_again):
    retired = []
    world.monkeypatch.setattr(store, "_retire_score", lambda connection, keys: retired.append(set(keys)))
    key = alert(description=text(), apply_url=greenhouse("acme", 1))
    world.web.boards["acme"] = [posting(1, jd=new_text)]
    world.run()
    assert retired == ([{key}] if scored_again else [])
    assert (world.rows("SELECT description_updated_at IS NOT NULL FROM raw_jobs") == [(True,)]) is scored_again


def test_retiring_a_score_keeps_it_in_the_history(world):
    from src.candidate_assessments import initialize as initialize_assessments
    key = alert(description=text())
    with database.get_connection() as connection:
        initialize_assessments(connection)
        connection.execute("INSERT INTO candidates (candidate_id, first_name, last_name, revision) VALUES ('me', 'A', 'B', 1)")
        connection.execute("INSERT INTO candidate_assessments VALUES ('a1', 'me', 'job', ?, 'resume', '{}', now(), 'automatic', NULL)", [key])
        connection.execute("INSERT INTO candidate_active_assessments VALUES ('me', 'job', 'a1')")
        store._retire_score(connection, [key])
        assert connection.execute("SELECT count(*) FROM candidate_active_assessments").fetchone() == (0,)
        assert connection.execute("SELECT count(*) FROM candidate_assessments").fetchone() == (1,)
        assert connection.execute("SELECT revision FROM candidates").fetchone() == (2,)


def test_a_posting_that_leaves_the_list_is_closed_and_kept_on_record(world):
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1)]
    world.run()
    world.today += DAY
    world.web.boards["acme"] = []
    world.run()
    assert world.reasons() == {"Senior Data Engineer": "closed"} and not world.to_score() and len(world.jobs()) == 1


def test_board_jobs_take_no_paid_description_search(world):
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1)]
    world.run()
    selected, _ = service.load_daily_enrichment_plan(resume_hash="resume")
    assert not selected


@pytest.mark.parametrize("known", [True, False], ids=["alert job", "new job"])
def test_the_page_opens_the_official_posting(world, known):
    from src.ui.job_links import select_job_open_target
    if known:
        alert()
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1)]
    world.run()
    (job,) = repository.load_all_jobs(None)
    assert select_job_open_target(job).url == greenhouse("acme", 1)


# --- The summary -----------------------------------------------------------------------------------

def test_the_summary_is_saved_with_every_site_and_no_job(world):
    world.web.found = {"job-boards.greenhouse.io": [greenhouse("acme", 1)]}
    world.web.boards["acme"] = [posting(1), posting(2, title="Account Manager")]
    world.run()
    (saved,) = run_summary.saved_runs()
    row = next(row for row in saved["job_boards"]["sites"] if row["site"] == "Greenhouse")
    assert row["searched"] == "2026-11-25 to 2026-12-25" and (row["found"], row["new"], row["removed"]) == (2, 1, {"role": 1})
    assert len(saved["job_boards"]["sites"]) == len(boards.SITES)
    assert "Acme" not in json.dumps(saved) and "engineer" not in json.dumps(saved).casefold()


def test_the_credit_count_creates_the_database_folder_when_it_is_missing(tmp_path, monkeypatch):
    from src import database
    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "not there yet" / "jobs.duckdb")
    search_credits.count("tavily", search_credits.DESCRIPTIONS)
    assert search_credits.used("tavily") == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
