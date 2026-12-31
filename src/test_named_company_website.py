"""J-22: the card opens the employer's posting when JobRight's page names the company's website.

User approval, December 30, 2026. The companies, sites and pages are invented, in the shape of the
December 30 run. The real planner, batch, resolver, save and card run against a scratch database and
a synthetic web; nothing here contacts a live site. A posting found this way is matched, never
verified, and JobRight stays the original alert.
"""
import json

import pytest

from src.test_p16_independent_budgets import attempt, loaded
from src.test_r01_employer_first_recovery import FULL_JD, World, alert_job, page, recovery, run, snapshot_card, stored
from src.test_streamlit_labels import compact_card_app
from src.ui.job_links import select_job_open_target

ALERT = "https://jobright.ai/jobs/info/6a00ee"
TITLE = "Reporting Developer II - PR - (Multiple Openings)"
COMPANY = "Brightwater Medicine"
CAREERS = "https://careers.brightwater.northfield.edu"
POST = "https://jobs.brightwater.northfield.edu/NY/job/New-York-Reporting-Developer-II-NY-10022/1404594900/"
SECOND = "https://jobs.brightwater.northfield.edu/NY/job/New-York-Reporting-Developer-II-NY-10022/1404594999/"
REMOTE = "New York, NY. Remote work acceptable, may commute from any location in the U.S. "
ABOUT = "Brightwater Medicine cares for patients every day. "
MATCHED, VERIFIED = "MATCHED_UNVERIFIED", "FOUND_VERIFIED"
CLOSED = "<p>Sorry, this job is no longer accepting applications.</p>"
OPEN_MATCHED = "Open matched posting (not verified)"


def jobright(website=CAREERS, *, title=TITLE, company=COMPANY, text=FULL_JD, extra="", req=None, place=None):
    """JobRight's own page: its JobPosting data names the company's website in ``sameAs``."""
    organization = {"@type": "Organization", "name": company}
    if website is not None:
        organization["sameAs"] = website
    node = {"@context": "https://schema.org", "@type": "JobPosting", "title": f"[Remote] {title}", "description": text,
            "hiringOrganization": organization, "jobLocationType": "TELECOMMUTE",
            "jobLocation": {"@type": "Place", "address": {"addressLocality": "United States", "addressCountry": "US"}},
            "applicantLocationRequirements": {"@type": "Country", "name": "USA"}}
    if place:
        del node["jobLocationType"], node["applicantLocationRequirements"]
        node.update(title=title, jobLocation={"@type": "Place", "address": {"addressLocality": place}})
    if req:
        node["identifier"] = {"@type": "PropertyValue", "value": req}
    return f"<title>{title}</title><script type='application/ld+json'>{json.dumps(node)}</script>{extra}"


def posting(heading=TITLE, text=REMOTE + ABOUT + FULL_JD * 2, notice=""):
    """A posting on the employer's own site, without structured data."""
    return (f"<title>{heading} Job Details</title><h1>{heading}</h1>{notice}"
            f"<div class='job-description'>{text}</div>")


class Result:
    def __init__(self, world):
        self.world, self.row, self.attempt = world, loaded("job1"), attempt("job1")
        self.state, self.card = stored(), snapshot_card("job1")
        self.target = select_job_open_target(self.card)

    def asked(self, url):
        return [sent for _, _, sent in self.world.trace].count(url)


def go(monkeypatch, pages, hits=(), *, website=CAREERS, alert=None, **fields):
    fields = {**dict(source="jobright", title=TITLE, company=COMPANY, location="Remote"), **fields}
    world = World({ALERT: alert or jobright(website, title=fields["title"], company=fields["company"]), **pages},
                  hits=hits, alert_hosts=("jobright.ai",))
    with recovery(monkeypatch, [alert_job(ALERT, **fields)]):
        run(world)
        return Result(world)


def assert_matched(found, url):
    """The card opens this posting as matched, not verified; JobRight stays the original alert."""
    assert found.attempt["official_url_status"] == MATCHED and not found.attempt["official_job_url"]
    assert found.row["resolved_candidate_url"] == url and not found.row["verified_posting_key"]
    assert (found.target.label, found.target.url) == (OPEN_MATCHED, url)
    assert found.card["apply_url"] == ALERT and found.card["source"] == "jobright"
    assert found.state == "FULL_JD"


def assert_jobright(found):
    """Nothing was proven: the card opens JobRight, and its text is kept."""
    assert found.attempt["official_url_status"] not in (MATCHED, VERIFIED) and not found.attempt["official_job_url"]
    assert found.target.url == ALERT and found.target.label == "Open original source listing — unverified"
    assert found.state == "FULL_JD"


# --- Part 1: a posting that was already read, on the website that JobRight names ---------

def test_the_right_posting_on_a_sister_address_of_the_named_website(monkeypatch):
    found = go(monkeypatch, {POST: posting()}, [POST])
    assert_matched(found, POST)
    app = compact_card_app(**{name: found.card.get(name) for name in (
        "source", "apply_url", "official_job_url", "official_url_status", "resolved_candidate_url", "enrichment_status",
        "identity_confidence", "description_source", "company_name", "title", "location")})
    assert not app.exception and (OPEN_MATCHED, POST) in [
        (item.proto.label, item.proto.url) for item in app.get("link_button")]
    assert found.asked(POST) == 1 and found.asked(ALERT) == 1                    # read once, checked again from memory
    assert not any("careers.brightwater" in url for _, _, url in found.world.trace)     # no request to the website
    assert found.row["description_source"] == "matched_unverified_ats"


def test_without_the_website_the_posting_is_still_not_used(monkeypatch):
    assert_jobright(go(monkeypatch, {POST: posting()}, [POST], website=None))


def test_only_jobright_pages_name_the_website(monkeypatch):
    from src.enrichment.job_description import extract_job_description_from_html
    for url, expected in ((ALERT, (CAREERS,)), ("https://alerts.jobfeed-one.test/view/1", ()), (POST, ())):
        read = extract_job_description_from_html(requested_url=url, final_url=url, http_status=200, html_text=jobright())
        assert read.named_company_websites == expected and read.resolved_employer_website is None


@pytest.mark.parametrize("website, post, company", [
    (CAREERS, "https://jobs.brightwatermedicine.northfield.edu/NY/job/Reporting-Developer-II/1404594900/", COMPANY),
    ("https://www.northfield.edu", POST, COMPANY),            # a university's own site is not each of its schools
    ("https://www.brightwater-group.com", "https://jobs.brightwater.com/job/x/reporting-developer-ii/9001", COMPANY)])
def test_a_different_company_on_a_similar_address(monkeypatch, website, post, company):
    """The page does not say whose it is by its address: a similar one proves nothing."""
    assert_jobright(go(monkeypatch, {post: posting()}, [post], website=website, company=company))


@pytest.mark.parametrize("text, data", [
    (REMOTE + "Brightwater Logistics moves freight every day. " + FULL_JD * 2, ""),     # names another company in its text
    (REMOTE + FULL_JD * 2, ""),                                                         # names no company at all
    (REMOTE + ABOUT + FULL_JD * 2, "Brightwater Logistics")])                           # states another company in its data
def test_a_wrong_website_in_jobrights_data(monkeypatch, text, data):
    """The posting has the same title on the website that JobRight names, but it is not this company's."""
    wrong = "https://jobs.brightwater-logistics.com/job/new-york/reporting-developer-ii/9001"
    body = posting(text=text) if not data else page(title=TITLE, company=data, location="Remote, US", description=text)
    assert_jobright(go(monkeypatch, {wrong: body}, [wrong], website="https://www.brightwater-logistics.com"))


@pytest.mark.parametrize("website", [
    "https://boards.greenhouse.io/brightwater", "https://brightwater.wd1.myworkdayjobs.com/careers",
    "https://www.linkedin.com/company/brightwater", "https://www.facebook.com/brightwater", "https://bit.ly/3xYz",
    "https://brightwater.atsondemand.com", "https://jobs.gusto.com/boards/brightwater-1", "https://www.indeed.com/cmp/x",
    "https://sites.google.com/view/brightwater", "https://jobright.ai/company/brightwater", "http://10.0.0.1/",
    "https://edu/", "https://co.uk", "https://user:secret@careers.brightwater.northfield.edu", "not a website", "", 7,
    [CAREERS, "https://www.brightwater-logistics.com"]])     # two different companies: none is chosen
def test_a_job_board_or_another_unusable_address_given_as_the_website(monkeypatch, website):
    assert_jobright(go(monkeypatch, {POST: posting()}, [POST], website=website))


def test_a_job_board_beside_the_real_website_is_ignored(monkeypatch):
    website = ["https://www.linkedin.com/company/brightwater", CAREERS, "http://www.brightwater.northfield.edu/about"]
    assert_matched(go(monkeypatch, {POST: posting()}, [POST], website=website), POST)


def test_a_closed_posting(monkeypatch):
    found = go(monkeypatch, {POST: posting(notice=CLOSED)}, [POST])
    assert found.asked(POST) == 1
    assert_jobright(found)


def test_a_posting_that_jobright_calls_closed_is_not_looked_at_again(monkeypatch):
    world = World({ALERT: jobright(extra=CLOSED), POST: posting()}, hits=[POST], alert_hosts=("jobright.ai",))
    with recovery(monkeypatch, [alert_job(ALERT, source="jobright", title=TITLE, company=COMPANY, location="Remote")]):
        run(world)
        assert attempt("job1")["official_url_status"] == "OFFICIAL_NOT_FOUND" and world.urls("alert") == [ALERT]


def test_jobrights_longer_text_stays_and_the_card_opens_the_posting(monkeypatch):
    found = go(monkeypatch, {POST: posting(text=REMOTE + ABOUT + FULL_JD)}, [POST],
               alert=jobright(text="About the team. " + FULL_JD * 3))
    assert_matched(found, POST)
    assert found.row["description_source"] != "matched_unverified_ats"       # each text keeps its own source


def test_another_opening_with_the_same_title(monkeypatch):
    """Two open postings pass every check: neither is chosen."""
    assert_jobright(go(monkeypatch, {POST: posting(), SECOND: posting(text=REMOTE + ABOUT + "Second team. " + FULL_JD * 2)},
                       [POST, SECOND]))


def test_the_place_decides_between_two_openings_with_the_same_title(monkeypatch):
    abroad = "This role is based in Canada. " + ABOUT + FULL_JD.replace("within the United States", "") * 2
    assert_matched(go(monkeypatch, {POST: posting(), SECOND: posting(text=abroad)}, [POST, SECOND]), POST)


@pytest.mark.parametrize("changes", [
    dict(heading="Reporting Developer III - PR - (Multiple Openings)"),                              # another title
    dict(text="The work is done on-site only in New York. " + ABOUT + FULL_JD * 2)])                 # another place
def test_the_title_and_place_checks_stay_the_same(monkeypatch, changes):
    assert_jobright(go(monkeypatch, {POST: posting(**changes)}, [POST]))


LEAD = "https://careers.brightwater.northfield.edu/corporate-careers/jr-46575/reporting-developer-ii/"


def test_a_posting_that_the_search_opened_only_as_a_lead(monkeypatch):
    """Its address has no known posting path, so it was read as a lead to the company and dropped."""
    found = go(monkeypatch, {LEAD: posting("Reporting Developer II")}, [LEAD], title="Reporting Developer II")
    assert_matched(found, LEAD)
    assert found.asked(LEAD) == 1


def test_such_a_lead_passes_the_same_checks(monkeypatch):
    title = "Reporting Developer II"
    for body in (posting("Another Job"), posting(title, notice=CLOSED), posting(title, REMOTE + FULL_JD * 2)):
        found = go(monkeypatch, {LEAD: body}, [LEAD], title=title)
        assert found.asked(LEAD) == 1
        assert_jobright(found)


@pytest.mark.parametrize("canonical, same", [
    (POST, True), (POST.replace("II-NY", "II-(Open)-NY"), False), (SECOND, False),
    ("https://jobs.brightwater.northfield.edu/", False)])
def test_the_pages_own_address_must_be_this_posting(monkeypatch, canonical, same):
    body = f"<link rel='canonical' href='{canonical}'>" + posting()
    found = go(monkeypatch, {POST: body}, [POST])
    assert_matched(found, POST) if same else assert_jobright(found)


def test_brackets_in_the_address_are_the_same_written_either_way(monkeypatch):
    plain, coded = POST.replace("II-NY", "II-(Open)-NY"), POST.replace("II-NY", "II-%28Open%29-NY")
    found = go(monkeypatch, {coded: f"<link rel='canonical' href='{plain}'>" + posting()}, [coded])
    assert found.attempt["official_url_status"] == MATCHED and "1404594900" in found.target.url


@pytest.mark.parametrize("stated, same", [("R-5512", True), ("R-7734", False)])
def test_another_requisition(monkeypatch, stated, same):
    text = REMOTE + ABOUT + FULL_JD * 2
    found = go(monkeypatch, {POST: page(title=TITLE, company=COMPANY, location="Remote, US", description=text, req=stated)},
               [POST], alert=jobright(req="R-5512"))
    assert_matched(found, POST) if same else assert_jobright(found)


def test_a_list_of_jobs_on_the_website_is_never_the_posting(monkeypatch):
    for url in ("https://jobs.brightwater.northfield.edu/careers/reporting-developer-jobs-2",
                "https://jobs.brightwater.northfield.edu/jobs/results?page=2"):
        assert_jobright(go(monkeypatch, {url: posting()}, [url]))


def test_the_save_guard_checks_the_website_again(monkeypatch):
    """A claim alone is never saved: the save repeats every check on the fetched page itself."""
    from dataclasses import replace
    from src import enrich_jobs
    from src.enrichment import company_pages, named_website
    from src.enrichment.job_description import extract_job_description_from_html
    job = dict(record_key="job1", title=TITLE, company_name=COMPANY, location="Remote", apply_url=ALERT, source="jobright")
    read = extract_job_description_from_html(requested_url=POST, final_url=POST, http_status=200, html_text=posting())
    company_pages.keep(job, read)
    found = named_website.matched_posting(job, CAREERS)
    assert found.status == "MATCHED_UNVERIFIED" or found.status.endswith("MATCHED_UNVERIFIED")
    assert found.employer_provenance is None and found.ownership_attestation is None and found.official_job_url is None
    save = enrich_jobs._validate_matched_posting_for_save
    assert save(job, found.description_result, found.identity_validation, found).accepted
    for wrong in (replace(found, named_website=None), replace(found, named_website="https://www.brightwater-logistics.com"),
                  replace(found, official_job_url=POST),
                  replace(found, description_result=replace(found.description_result, page_state="CLOSED"))):
        with pytest.raises(ValueError):
            save(job, wrong.description_result, wrong.identity_validation, wrong)


@pytest.mark.parametrize("address, expected", [
    ("careers/jr-46575/data-engineer/", True), ("en/jobs/10547167/data-engineer", True), ("jobs/917913", True),
    ("careers/jr-46575/accountant", False), ("careers/data-engineer", False), ("careers/2025/data-engineer", False),
    ("search/12345/data-engineer", False), ("careers/12345/data-engineer-jobs", False), ("news/12345/data-engineer", False)])
def test_the_address_names_one_exact_posting(address, expected):
    from src.enrichment.named_website import _one_posting
    assert _one_posting(dict(title="Data Engineer", company_name=COMPANY), "https://www.acme.com/" + address) is expected


@pytest.mark.parametrize("url, site", [
    ("https://careers.weill.northfield.edu", "weill.northfield.edu"), ("https://jobs.weill.northfield.edu/x/1", "weill.northfield.edu"),
    ("https://weill.northfield.edu/careers", "weill.northfield.edu"), ("https://www.northfield.edu", "northfield.edu"),
    ("https://www.acme.com", "acme.com"), ("http://acme.com/", "acme.com"), ("www.acme.com", "acme.com"),
    ("https://us-careers.acme.co.uk/en", "acme.co.uk"), ("https://careers.co.uk", "careers.co.uk"),
    ("https://co.uk", ""), ("https://com", ""), ("https://news.acme.com", "news.acme.com"), ("https://acme.com:8443", ""),
    ("https://acme.github.io", ""), ("https://127.0.0.1", "")])
def test_which_part_of_an_address_is_the_companys(url, site):
    from src.enrichment.named_website import organization_site
    assert organization_site(url) == site
