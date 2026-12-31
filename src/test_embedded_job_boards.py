"""J-09: a job board inside, or linked with any words from, the company's own careers page is a lead.

Every company, page and board here is invented; nothing is requested (httpx.MockTransport).
The tests run the real search step with the public search answered by a stand-in.
"""
from __future__ import annotations

import json
from itertools import permutations
from unittest.mock import patch

import httpx
import pytest

from src.enrichment import employer_careers as careers
from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats import ATS_DISCOVERY_CACHE
from src.enrichment.host_pauses import RateLimitGuard

COMPANY = "Quorvane Analytics"
TITLE = "Analytics Engineer"
PAGE = "https://www.quorvane.com/careers"
JOBS_PAGE = "https://www.quorvane.com/company/open-positions"
BODY = " ".join(
    "Responsibilities include building dbt models, owning warehouse data quality, partnering with "
    "analysts and maintaining reliable SQL pipelines. Requirements include Python, SQL and Snowflake."
    for _ in range(12))
SLUG = "zq7talent"             # unlike any name that could be guessed from the company
GH_API = f"https://boards-api.greenhouse.io/v1/boards/{SLUG}/jobs?content=true"
GH_POST = f"https://job-boards.greenhouse.io/{SLUG}/jobs/%s"
GH_SCRIPT = f"<script src='https://boards.greenhouse.io/embed/job_board/js?for={SLUG}'></script>"
GH_FRAME = f"<iframe src='https://boards.greenhouse.io/embed/job_board?for={SLUG}'></iframe>"
GH_VIEW_ALL = f"<a href='https://boards.greenhouse.io/{SLUG}'>View all</a>"
LEVER_FRAME = "<iframe src='https://jobs.lever.co/kv2people'></iframe>"
LEVER_API = "https://api.lever.co/v0/postings/kv2people?mode=json"
ASHBY_FRAME = "<iframe src='https://jobs.ashbyhq.com/wx9crew/embed'></iframe>"
ASHBY_API = "https://api.ashbyhq.com/posting-api/job-board/wx9crew"
SMART_FRAME = "<iframe src='https://careers.smartrecruiters.com/PT4Group'></iframe>"
SMART_API = "https://api.smartrecruiters.com/v1/companies/pt4group/postings"
WORKDAY_FRAME = "<iframe src='https://quorvane.wd5.myworkdayjobs.com/External'></iframe>"
APIS = {"greenhouse": GH_API, "lever": LEVER_API, "ashby": ASHBY_API, "smartrecruiters": SMART_API}
BOARD_HOSTS = ("greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com", "myworkdayjobs.com",
               "careerplug.com", "bamboohr.com")
VERIFIED, MATCHED = resolver.OFFICIAL_FOUND_VERIFIED, resolver.OFFICIAL_MATCHED_UNVERIFIED


@pytest.fixture(autouse=True)
def clean_caches():
    careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    yield
    careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()


def page(body, title=f"Careers | {COMPANY}, Inc."):
    return f"<html><head><title>{title}</title></head><body><h1>Careers</h1>{body}</body></html>"


def posting(company=COMPANY, title=TITLE):
    node = {"@context": "https://schema.org", "@type": "JobPosting", "title": title,
            "hiringOrganization": {"@type": "Organization", "name": company}, "jobLocationType": "TELECOMMUTE",
            "applicantLocationRequirements": {"@type": "Country", "name": "United States"},
            "description": f"<p>{BODY}</p>"}
    return f"<html><head><script type='application/ld+json'>{json.dumps(node)}</script></head></html>"


def board(*jobs):
    return {"jobs": [{"id": number, "title": title, "absolute_url": GH_POST % number,
                      "location": {"name": "Remote - US"}} for number, title in jobs]}


class Web:
    def __init__(self, pages):
        self.pages, self.requests = pages, []

    def __call__(self, request):
        url = str(request.url)
        self.requests.append(url)
        body = self.pages.get(url)
        if isinstance(body, (dict, list)):
            return httpx.Response(200, json=body, request=request)
        return httpx.Response(200 if body is not None else 404, text=body or "",
                              headers={"content-type": "text/html"}, request=request)

    def boards(self):
        """The requests that went to a job site."""
        return [url for url in self.requests if httpx.URL(url).host.endswith(BOARD_HOSTS)]


def look_up(pages, *, leads=None, company=COMPANY, guard=None, home=(), found=(), **extra):
    """One job through the search step. ``leads``: the pages the public search returned."""
    job = {"record_key": "j09", "source": "linkedin", "title": TITLE, "company_name": company,
           "location": "Remote USA", **extra}
    web = Web({GH_API: board((111, TITLE)), GH_POST % 111: posting(company), **pages})
    leads = [url for url in pages if not httpx.URL(url).host.endswith(BOARD_HOSTS)] if leads is None else leads

    def search(record, client, provider=None):
        record["public_search_trace"] = {"organic_results": [{"url": url} for url in leads]}
        return list(found)
    with httpx.Client(transport=httpx.MockTransport(web), follow_redirects=True) as client, \
            patch.object(resolver, "search_candidates", side_effect=search), \
            patch.object(resolver, "discover_ats_candidates", return_value=[]), \
            patch.object(careers, "corporate_roots", return_value=list(home)), \
            patch.object(careers, "parent_roots_from_careers_leads", return_value=[]), \
            patch.object(resolver, "fetch_dynamic_job_description", return_value=None), \
            patch("src.employer_ownership_registry.record_admission") as admission:
        if guard is not None:
            guard.install(client)
        result = resolver.resolve_official_job(job, client, stages=(resolver.SEARCH_STAGE,))
    assert not admission.called
    return result, web, job


def log(job):
    return " / ".join(f"{e.get('reason', '')} {e.get('detail', '')}".replace("_", " ")
                      for e in job["employer_discovery_trace"])


# --- A board inside the page, or linked with other words ----------------------------------------

@pytest.mark.parametrize("body", [GH_SCRIPT, GH_FRAME, GH_VIEW_ALL,
                                  f"<a href='https://job-boards.greenhouse.io/{SLUG}'><img src='/x.png'></a>"])
def test_a_board_on_the_companys_own_careers_page_gives_the_posting(body):
    result, web, job = look_up({PAGE: page(body)})
    assert result.status == MATCHED and result.description_result.word_count > 100
    assert web.requests == [PAGE, GH_API, GH_POST % 111]


@pytest.mark.parametrize("body, words", [
    (GH_SCRIPT, "job board found inside the page"), (GH_FRAME, "job board found inside the page"),
    (GH_VIEW_ALL, "job board linked from the page")])
def test_the_log_says_where_the_board_was_and_what_happened(body, words):
    _, _, job = look_up({PAGE: page(body)})
    assert words in log(job) and "Greenhouse" in log(job) and "only a lead" in log(job)
    assert "job board from the page read" in log(job)


def test_the_run_log_line_is_in_plain_words():
    from src import run_journal, run_journal_steps
    lines = []
    with patch.object(run_journal, "note", side_effect=lambda text, **_: lines.append(text)), \
            patch.object(run_journal, "guarded", side_effect=lambda write, *a, **k: write(*a, **k)):
        _, _, job = look_up({PAGE: page(GH_SCRIPT)})
        for event in job["employer_discovery_trace"]:
            run_journal_steps.employer_trace(event)
    text = "\n".join(lines)
    assert "job board found inside the page" in text and "job board from the page read" in text


def test_a_careerplug_list_in_a_frame_is_read():
    host = "https://zq7talent.careerplug.com"
    node = {"@type": "JobPosting", "title": TITLE, "identifier": {"value": "30001"}, "description": f"<p>{BODY}</p>",
            "hiringOrganization": {"name": COMPANY},
            "jobLocation": {"address": {"addressLocality": "Austin", "addressRegion": "TX", "addressCountry": "US"}}}
    listed = f"<html><script type='application/ld+json'>{json.dumps(node)}</script></html>"
    result, web, _ = look_up({PAGE: page(f"<iframe src='{host}/?embed=1'></iframe>"), f"{host}/jobs": listed},
                             location="Austin, TX")
    assert result.status == MATCHED and set(web.boards()) == {f"{host}/jobs"}


# --- Only a lead ---------------------------------------------------------------------------------

@pytest.mark.parametrize("body", [GH_SCRIPT, GH_FRAME, GH_VIEW_ALL])
def test_a_posting_found_this_way_is_never_verified(body):
    result, _, job = look_up({PAGE: page(body)})
    assert result.status == MATCHED != VERIFIED
    assert not result.employer_provenance and not job.get("employer_careers_provenance")
    assert not careers.CAREERS_CACHE


@pytest.mark.parametrize("company, title", [("Brellwick Foods", TITLE), (COMPANY, "Payroll Clerk")])
def test_the_postings_company_and_title_are_checked_as_before(company, title):
    pages = {PAGE: page(GH_SCRIPT), GH_API: board((111, title)), GH_POST % 111: posting(company, title)}
    result, _, _ = look_up(pages)
    assert result.status not in (VERIFIED, MATCHED)


# --- Whose page it is ----------------------------------------------------------------------------

@pytest.mark.parametrize("name, url, title, company", [
    ("another company's page", "https://www.brellwick.com/careers", "Careers | Brellwick Foods", COMPANY),
    ("a recruiter's page about the company", "https://www.staffolio.com/jobs", f"Jobs at {COMPANY}", COMPANY),
    ("the title names another company", PAGE, "Careers | Quorvane Foods", COMPANY),
    ("the title names only part of the company", PAGE, "Careers | Quorvane", COMPANY),
    ("no title", PAGE, "", COMPANY),
    ("the first word is general", "https://www.first.com/careers", "Careers | First Quorvane", "First Quorvane"),
    ("the first word is general", "https://www.datamere.com/careers", "Careers | Data Mere", "Data Mere"),
    ("the name only in a subdomain", "https://quorvane.brellwick.com/careers", f"Careers | {COMPANY}", COMPANY),
    ("the name only in the path", "https://www.brellwick.com/quorvane/careers", f"Careers | {COMPANY}", COMPANY),
    ("the name only in the query", "https://www.brellwick.com/careers?c=quorvane", f"Careers | {COMPANY}", COMPANY),
    ("the name later in the domain", "https://www.joinquorvane.com/careers", f"Careers | {COMPANY}", COMPANY),
    ("shared hosting", "https://quorvane.wixsite.com/careers", f"Careers | {COMPANY}", COMPANY),
    ("shared hosting", "https://quorvane.github.io/careers", f"Careers | {COMPANY}", COMPANY),
    ("shared hosting of the same name", "https://someone.webflow.io/careers", "Careers | Webflow Labs", "Webflow Labs"),
    ("the registered domain is not certain", "https://quorvane.k12.ca.us/careers", f"Careers | {COMPANY}", COMPANY),
    ("the registered domain is not certain", "https://www.quorvane.edu.zz/careers", f"Careers | {COMPANY}", COMPANY),
    ("a short first word that only begins the domain", "https://www.kvofoods.com/careers", "Careers | KVO Foods", "KVO Foods"),
    ("the home page", "https://www.quorvane.com/", f"{COMPANY}", COMPANY),
    ("the home page in English", "https://www.quorvane.com/en-us", f"{COMPANY}", COMPANY),
    ("a page that is not about jobs", "https://www.quorvane.com/products", f"Products | {COMPANY}", COMPANY),
    ("a news page", "https://www.quorvane.com/news/careers", f"News | {COMPANY}", COMPANY),
])
def test_a_page_that_is_not_clearly_the_companys_careers_page_gives_no_lead(name, url, title, company):
    result, web, job = look_up({url: page(GH_SCRIPT + GH_VIEW_ALL, title)}, company=company)
    assert web.requests == [url], name
    assert result.status not in (VERIFIED, MATCHED) and "job board" not in log(job)


@pytest.mark.parametrize("url, title, company", [
    ("https://www.quorvane.co.uk/careers", f"Careers | {COMPANY}", COMPANY),
    ("https://careers.quorvane.com.au/", f"Careers | {COMPANY}", COMPANY),
    ("https://jobs.quorvane.com/", f"{COMPANY} jobs", COMPANY),
    ("https://quorvane-analytics.io/en-us/careers/job-openings", f"Job Openings | {COMPANY}, Inc.", COMPANY),
    (JOBS_PAGE, f"Open positions | {COMPANY}", COMPANY),
    ("https://www.kvo.com/careers", "Careers | KVO Foods", "KVO Foods"),      # a short word is the whole name
])
def test_the_companys_own_careers_page_in_other_forms(url, title, company):
    result, _, _ = look_up({url: page(GH_SCRIPT, title)}, company=company)
    assert result.status == MATCHED


# --- Which addresses name a board ----------------------------------------------------------------

@pytest.mark.parametrize("body", [
    "<script src='https://boards.greenhouse.io/embed/job_board/js'></script>",                        # no account
    f"<script src='https://boards.greenhouse.io/embed/job_board/js?for={SLUG}&for=other'></script>",  # two accounts
    "<script src='https://static.smartrecruiters.com/job-widget/1.4/script/smart_widget.js'></script>",
    "<script src='https://www.quorvane.com/static/greenhouse.js'></script>",
    f"<script>load('https://boards.greenhouse.io/embed/job_board/js?for={SLUG}')</script>",           # not run, not read
    f"<!-- {GH_SCRIPT} -->",
    f"<iframe src='https://boards.greenhouse.io/embed/job_app?for={SLUG}&token=111'></iframe>",       # an application form
    f"<a href='https://boards.greenhouse.io/{SLUG}/jobs/111/apply'>Apply</a>",
    "<a href='https://jobs.lever.co/kv2people/0c1d2e3f-1111-2222-3333-444455556666/apply'>Start</a>",
    "<a href='https://app.greenhouse.io/users/sign_in'>Sign in</a>",
    "<a href='https://app.careerplug.com/user/sign_in'>Sign in</a>",
    "<a href='https://www.linkedin.com/company/quorvane/jobs'>View all</a>",
    "<iframe src='http://boards.greenhouse.io/embed/job_board?for=zq7talent'></iframe>",
])
def test_an_address_that_does_not_name_one_board_gives_no_lead(body):
    _, web, job = look_up({PAGE: page(body)})
    assert web.requests == [PAGE] and "job board" not in log(job)


def test_a_malformed_link_on_the_page_is_passed_over():
    from src.enrichment import embedded_boards
    job = {"title": TITLE, "company_name": COMPANY}
    embedded_boards.record(job, [(page("<a href='https://[broken'>View all</a>" + GH_FRAME), PAGE)])
    assert [key[:2] for key in job[embedded_boards.LEADS]] == [("greenhouse", SLUG)]


def test_scripts_and_frames_are_never_downloaded_or_run():
    body = GH_SCRIPT + GH_FRAME + "<script src='https://cdn.quorvane.com/jobs.js'></script>"
    _, web, _ = look_up({PAGE: page(body)})
    assert web.requests == [PAGE, GH_API, GH_POST % 111]      # the board reader's own requests only


@pytest.mark.parametrize("body, site", [
    (WORKDAY_FRAME, "Workday"), ("<script src='https://quorvane.bamboohr.com/js/embed.js'></script>", "BambooHR")])
def test_a_site_the_lead_code_cannot_read_is_recorded_and_not_read(body, site):
    result, web, job = look_up({PAGE: page(body)})
    assert web.requests == [PAGE] and result.status not in (VERIFIED, MATCHED)
    assert "job board found inside the page" in log(job) and site in log(job)
    assert "job board from the page not read" in log(job)


# --- At most two boards; a labeled lead is never lost --------------------------------------------

LABELED = {"greenhouse": f"<a href='https://boards.greenhouse.io/{SLUG}'>Careers</a>",
           "lever": "<a href='https://jobs.lever.co/kv2people'>Open positions</a>",
           "ashby": "<a href='https://jobs.ashbyhq.com/wx9crew'>Jobs</a>"}


def test_two_boards_are_read_and_three_are_not():
    _, web, _ = look_up({PAGE: page(LEVER_FRAME + ASHBY_FRAME)})
    assert web.boards() == [ASHBY_API, LEVER_API]
    _, web, job = look_up({PAGE: page(LEVER_FRAME + ASHBY_FRAME + SMART_FRAME)})
    assert web.boards() == [] and "job board from the page not read" in log(job)


@pytest.mark.parametrize("labeled, new, read", [
    (("lever",), LEVER_FRAME, [LEVER_API]),                                     # the same board: nothing new
    (("lever",), ASHBY_FRAME, [LEVER_API, ASHBY_API]),
    (("lever",), ASHBY_FRAME + SMART_FRAME, [LEVER_API]),                       # one labeled, two new
    (("lever", "ashby"), SMART_FRAME, [LEVER_API, ASHBY_API]),                  # two labeled, one new
    (("lever", "ashby", "greenhouse"), "", []),                                 # as today
    (("lever", "ashby", "greenhouse"), SMART_FRAME, []),                        # as today, with a new lead
    (("lever",), WORKDAY_FRAME + ASHBY_FRAME, [LEVER_API]),
])
def test_a_labeled_lead_is_kept_whatever_new_ones_appear(labeled, new, read):
    links = "".join(LABELED[name] for name in labeled)
    for body in (links + new, new + links):
        _, web, _ = look_up({PAGE: page(body), GH_API: board()})
        assert web.boards() == read


@pytest.mark.parametrize("parts, read", [
    ((LABELED["lever"], ASHBY_FRAME), [LEVER_API, ASHBY_API]),
    ((LABELED["lever"], ASHBY_FRAME + SMART_FRAME), [LEVER_API]),
    ((LABELED["lever"] + LABELED["ashby"], SMART_FRAME), [LEVER_API, ASHBY_API]),
    ((LEVER_FRAME, ASHBY_FRAME), [ASHBY_API, LEVER_API]),
    ((LEVER_FRAME, ASHBY_FRAME + SMART_FRAME), []),
    ((LEVER_FRAME, LEVER_FRAME), [LEVER_API]),
])
def test_the_rule_holds_for_the_whole_job_in_either_page_order(parts, read):
    for first, second in permutations(parts):
        for one, two in permutations((PAGE, JOBS_PAGE)):
            _, web, _ = look_up({one: page(first), two: page(second)}, leads=[one, two])
            assert web.boards() == read


def test_a_board_of_the_same_name_in_two_regions_is_a_conflict():
    europe = f"<iframe src='https://boards.eu.greenhouse.io/embed/job_board?for={SLUG}'></iframe>"
    _, web, _ = look_up({PAGE: page(GH_FRAME + europe)})
    assert web.boards() == []
    _, web, _ = look_up({PAGE: page(LABELED["greenhouse"] + europe)})
    assert web.boards()[0] == GH_API and not any(".eu." in url for url in web.boards())


def test_labeled_leads_of_an_earlier_step_count_too():
    earlier = [dict(url=f"https://jobs.lever.co/{name}", provider="lever", tenant=name, region="", published_on="x",
                    pursued=True) for name in ("one", "two")]
    _, web, _ = look_up({PAGE: page(GH_SCRIPT)}, untrusted_ats_leads=earlier)
    assert web.boards() == []


def test_nothing_new_is_read_when_the_job_is_already_found():
    lever = [{"id": "0c1d2e3f-1111-2222-3333-444455556666", "text": TITLE, "categories": {"location": "Remote - US"},
              "hostedUrl": "https://jobs.lever.co/kv2people/0c1d2e3f-1111-2222-3333-444455556666"}]
    pages = {PAGE: page(LABELED["lever"] + GH_SCRIPT), LEVER_API: lever, lever[0]["hostedUrl"]: posting()}
    result, web, job = look_up(pages)
    assert result.status == MATCHED and web.boards() == [LEVER_API, lever[0]["hostedUrl"]]
    assert "job board from the page not read" in log(job)


# --- The same limits as every other lead ---------------------------------------------------------

def test_a_paused_job_site_is_not_asked():
    guard = RateLimitGuard(sleeper=lambda seconds: None)
    asked = httpx.Request("GET", "https://boards-api.greenhouse.io/v1/boards/other/jobs")
    guard.observe(httpx.Response(429, request=asked))
    guard.begin_job()                                           # the pause came from an earlier job
    result, web, job = look_up({PAGE: page(GH_SCRIPT)}, guard=guard)
    assert web.boards() == [] and result.status not in (VERIFIED, MATCHED)
    assert guard.needed() == ("boards-api.greenhouse.io",)      # as for a labeled lead
    assert "paused" in log(job)


def test_a_board_that_answers_too_many_requests_is_not_called_empty():
    asked = httpx.Request("GET", GH_API)
    guard = RateLimitGuard(sleeper=lambda seconds: None)
    with patch.object(Web, "__call__", lambda self, request: (self.requests.append(str(request.url)), httpx.Response(
            429 if str(request.url) == GH_API else 200, text=self.pages.get(str(request.url), ""), request=request,
            headers={"content-type": "text/html"}))[1]):
        _, web, job = look_up({PAGE: page(GH_SCRIPT), GH_API: ""}, guard=guard)
    assert web.boards() == [str(asked.url)] and "too many requests" in log(job)
    assert "no posting like this job" not in log(job)


def test_no_board_is_read_after_the_jobs_time_is_over():
    from src.enrichment import embedded_boards
    job = {"title": TITLE, "company_name": COMPANY}
    embedded_boards.record(job, [(page(GH_SCRIPT), PAGE)])
    web = Web({GH_API: board((111, TITLE))})
    with httpx.Client(transport=httpx.MockTransport(web)) as client:
        assert embedded_boards.candidates(job, client, deadline=0) == []
    assert web.requests == [] and "time" in log(job)


@pytest.mark.parametrize("body, requests", [
    ("<p>We are hiring.</p>", [PAGE]),
    ("<a href='/careers/teams'>Teams</a><script src='/app.js'></script>", [PAGE]),
    (LABELED["greenhouse"], [PAGE, GH_API, GH_POST % 111]),
    (LABELED["lever"] + LABELED["ashby"], [PAGE, LEVER_API, ASHBY_API]),
])
def test_pages_without_new_leads_send_the_same_requests_as_before(body, requests):
    _, web, job = look_up({PAGE: page(body)})
    assert web.requests == requests and "job board" not in log(job)


def test_the_companys_home_page_is_still_not_used_when_the_app_guessed_it():
    home = "https://www.quorvane.com/"
    _, web, _ = look_up({home: page(GH_SCRIPT, COMPANY)}, leads=[], home=[home])
    assert web.boards() == []


# --- The name in the registered domain -----------------------------------------------------------

@pytest.mark.parametrize("url, name", [
    ("https://www.quorvane.com/careers", "quorvane"), ("https://quorvane-group.com/", "quorvanegroup"),
    ("https://careers.quorvane.co.uk/", "quorvane"), ("https://quorvane.com.au/x", "quorvane"),
    ("https://a.b.quorvane.org/", "quorvane"), ("https://quorvane.health/", "quorvane"),
    ("https://quorvane.io/", "quorvane"), ("https://co.uk/", ""), ("https://www.co.uk/", ""),
    ("https://quorvane.wixsite.com/", ""), ("https://quorvane.github.io/", ""), ("https://sites.google.com/quorvane", ""),
    ("https://quorvane.edu.au/", ""), ("https://quorvane.k12.ca.us/", ""), ("https://quorvane.tokyo.jp/", ""),
    ("https://quorvane.zz/", ""), ("https://xn--quorvne-9wa.com/", ""), ("https://10.0.0.1/", ""),
    ("https://quorvane.us.com/", ""), ("https://quorvane/", ""), ("not a link", ""), ("", ""),
])
def test_the_name_in_the_registered_domain(url, name):
    from src.enrichment.embedded_boards import registered_name
    assert registered_name(url) == name
