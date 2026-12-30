"""J-22, part 3: the careers page of the company website that JobRight names leads to its job site.

User approval, December 30, 2026, with the part of J-09 that it needs. Invented companies, sites and
boards on a synthetic web; nothing here contacts a live site. A job site found this way is only a
lead: its posting passes the usual checks, and it is matched at most, never verified.
"""
import httpx
import pytest

from src.test_named_company_website import (
    ALERT, CLOSED, assert_jobright, assert_matched, go, jobright,
)
from src.test_p16_independent_budgets import attempt
from src.test_r01_employer_first_recovery import FULL_JD, World, alert_job, page, recovery, run

TITLE = "Data Engineer"
COMPANY = "Northfield Senate Credit Union"          # its site and its board cannot be guessed from the name
SITE = "https://www.nsfcu.org/"
CAREERS = "https://www.nsfcu.org/about-us/careers.html"
BOARD = "https://job-boards.greenhouse.io/nsfcujobs"
API = "https://boards-api.greenhouse.io/v1/boards/nsfcujobs/jobs?content=true"
POST = "https://job-boards.greenhouse.io/nsfcujobs/jobs/917913"
UNKNOWN_SITE = "https://nsfcu.unknownats.example/"
ONSITE = FULL_JD.replace("remote work within the United States, ", "")


def home(links=f"<a href='{CAREERS}'>Careers</a>", company=COMPANY):
    return f"<title>{company}</title><h1>Welcome to {company}</h1>{links}"


def careers(links=f"<a href='{BOARD}'>See open jobs</a>", company=COMPANY):
    return f"<title>Careers | {company}</title><h1>Careers</h1><p>Work at {company}.</p>{links}"


def board(posting=None, *, tenant="nsfcujobs", titles=(TITLE,), **changes):
    fields = {**dict(title=TITLE, company=COMPANY, location="Remote, US"), **changes}
    api = f"https://boards-api.greenhouse.io/v1/boards/{tenant}/jobs?content=true"
    post = f"https://job-boards.greenhouse.io/{tenant}/jobs/"
    jobs = [{"id": 917913 + n, "title": title, "absolute_url": f"{post}{917913 + n}", "location": {"name": "Remote, US"}}
            for n, title in enumerate(titles)]
    return {api: {"jobs": jobs}, **{f"{post}{917913 + n}": posting or page(**{**fields, "title": title})
                                    for n, title in enumerate(titles)}}


def look(monkeypatch, pages, *, website=SITE, hits=(), **fields):
    return go(monkeypatch, pages, hits, website=website, **{**dict(title=TITLE, company=COMPANY), **fields})


def requests_to(found, host):
    return [url for _, _, url in found.world.trace if httpx.URL(url).host == host]


def test_a_careers_page_that_links_to_a_known_job_site(monkeypatch):
    found = look(monkeypatch, {SITE: home(), CAREERS: careers(), **board()})
    assert_matched(found, POST)
    assert found.asked(SITE) == found.asked(CAREERS) == found.asked(API) == found.asked(POST) == 1
    order = [url for _, _, url in found.world.trace]
    assert order.index(ALERT) < order.index(SITE) < order.index(CAREERS) < order.index(API) < order.index(POST)


def test_without_the_website_the_job_site_is_not_found(monkeypatch):
    found = look(monkeypatch, {SITE: home(), CAREERS: careers(), **board()}, website=None)
    assert_jobright(found)
    assert not requests_to(found, "www.nsfcu.org")


@pytest.mark.parametrize("links", [
    f"<iframe src='https://boards.greenhouse.io/embed/job_board?for=nsfcujobs'></iframe>",
    f"<div id='grnhse_app'></div><script src='https://boards.greenhouse.io/embed/job_board/js?for=nsfcujobs'></script>",
    f"<a href='{BOARD}'>Click here</a>"])
def test_a_board_inside_the_careers_page_or_a_link_with_other_words(monkeypatch, links):
    """The part of J-09 that is needed here. No script or frame is run or requested."""
    found = look(monkeypatch, {SITE: home(), CAREERS: careers(links), **board()})
    assert_matched(found, POST)
    assert not [url for _, _, url in found.world.trace if "/embed/" in url]


def test_a_workday_link_is_recorded_and_not_read(monkeypatch):
    """The limit of J-09 stays: those sites answered "too many requests"."""
    link = "https://nsfcu.wd1.myworkdayjobs.com/en-US/NSFCU_Careers"
    found = look(monkeypatch, {SITE: home(), CAREERS: careers(f"<a href='{link}'>Search our open jobs</a>")})
    assert_jobright(found)
    assert found.asked(CAREERS) == 1 and not requests_to(found, "nsfcu.wd1.myworkdayjobs.com")


def test_the_careers_page_that_the_search_had_opened_is_not_asked_again(monkeypatch):
    found = look(monkeypatch, {CAREERS: careers(), **board()}, hits=[CAREERS])      # the home page does not answer
    assert_matched(found, POST)
    assert found.asked(CAREERS) == 1


def test_the_website_can_be_the_careers_page_itself(monkeypatch):
    assert_matched(look(monkeypatch, {CAREERS: careers(), **board()}, website=CAREERS), POST)


def test_a_careers_page_that_links_to_another_companys_job_site(monkeypatch):
    other = board(tenant="otherbank", company="Other Bank")
    link = "<a href='https://job-boards.greenhouse.io/otherbank'>Jobs at our partner</a>"
    found = look(monkeypatch, {SITE: home(), CAREERS: careers(link), **other})
    assert found.asked("https://job-boards.greenhouse.io/otherbank/jobs/917913") == 1       # read, and not this company's
    assert_jobright(found)


def test_a_website_of_another_company_is_not_followed(monkeypatch):
    """A wrong website in JobRight's data: its pages are another company's, even if they mention this one."""
    links = f"<p>Our partner: {COMPANY}.</p><a href='{BOARD}'>See open jobs</a>"
    found = look(monkeypatch, {SITE: home(company="Other Bank"), CAREERS: careers(links, company="Other Bank"), **board()})
    assert_jobright(found)
    assert found.asked(CAREERS) == 1 and found.asked(API) == 0


@pytest.mark.parametrize("links", ["", "<a href='/about-us/benefits.html'>Benefits</a>",
                                   f"<a href='{UNKNOWN_SITE}'>Current openings</a>"])
def test_a_careers_page_without_a_link_to_a_known_job_site(monkeypatch, links):
    found = look(monkeypatch, {SITE: home(), CAREERS: careers(links), UNKNOWN_SITE: page(title=TITLE, company=COMPANY)})
    assert_jobright(found)
    assert found.asked(CAREERS) == 1 and found.asked(UNKNOWN_SITE) == 0        # a job site the app cannot read is not opened


@pytest.mark.parametrize("changes", [
    dict(titles=("Senior Accountant",)), dict(company="Other Bank"),
    dict(posting=f"<h1>{TITLE}</h1>{CLOSED}" + page(title=TITLE, company=COMPANY, location="Remote, US")),
    dict(titles=(TITLE, TITLE))])                           # the last: two equal openings, none is chosen
def test_the_title_company_and_closed_checks(monkeypatch, changes):
    assert_jobright(look(monkeypatch, {SITE: home(), CAREERS: careers(), **board(**changes)}))


@pytest.mark.parametrize("place, matched", [("Boston, MA", True), ("Denver, CO", False)])
def test_the_place_check(monkeypatch, place, matched):
    text = "The work is done on-site only. " + ONSITE
    found = look(monkeypatch, {SITE: home(), CAREERS: careers(), **board(location=place, description=text)},
                 location="Boston, MA", alert=jobright(SITE, title=TITLE, company=COMPANY, place="Boston, MA", text=ONSITE))
    assert_matched(found, POST) if matched else assert_jobright(found)


def test_several_job_sites_say_nothing_about_the_company(monkeypatch):
    links = "".join(f"<a href='https://job-boards.greenhouse.io/{name}'>Jobs</a>" for name in ("nsfcujobs", "bankb", "bankc"))
    found = look(monkeypatch, {SITE: home(), CAREERS: careers(links), **board()})
    assert_jobright(found)
    assert found.asked(API) == 0


def test_the_website_is_never_left_and_few_pages_are_read(monkeypatch):
    many = "".join(f"<a href='/careers/{n}.html'>Careers {n}</a>" for n in range(12))
    pages = {SITE: home(many), **{f"{SITE}careers/{n}.html": careers(many) for n in range(12)}}
    found = look(monkeypatch, pages)
    assert_jobright(found)
    assert 1 < len(requests_to(found, "www.nsfcu.org")) <= 3
    moved = look(monkeypatch, {SITE: httpx.Response(302, headers={"location": "https://www.other-bank.example/"}),
                               "https://www.other-bank.example/": careers(), **board()})
    assert_jobright(moved)
    assert not requests_to(moved, "www.other-bank.example")


@pytest.mark.parametrize("status", [401, 403, 429])
def test_a_site_that_refuses_is_not_asked_another_way(monkeypatch, status):
    found = look(monkeypatch, {SITE: httpx.Response(status), CAREERS: careers(), **board()})
    assert_jobright(found)
    assert requests_to(found, "www.nsfcu.org") == [SITE]


def test_a_closed_alert_is_not_looked_up(monkeypatch):
    world = World({ALERT: jobright(SITE, title=TITLE, company=COMPANY, extra=CLOSED), SITE: home(), CAREERS: careers(),
                   **board()}, alert_hosts=("jobright.ai",))
    with recovery(monkeypatch, [alert_job(ALERT, source="jobright", title=TITLE, company=COMPANY, location="Remote")]):
        run(world)
        assert attempt("job1")["official_url_status"] == "OFFICIAL_NOT_FOUND"
    assert world.urls("alert") == [ALERT] and not [url for _, _, url in world.trace if "nsfcu.org" in url]


def test_a_staffing_agency_is_not_looked_up(monkeypatch):
    found = look(monkeypatch, {SITE: home(company="Insight Global"), CAREERS: careers(company="Insight Global"),
                               **board(company="Insight Global")}, company="Insight Global")
    assert_jobright(found)
    assert not requests_to(found, "www.nsfcu.org")


def test_a_link_found_this_way_is_never_verified(monkeypatch):
    """Whatever else is known about the job site, JobRight's data led here: matched at most, no ownership claim."""
    from datetime import datetime, timezone
    from src.enrichment import named_careers_page, official_job_resolver as resolver
    from src.enrichment.job_description import extract_job_description_from_html
    read = extract_job_description_from_html(requested_url=POST, final_url=POST, http_status=200,
                                             html_text=page(title=TITLE, company=COMPANY, location="Remote, US"))
    verified = resolver.OfficialJobResolutionResult(
        status=resolver.OFFICIAL_FOUND_VERIFIED, official_job_url=POST, official_url_source="employer",
        official_url_resolved_at=datetime.now(timezone.utc), official_url_confidence=1.0,
        official_url_validation_reason="same posting", resolved_title=TITLE, resolved_company=COMPANY,
        resolved_location="Remote, US", description_result=read, employer_provenance={"careers_url": BOARD},
        ownership_attestation="registry", ownership_record_key="x")
    monkeypatch.setattr(resolver, "resolve_from_candidates", lambda **_: verified)
    pages = {SITE: home(), CAREERS: careers(), **board()}

    def answer(request):
        found = pages.get(str(request.url))
        return httpx.Response(404 if found is None else 200, request=request,
                              **({"json": found} if isinstance(found, dict) else {"text": found or ""}))
    job = dict(record_key="job1", title=TITLE, company_name=COMPANY, location="Remote", apply_url=ALERT, source="jobright")
    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        found = named_careers_page.matched_posting(job, client, SITE, deadline=None)
    assert found.status == "MATCHED_UNVERIFIED" and found.official_job_url is None
    assert (found.employer_provenance, found.ownership_attestation, found.ownership_record_key) == (None, None, None)


def test_a_refused_posting_is_not_requested_again_as_a_careers_page(monkeypatch):
    """The site carries this company's name, so the search result is opened as a posting, not as a lead."""
    company, refused = "Nsfcu Credit Union", SITE + "careers/data-engineer"
    body = f"<h1>{TITLE}</h1>{CLOSED}" + page(title=TITLE, company=company, location="Remote, US")
    found = look(monkeypatch, {SITE: home(company=company), refused: body}, hits=[refused], company=company)
    assert_jobright(found)
    assert found.asked(refused) == 1
