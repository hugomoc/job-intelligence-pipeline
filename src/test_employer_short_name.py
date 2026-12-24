"""An employer site that shows a shorter name than the alert: harriscomputer.com calls itself "Harris"."""

import json
from pathlib import Path

import httpx
import pytest

from src import employer_ownership_registry as registry
from src.enrichment import employer_careers as careers
from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats import ATS_DISCOVERY_CACHE

PAGES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "employer_short_name"
HARRIS, L3HARRIS = "https://www.harriscomputer.com/", "https://www.l3harris.com/"
BOARD = "https://harriscomputer.wd3.myworkdayjobs.com/en-US/1"
LISTING = "https://harriscomputer.wd3.myworkdayjobs.com/wday/cxs/harriscomputer/1/jobs"
POSTING = BOARD + "/job/North-Carolina%2C-United-States/Data-Engineer_R0475576-1"
L3_POSTING = "https://careers.l3harris.com/en/job/melbourne/data-engineer/4832/900001"


def page(name):
    return (PAGES / name).read_text()


@pytest.fixture(autouse=True)
def fresh_caches():
    careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()


def harris_job(**fields):
    return dict(title="Data Engineer", company_name="Harris Computer", location="Remote", source="jobright",
                apply_url="https://jobright.ai/jobs/info/1", **fields)


def site(**changed):
    """The saved pages by address; the bare domain redirects to www, as the real site does."""
    return {
        "https://harriscomputer.com/": httpx.Response(301, headers={"location": HARRIS}),
        HARRIS: page("harris_home.html"), BOARD: page("workday_board.html"),
        LISTING: httpx.Response(200, json=json.loads(page("workday_jobs.json"))),
        POSTING: page("workday_posting.html"), **changed}


def client(pages, asked=None):
    def answer(request):
        if asked is not None:
            asked.append(str(request.url))
        found = pages.get(str(request.url))
        if isinstance(found, httpx.Response):
            return httpx.Response(found.status_code, headers=found.headers, content=found.content)
        return httpx.Response(404 if found is None else 200, text=found or "", headers={"content-type": "text/html"})
    return httpx.Client(transport=httpx.MockTransport(answer), follow_redirects=True)


def resolve(job, pages, monkeypatch, found_by_search=()):
    asked = []
    monkeypatch.setattr(resolver, "search_candidates", lambda *args, **kwargs: list(found_by_search))
    monkeypatch.setattr(resolver, "fetch_dynamic_job_description", lambda *args, **kwargs: None)
    with client(pages, asked) as opened:
        return resolver.resolve_official_job(job, opened), asked


def outcomes(job):
    return [(event.get("reason"), event.get("detail")) for event in job["employer_discovery_trace"] if event.get("reason")]


def reason(name, company, opened, *stated):
    """Why the opened page is rejected; it states its own full address unless told otherwise."""
    return careers.corporate_brand_failure_reason(
        '<script type="application/ld+json">'
        + json.dumps({"@type": "Organization", "name": name, "url": stated[0] if stated else opened})
        + "</script>", company, opened)


def test_the_harris_posting_is_found_on_the_employers_own_board(monkeypatch):
    job = harris_job()
    result, asked = resolve(job, site(), monkeypatch)
    assert ("corporate_brand_confirmed", None) in outcomes(job)
    assert (result.status, result.official_job_url) == ("FOUND_VERIFIED", POSTING)
    assert not any("jobright" in url for url in asked)


@pytest.mark.parametrize("name, company, url", [
    ("Harris", "Harris Computer", HARRIS),
    ("Harris", "Harris Computer, Inc.", "https://harriscomputer.com/"),
    ("Blue Ridge", "Blue Ridge Data Works", "https://www.blueridgedataworks.com/"),
])
def test_first_words_of_the_name_on_the_full_name_domain_are_accepted(name, company, url):
    assert reason(name, company, url) is None


@pytest.mark.parametrize("name, company, url", [
    ("L3Harris", "Harris Computer", L3HARRIS),                                    # another company, another domain
    ("L3Harris", "Harris Computer", HARRIS),                                      # not the first word
    ("L3Harris", "L3Harris Technologies", L3HARRIS),                              # the domain is not the full name
    ("Harris", "Harris Computer", "https://www.harris.com/"),                     # a short domain
    ("Harris", "Harris Computer", "https://www.harriscomputers.com/"),            # nearly the full name
    ("Harris", "Harris Computer", "https://harriscomputer.example-sites.com/"),   # a page on somebody else's domain
    ("Harris", "Harris Computer", "https://harris-computer.com/"),                # not joined together
    ("Computer", "Harris Computer", HARRIS),                                      # a later word
    ("Harr", "Harris Computer", HARRIS),                                          # part of a word
    ("Harris Software", "Harris Computer", HARRIS),                               # another second word
])
def test_every_other_name_or_domain_stays_rejected(name, company, url):
    assert reason(name, company, url) == "organization_name_mismatch"


def test_a_short_name_must_still_belong_to_the_opened_site():
    html = page("harris_home.html").replace(HARRIS, "https://www.harris-partner.com/")
    assert careers.corporate_brand_failure_reason(html, "Harris Computer", HARRIS) is not None


def test_another_organization_on_the_same_site_is_still_a_conflict():
    other = '<script type="application/ld+json">' + json.dumps(
        {"@type": "Organization", "name": "Alder & Flint", "url": HARRIS}) + "</script>"
    assert careers.corporate_brand_failure_reason(
        page("harris_home.html") + other, "Harris Computer", HARRIS) == "organization_conflict"


def test_l3harris_stays_rejected_from_its_site_to_its_posting(monkeypatch):
    """Search returned L3Harris pages for the Harris Computer alert."""
    from src.enrichment.ats.base import OfficialJobCandidate
    job = harris_job()
    found = [OfficialJobCandidate(url=L3_POSTING, label="Data Engineer", source="search")]
    job["public_search_trace"] = {"organic_results": [{"url": L3HARRIS}]}
    pages = site(**{HARRIS: None, L3HARRIS: page("l3harris_home.html"), L3_POSTING: page("l3harris_posting.html")})
    result, asked = resolve(job, pages, monkeypatch, found)
    assert L3HARRIS in asked and L3_POSTING in asked
    assert ("corporate_brand_unconfirmed", "organization_name_mismatch") in outcomes(job)
    assert result.status == "OFFICIAL_NOT_FOUND" and not result.official_job_url


@pytest.mark.parametrize("change", [
    ("Data Engineer", "Payroll Specialist"), ("N. Harris Computer Corporation - USA", "L3Harris Technologies"),
])
def test_a_posting_that_fails_the_existing_checks_is_not_accepted(monkeypatch, change):
    job = harris_job()
    result, asked = resolve(job, site(**{POSTING: page("workday_posting.html").replace(*change)}), monkeypatch)
    assert POSTING in asked and not result.official_job_url


def test_a_posting_in_another_place_is_not_accepted(monkeypatch):
    job = dict(harris_job(), location="San Diego, CA")
    posting = page("workday_posting.html").replace("This is a remote position in the United States.", "")
    result, asked = resolve(job, site(**{POSTING: posting}), monkeypatch)
    assert POSTING in asked and not result.official_job_url


def test_the_short_name_is_never_saved_as_another_name_of_the_employer():
    """As an alias, "Harris" would let a posting of any company called Harris pass for Harris Computer."""
    failure, evidence = careers.corporate_brand_evidence(page("harris_home.html"), "Harris Computer", HARRIS)
    assert failure is None and evidence["organization_aliases"] == []
    job = harris_job()
    with client(site()) as opened:
        assert careers.discover_employer_candidates(job, opened)
    admissions = [admission for key in job["employer_registry_observations"]
                  for admission in registry.observation(key)["admissions"]]
    assert admissions and not any(admission["organization_aliases"] for admission in admissions)


def test_a_full_name_keeps_the_aliases_it_had():
    html = page("harris_home.html").replace('"name": "Harris"', '"name": "Harris Computer", "alternateName": "Harris"')
    failure, evidence = careers.corporate_brand_evidence(html, "Harris Computer", HARRIS)
    assert failure is None and "harris" in {alias["key"] for alias in evidence["organization_aliases"]}


@pytest.mark.parametrize("address, failure", [
    ("/", None),
    ("/about", None),
    (HARRIS, None),
    ("//other.com", "organization_host_mismatch"),
    ("//www.harriscomputer.com/", "organization_host_mismatch"),    # "//" never counts, whatever host follows
    ("/\\other.com", "organization_host_mismatch"),                 # browsers read this as "//other.com"
    ("https://other.com/", "organization_host_mismatch"),
    ("www.other.com", "organization_host_mismatch"),                # a host without its scheme is not a path
    ("", "organization_host_mismatch"),
    (None, "organization_host_mismatch"),
])
@pytest.mark.parametrize("name", ["Harris", "Harris Computer"])
def test_the_address_a_site_states_is_read_from_the_opened_page(name, address, failure):
    assert reason(name, "Harris Computer", HARRIS, address) == failure


@pytest.mark.parametrize("address", ["/", "/about", "//other.com", ""])
def test_l3harris_stays_rejected_whatever_address_it_states(address):
    assert reason("L3Harris", "Harris Computer", L3HARRIS, address) == "organization_name_mismatch"
    assert reason("L3Harris", "Harris Computer", HARRIS, address) == "organization_name_mismatch"
    assert reason("L3Harris", "L3Harris Technologies", L3HARRIS, address) == "organization_name_mismatch"


def test_another_organization_stating_a_path_is_a_conflict():
    other = '<script type="application/ld+json">' + json.dumps(
        {"@type": "Organization", "name": "Alder & Flint", "url": "/"}) + "</script>"
    assert careers.corporate_brand_failure_reason(
        page("harris_home.html") + other, "Harris Computer", HARRIS) == "organization_conflict"


# The employer's own careers page links to its job board.

CAREERS = HARRIS + "careers"
VIA = "https://boards.greenhouse.io/via"


def real_site(**changed):
    """The real home and careers pages, cut down. Workday refused to be read, so its pages are made up."""
    return site(**{HARRIS: page("harris_home_real.html"), CAREERS: page("harris_careers_real.html"), **changed})


def linking(board, words="See our open roles"):
    return f'<title>Careers</title><a href="{HARRIS}">Home</a><a href="{board}">{words}</a>'


def greenhouse(*postings):
    return "<title>Open positions</title>" + "".join(f'<a href="{url}">Data Engineer</a>' for url in postings)


def discover(pages, job=None):
    job, asked = job or harris_job(), []
    with client(pages, asked) as opened:
        found = careers.discover_employer_candidates(job, opened)
    return [candidate.url for candidate in found], asked, job


def test_the_real_careers_page_leads_to_the_employers_board(monkeypatch):
    result, asked = resolve(harris_job(), real_site(), monkeypatch)
    assert BOARD in asked
    assert (result.status, result.official_job_url) == ("FOUND_VERIFIED", POSTING)


@pytest.mark.parametrize("words, followed", [
    ("See our open roles", True), ("OPEN ROLES", True), ("See Our Job Listings", True), ("job listings", True),
    ("Reopen roles", False), ("Open rolesheet", False), ("Our job listing service", False), ("Our roles", False),
])
def test_open_roles_and_job_listings_are_followed_as_whole_phrases(words, followed):
    found, asked, _ = discover(real_site(**{CAREERS: linking(BOARD, words)}))
    assert (BOARD in asked, found) == ((True, [POSTING]) if followed else (False, []))


def test_the_same_tenant_is_accepted_and_another_on_the_same_host_is_not():
    own, other = VIA + "/jobs/4000001", VIA + "99/jobs/4000002"
    found, _, _ = discover(real_site(**{CAREERS: linking(VIA), VIA: greenhouse(own, other)}))
    assert found == [own]


def test_a_link_that_ends_at_another_tenant_is_not_accepted():
    other = VIA + "99"
    found, asked, job = discover(real_site(**{
        CAREERS: linking(VIA), VIA: httpx.Response(302, headers={"location": other}),
        other: greenhouse(other + "/jobs/4000002")}))
    assert other in asked and found == []
    assert ("careers_employer_relationship_unconfirmed", None) in outcomes(job)


def test_another_site_of_the_same_workday_host_is_not_accepted():
    other = BOARD[:-1] + "Other"
    found, asked, _ = discover(real_site(**{
        BOARD: httpx.Response(302, headers={"location": other}), other: page("workday_board.html"),
        LISTING.replace("/1/", "/Other/"): site()[LISTING]}))
    assert other in asked and found == []
    posting = other + "/job/Remote/Data-Engineer_R0999999"
    found, _, _ = discover(real_site(**{BOARD: greenhouse(POSTING, posting)}))
    assert found == [POSTING]


@pytest.mark.parametrize("board", [
    "https://boards.greenhouse.io/embed/job_board?for=via",         # the address path does not name the tenant
    "https://wd5.myworkdaysite.com/en-US/recruiting/via/Careers",   # one host for many companies
    "https://jobs.example-board.com/via",                           # not a known job board
    "https://harriscomputer.wd3.myworkdayjobs.com/en-US",           # no site named
])
def test_a_board_whose_owner_the_address_does_not_show_is_not_accepted(board):
    found, _, _ = discover(real_site(**{CAREERS: linking(board), board: greenhouse(board + "/jobs/4000001")}))
    assert found == []


@pytest.mark.parametrize("path", ["blog/careers-at-via", "news/jobs", "partners/careers", "customers/via-jobs",
                                  "partner-careers", "press/careers"])
def test_a_board_linked_only_from_another_kind_of_page_does_not_count(path):
    """The home page's only careers link leads to a blog, news, partner or customer page."""
    home = page("harris_home.html").replace(BOARD, HARRIS + path)
    found, asked, job = discover(site(**{
        HARRIS: home, HARRIS + path: linking(VIA), VIA: greenhouse(VIA + "/jobs/4000001")}))
    assert VIA in asked and found == []
    assert ("careers_employer_relationship_unconfirmed", None) in outcomes(job)


def test_a_board_linked_from_a_page_after_the_careers_page_does_not_count():
    blog = HARRIS + "blog"
    found, asked, _ = discover(real_site(**{
        CAREERS: linking(blog, "Job openings on our blog"), blog: linking(VIA),
        VIA: greenhouse(VIA + "/jobs/4000001")}))
    assert blog in asked and found == []


def test_an_unconfirmed_site_cannot_vouch_for_a_board():
    """The site belongs to another company, so its board is never opened."""
    home = page("harris_home_real.html").replace('"name": "Harris"', '"name": "L3Harris"')
    found, asked, job = discover(real_site(**{HARRIS: home}))
    assert ("corporate_brand_unconfirmed", "organization_name_mismatch") in outcomes(job)
    assert found == [] and CAREERS not in asked and BOARD not in asked


@pytest.mark.parametrize("change", [
    ("Data Engineer", "Payroll Specialist"), ("N. Harris Computer Corporation - USA", "L3Harris Technologies"),
])
def test_a_posting_on_the_linked_board_still_passes_the_existing_checks(monkeypatch, change):
    pages = real_site(**{POSTING: page("workday_posting.html").replace(*change)})
    result, asked = resolve(harris_job(), pages, monkeypatch)
    assert POSTING in asked and not result.official_job_url


def test_a_posting_in_another_place_on_the_linked_board_is_not_accepted(monkeypatch):
    posting = page("workday_posting.html").replace("This is a remote position in the United States.", "")
    result, asked = resolve(dict(harris_job(), location="San Diego, CA"), real_site(**{POSTING: posting}), monkeypatch)
    assert POSTING in asked and not result.official_job_url
