"""Right pages that the app read and then refused (J-14 to J-19; user approval, December 30, 2026).

The pages are invented in the shape of the December 30 run (Rapid7, CoStar, ICF, DexCom, eBay, Beast
Industries, RaceTrac, Puris and the alerts without a place). The real planner, batch, resolver and
save run against a scratch database and a synthetic web; nothing here contacts a live site. Each
change also has a case where the page must still be refused. None of these pages becomes a
verified link.
"""
import httpx
import pytest

from src.enrichment import public_search
from src.enrichment.company_pages import site_match
from src.test_company_pages import COSTAR, COSTAR_JOB, costar
from src.test_company_pages import used as company_used
from src.test_host_pauses import Web, world  # noqa: F401  (the daily description run as a fixture)
from src.test_host_pauses import new_job as paused_job
from src.test_other_copies import STEP
from src.test_other_copies import used as copy_used
from src.test_p16_independent_budgets import attempt, loaded, planned
from src.test_r01_employer_first_recovery import FULL_JD, page
from src.test_readable_copies import COPY, recover

VERIFIED = "OFFICIAL_FOUND_VERIFIED"
CLOSED = "<p>Sorry, this job is no longer accepting applications.</p>"


def text_only(row):
    """The description came from a page that is never this job's link."""
    return row["state"] == "FULL_JD" and row["description_source"] in ("copy_company", "copy_other", "copy_builtin")


def no_link(row):
    return row["attempt"]["official_url_status"] != VERIFIED and not row["attempt"]["official_job_url"]


# --- 1. A paused site of another company (J-14) ------------------------------------------

class TitledWeb(Web):
    """``Web`` whose search results carry their own titles, as a search engine shows them."""

    def __init__(self, titles, **kwargs):
        super().__init__(hits=list(titles), **kwargs)
        self.titles = dict(titles)

    def __call__(self, request):
        if str(request.url) == public_search.TAVILY_URL:
            self.sent.append(str(request.url))
            return httpx.Response(200, request=request, json={"results": [
                {"url": url, "title": title, "content": ""} for url, title in self.titles.items()]})
        return super().__call__(request)


ACME_PAGE = "https://careers.acmeanalytics1.com/careers/job/9001-senior-data-engineer"
OTHER_TENANT = "otherco.wd1.myworkdayjobs.com"
OTHER_POSTING = f"https://{OTHER_TENANT}/en-US/careers/job/Remote/Product-Manager_R9"
ACME_TENANT = "acmeanalytics1.wd1.myworkdayjobs.com"
MOOSE_TENANT = "mymoose.wd1.myworkdayjobs.com"


def acme_pages():
    return {ACME_PAGE: page(company="Acme Analytics 1", location="Remote, US")}


def saved_row():
    row = loaded("job1")
    return dict(row, state=row["description_state"], attempt=attempt("job1"))


def test_whole_run_a_paused_site_of_another_company_does_not_put_the_job_off(world):
    """Rapid7's shape with a site that is really another company's: its address carries another
    name and it was not a posting of this job's title. The page already read gives the text."""
    web = TitledWeb({ACME_PAGE: "Senior Data Engineer - Acme Analytics 1",
                     OTHER_POSTING: "Product Manager - Otherco"}, limited=[OTHER_TENANT], pages=acme_pages())
    result = world(web, [paused_job(1)])
    assert len(web.to(OTHER_TENANT)) == 1                       # asked once, by the existing route
    row = saved_row()
    assert text_only(row) and row["description_source"] == "copy_company" and no_link(row)
    assert result.rate_limit_deferred == 0 and result.queue_coverage["postings"]["host_cooldown"] == 0
    assert row["attempt"]["attempt_count"] == 1 and not row["verified_posting_key"]


def test_a_paused_site_of_the_company_keeps_the_link_owed_and_a_page_already_read_gives_the_text(world):
    posting = f"https://{ACME_TENANT}/en-US/careers/job/Remote/Senior-Data-Engineer_R1"
    web = TitledWeb({ACME_PAGE: "Senior Data Engineer", posting: "Senior Data Engineer"},
                    limited=[ACME_TENANT], pages=acme_pages())
    assert_link_owed(world(web, [paused_job(1)]))


def assert_link_owed(result):
    """The description is saved; the link lookup waits for the paused site, as before (J-14)."""
    row = saved_row()
    assert text_only(row) and no_link(row) and row["attempt"]["attempt_count"] == 0
    assert result.rate_limit_deferred == 1 and result.queue_coverage["postings"]["host_cooldown"] == 1
    assert [job["record_key"] for job in planned(retry_failed=False)[0]] == ["job1"]


def test_rapid7_a_paused_posting_with_the_jobs_title_counts_as_possibly_the_companys(world):
    """The user's decision: mymoose is very likely Rapid7's own Workday account."""
    posting = f"https://{MOOSE_TENANT}/careers/job/Senior-Data-Engineer_R12724/apply"
    web = TitledWeb({ACME_PAGE: "Senior Data Engineer", posting: "Senior Data Engineer"},
                    limited=[MOOSE_TENANT], pages=acme_pages())
    assert_link_owed(world(web, [paused_job(1)]))


def test_a_paused_site_of_the_company_with_nothing_already_read_still_puts_the_job_off(world):
    posting = f"https://{ACME_TENANT}/en-US/careers/job/Remote/Senior-Data-Engineer_R1"
    web = TitledWeb({posting: "Senior Data Engineer"}, limited=[ACME_TENANT])
    result = world(web, [paused_job(1)])
    assert result.rate_limit_deferred == 1 and attempt("job1") is None


def test_which_paused_sites_are_possibly_the_companys():
    """Shapes of the December 30 run. Only what the run already holds is read."""
    from src.enrichment.host_pauses import possibly_the_companys

    def check(company, title, url, hits=(), apply_url="https://alerts.jobfeed-one.test/view/1"):
        job = dict(company_name=company, title=title, location="", apply_url=apply_url,
                   public_search_trace=dict(organic_results=[dict(url=hit, title=name) for hit, name in hits]))
        return possibly_the_companys(job, urlsplit(url).hostname, [url])
    from urllib.parse import urlsplit
    magnite = "https://osv-rubicon.wd5.myworkdayjobs.com/MagniteCareers"
    assert check("Magnite", "Senior Data Engineer", magnite)                                    # its career-site name
    assert check("Milwaukee Tool", "Analytics Engineer II",
                 "https://tti.wd1.myworkdayjobs.com/en-US/Milwaukee/job/Analytics-Engineer-II_R80149")
    assert check("Sony", "Marketing Insights & BI Analyst",
                 "https://sonyglobal.wd1.myworkdayjobs.com/en-US/SonyGlobalCareers/job/Associate-Data-Analyst_JR-119868")
    moose = "https://mymoose.wd1.myworkdayjobs.com/careers/job/Senior-Analytics-Engineer_R12724/apply"
    assert check("Rapid7", "Senior Analytics Engineer", moose, hits=[(moose, "")])            # the user's decision
    assert not check("Rapid7", "Senior Analytics Engineer", moose)                            # not a search result
    zendesk = "https://zendesk.wd1.myworkdayjobs.com/en-US/zendesk/job/Product-Manager_R1"
    assert not check("The Fresh Market", "Data Engineer II", zendesk, hits=[(zendesk, "Product Manager")])
    assert check("The Fresh Market", "Data Engineer II", zendesk,
                 hits=[(zendesk, "Data Engineer II - Zendesk")])      # a search result with the same title counts
    assert check("Acme", "Data Engineer", "https://alerts.jobfeed-one.test/view/1")          # the alert's own site
    assert possibly_the_companys(dict(company_name="Acme", title="Data Engineer"), "example.test", ())


@pytest.mark.parametrize("company", [None, "", "  "])
@pytest.mark.parametrize("url", [
    f"https://{OTHER_TENANT}/en-US/careers/job/Remote/Product-Manager_R9",
    "https://boards.greenhouse.io/otherco/jobs/101", "https://careers.otherco.com/careers/job/9"])
def test_without_a_company_name_a_paused_site_is_possibly_the_companys(company, url):
    """Nothing shows that the site belongs to another company, and the check never fails."""
    from urllib.parse import urlsplit

    from src.enrichment.host_pauses import possibly_the_companys
    job = dict(company_name=company, title="Senior Data Engineer", location="",
               apply_url="https://alerts.jobfeed-one.test/view/1")
    assert possibly_the_companys(job, urlsplit(url).hostname, [url]) is True


@pytest.mark.parametrize("company", [None, ""])
def test_a_job_without_a_company_name_waits_for_the_paused_site(company):
    from src.enrich_jobs import _company_pauses
    from src.enrichment.host_pauses import RateLimitGuard
    pauses = RateLimitGuard()
    pauses.begin_job()
    pauses.observe(httpx.Response(429, request=httpx.Request("GET", OTHER_POSTING)))
    job = dict(company_name=company, title="Senior Data Engineer", apply_url="https://alerts.jobfeed-one.test/view/1")
    assert _company_pauses(job, pauses, set()) == (OTHER_TENANT,)


# --- 2. The company's short name (J-15) -----------------------------------------------------

def test_costar_page_that_states_only_costar_gives_the_description(monkeypatch):
    world, row = recover(monkeypatch, [COSTAR], {COSTAR: costar(company="CoStar")}, **COSTAR_JOB)
    assert company_used(row) and no_link(row)


@pytest.mark.parametrize("changes, fields", [
    (dict(company="CoStar Logistics"), {}),                      # another company with a similar short name
    (dict(company="Realty Information"), {}),                    # not the leading words
    (dict(company="CoStar"), dict(location="Remote, US")),       # a partial name still needs a confirmed city
    (dict(company="CoStar", location="Richmond, Virginia, United States"), {})])
def test_a_short_name_still_needs_the_leading_words_and_a_city(monkeypatch, changes, fields):
    world, row = recover(monkeypatch, [COSTAR], {COSTAR: costar(**changes)}, **{**COSTAR_JOB, **fields})
    assert not company_used(row)


def test_general_and_one_word_names_stay_refused(monkeypatch):
    url = "https://careers.harris.com/careers/job/1/data-engineer"
    fields = dict(title="Data Engineer", company="Harris Computer", location="Remote, US")
    assert not company_used(recover(monkeypatch, [url], {url: page(title="Data Engineer", company="Harris")}, **fields)[1])
    url = "https://careers.general.com/careers/job/1/data-engineer"
    fields = dict(title="Data Engineer", company="General Dynamics IT", location="San Diego, CA")
    pages = {url: page(title="Data Engineer", company="General", location="San Diego, CA")}
    assert not company_used(recover(monkeypatch, [url], pages, **fields)[1])


def test_highmark_left_out_by_the_user_stays_refused_by_its_title(monkeypatch):
    """"Highmark Inc" is the leading word of Highmark Health, but the page's title is another one."""
    url = "https://highmarkhealth.wd1.myworkdayjobs.com/en-US/highmark/job/Senior-Data-Engineer_J290406"
    fields = dict(title="Senior Data Engineer - Remote Data Pipelines & Analytics", company="Highmark Health",
                  location="Pittsburgh, PA")
    pages = {url: page(title="Senior Data Engineer", company="Highmark Inc", location="Pittsburgh, PA")}
    assert not company_used(recover(monkeypatch, [url], pages, **fields)[1])


FORD = "https://careers.ford.com/careers/job/55501-data-engineer"
FORD_JOB = dict(title="Data Engineer", company="Ford", location="Dearborn, MI")


def longer_name(monkeypatch, url, stated, page_place=None, **fields):
    """The alert's short name is the whole name of the site, and the page states a longer one."""
    fields = {**FORD_JOB, **fields}
    html = page(title=fields["title"], company=stated, location=page_place or fields["location"] or "Dearborn, MI")
    return recover(monkeypatch, [url], {url: html}, **fields)[1]


@pytest.mark.parametrize("company, url, stated", [
    ("Ford", FORD, "Ford Motor Company"),
    ("Colliers", "https://careers.colliers.com/careers/job/55502-data-engineer", "Colliers International"),
    ("Deloitte", "https://apply.deloitte.com/careers/job/55503-data-engineer", "Deloitte US")])
def test_a_longer_stated_name_on_the_companys_own_site_gives_the_description(monkeypatch, company, url, stated):
    row = longer_name(monkeypatch, url, stated, company=company)
    assert company_used(row) and no_link(row)


@pytest.mark.parametrize("stated, page_place, fields", [
    ("Ford Motor Company", "Austin, TX", {}),                                   # another city
    ("Ford Motor Company", "Remote, US", dict(location="Remote, US")),          # no city to confirm
    ("Ford Motor Company", "Dearborn, MI, US", dict(location="")),              # no place: the exact name (J-19)
    ("Harrison Ford Motors", None, {}),                                         # not the leading words
    ("Fordham University", None, {})])                                          # not the whole word
def test_a_longer_stated_name_still_needs_the_leading_words_and_a_city(monkeypatch, stated, page_place, fields):
    assert not company_used(longer_name(monkeypatch, FORD, stated, page_place, **fields))


@pytest.mark.parametrize("company, url, stated", [
    ("Columbia University", "https://careers.columbia.edu/careers/job/55504-data-engineer", "Columbia Southern University"),
    # The site carries only a part of the alert's name, so it is not a full match.
    ("Harris Computer", "https://careers.harris.com/careers/job/55505-data-engineer", "Harris Computer Systems Europe"),
    # Only general words, on a site with their initials.
    ("Global Health Data", "https://careers.ghd.com/careers/job/55506-data-engineer", "Global Health Data Robotics")])
def test_a_similar_partial_or_general_name_stays_refused(monkeypatch, company, url, stated):
    assert not company_used(longer_name(monkeypatch, url, stated, company=company))


# --- 3. Short and numbered names (J-16) ------------------------------------------------------

ICF = "https://careers.icf.com/us/en/job/R2604053/Senior-Data-Engineer-Remote-USA"
ICF_JOB = dict(title="Senior Data Engineer - Remote (USA)", company="ICF", location="Remote, US")
DEXCOM = "https://careers.dexcom.com/careers/job/43574581"
DEXCOM_JOB = dict(title="Staff Data Engineer", company="1 DexCom Inc", location="San Diego, CA")


def icf(company="IIIIIIUS", description="ICF is a global consulting and technology company. " + FULL_JD, **changes):
    return page(**{**dict(title=ICF_JOB["title"], company=company, location="Remote, US", description=description),
                   **changes})


def test_icf_page_with_a_code_for_its_company_gives_the_description(monkeypatch):
    world, row = recover(monkeypatch, [ICF], {ICF: icf()}, **ICF_JOB)
    assert company_used(row) and no_link(row)


@pytest.mark.parametrize("url, pages", [
    (ICF, {ICF: icf(description=FULL_JD)}),                                        # the page never names ICF
    (ICF, {ICF: icf(company="Acme Consulting")}),                                  # a real name of another company
    (ICF.replace("careers.icf.com", "careers.icfx.com"),
     {ICF.replace("careers.icf.com", "careers.icfx.com"): icf()}),                # another company's site
    (ICF, {ICF: icf(extra=CLOSED)})])
def test_a_three_letter_name_is_refused_without_its_own_site_and_text(monkeypatch, url, pages):
    assert not company_used(recover(monkeypatch, [url], pages, **ICF_JOB)[1])


def test_which_short_and_numbered_names_belong_to_a_site():
    from types import SimpleNamespace

    def stating(company, text=""):
        return SimpleNamespace(resolved_company=company, resolved_title="", page_headings=(), description=text)
    assert site_match("1 DexCom Inc", DEXCOM, stating("Dexcom")) == "full"
    assert site_match("1 DexCom Inc", DEXCOM) == ""                       # the number goes only for a page that says so
    assert site_match("84 Lumber", "https://careers.lumber.com/job/1/x", stating("Lumber Liquidators")) == ""
    assert site_match("ICF", ICF) == ""                                   # without the page, never
    assert site_match("ICF", ICF, stating("IIIIIIUS", "Join ICF today.")) == "full"
    assert site_match("ICF", ICF, stating("IIIIIIUS", "Join our team today.")) == ""
    assert site_match("ABC", "https://careers.abcfinancial.com/job/1/x", stating("ABC", "ABC")) == ""


def test_dexcom_page_gives_the_description_despite_the_internal_number(monkeypatch):
    pages = {DEXCOM: page(title="Staff Data Engineer", company="Dexcom", location="San Diego, CA")}
    world, row = recover(monkeypatch, [DEXCOM], pages, **DEXCOM_JOB)
    assert company_used(row) and no_link(row)


def test_dexcom_site_with_another_company_named_stays_refused(monkeypatch):
    pages = {DEXCOM: page(title="Staff Data Engineer", company="Abbott Laboratories", location="San Diego, CA")}
    assert not company_used(recover(monkeypatch, [DEXCOM], pages, **DEXCOM_JOB)[1])


# --- 4. Places (J-17) ---------------------------------------------------------------------------

EBAY = "https://jobs.ebayinc.test/us/en/job/R0075710/Senior-Business-Intelligence-Engineer"
EBAY_JOB = dict(title="Senior Business Intelligence Engineer", company="eBay Inc.", location="Remote only, Austin")


def ebay(location):
    return page(title=EBAY_JOB["title"], company="eBay Inc.", location=location)


def test_wellfound_remote_only_with_a_city(monkeypatch):
    world, row = recover(monkeypatch, [EBAY], {EBAY: ebay("Austin, Texas, United States of America")}, **EBAY_JOB)
    assert text_only(row) and no_link(row)
    beast = dict(title="Senior Data Analytics Engineer", company="Beast Industries", location="Remote only, San Francisco")
    text = "Step is a Beast Industries company. This is a remote position in the United States. " + FULL_JD
    pages = {STEP: page(title=beast["title"], company="Step", location="Remote - USA", description=text)}
    assert copy_used(recover(monkeypatch, [STEP], pages, **beast)[1])


def test_remote_only_with_a_city_and_another_city_on_site_is_refused(monkeypatch):
    on_site = page(title=EBAY_JOB["title"], company="eBay Inc.", location="New York, New York, United States",
                   description="This role is on-site only. " + FULL_JD.replace("remote work within the United States, ", ""))
    assert not text_only(recover(monkeypatch, [EBAY], {EBAY: on_site}, **EBAY_JOB)[1])


RACETRAC = ("https://racetrac.wd5.myworkdayjobs.com/ssc/job/200-Galleria-Parkway-SE-Suite-900-Atlanta-GA-30339/"
            "Retail-Data-Engineer_R10022327")
RACETRAC_JOB = dict(title="Retail Data Engineer", company="RaceTrac", location="Atlanta, GA")
OFFICE = "1168 RaceTrac Store Support Center, United States of America"
ON_SITE_TEXT = "This role works from our support center. " + FULL_JD.replace("remote work within the United States, ", "")


def racetrac(location=OFFICE):
    return page(title="Retail Data Engineer", company="RaceTrac, Inc.", location=location, description=ON_SITE_TEXT)


def test_racetrac_office_name_takes_the_city_in_the_workday_address(monkeypatch):
    world, row = recover(monkeypatch, [RACETRAC], {RACETRAC: racetrac()}, **RACETRAC_JOB)
    assert company_used(row) and no_link(row)


@pytest.mark.parametrize("url, location", [
    (RACETRAC.replace("Atlanta-GA-30339", "Dallas-TX-75201"), OFFICE),     # the address names another city
    (RACETRAC, "Dallas, TX")])                                            # a stated city is never replaced
def test_racetrac_another_city_stays_refused(monkeypatch, url, location):
    assert not company_used(recover(monkeypatch, [url], {url: racetrac(location)}, **RACETRAC_JOB)[1])


# --- 5. Paylocity (J-18) ----------------------------------------------------------------------

PAYLOCITY = "https://recruiting.paylocity.com/recruiting/jobs/Details/4747656/PURIS/Business-Intelligence-Developer"


def test_paylocity_posting_with_its_company_and_title_in_the_address_is_one_posting():
    from src.verified_posting_identity import is_specific_job_posting_url, verified_posting_key_from_url
    assert is_specific_job_posting_url(PAYLOCITY) and verified_posting_key_from_url(PAYLOCITY)
    assert is_specific_job_posting_url("https://recruiting.paylocity.com/Recruiting/Jobs/Details/4747656")
    for url in (PAYLOCITY + "/123456",                                                  # two numbers
                "https://recruiting.paylocity.com/recruiting/jobs/Details/PURIS/Business-Intelligence-Developer"):
        assert not is_specific_job_posting_url(url), url


def _paylocity_check(company):
    from src.enrichment.official_job_resolver import (
        OfficialJobCandidate, fetch_candidate_description, validate_candidate_result,
    )
    html = page(title="Business Intelligence Developer", company="PURIS Holdings", location="Remote, US")
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, text=html, headers={"content-type": "text/html"}, request=request)))
    candidate = OfficialJobCandidate(url=PAYLOCITY, label="", source="search")
    with client:
        result = fetch_candidate_description(candidate, client, require_full_jd=True)
    job = dict(record_key="job1", title="Business Intelligence Developer", company_name=company,
               location="Remote, US", apply_url="https://alerts.jobfeed-one.test/view/1")
    seen = {}
    return validate_candidate_result(job=job, candidate=candidate, result=result, diagnostic=seen), seen


def test_puris_passes_one_exact_posting_and_the_existing_company_rule_decides():
    verified, seen = _paylocity_check("Puris")
    assert seen.get("posting_integrity") == "passed" and verified is None        # "Puris" is not "PURIS Holdings"
    verified, seen = _paylocity_check("PURIS Holdings")
    assert verified is not None and not verified.official_eligible                # matched at most, never verified


# --- 6. Alerts without a place (J-19) ----------------------------------------------------------

NO_PLACE = dict(title="Senior Data Engineer", company="Acme Analytics", location="")
ACME_POSTING = "https://careers.acmeanalytics.com/careers/job/777-senior-data-engineer"
SECOND_POSTING = "https://careers.acmeanalytics.com/careers/job/778-senior-data-engineer"


def acme(**changes):
    return page(**{**dict(company="Acme Analytics", location="Remote, US"), **changes})


def test_an_alert_without_a_place_takes_the_one_open_us_posting_and_keeps_its_place(monkeypatch):
    from src import database
    from src.test_r01_employer_first_recovery import ALERT, World, recovery, run
    from src.test_readable_copies import job
    world = World({ALERT: httpx.Response(403), ACME_POSTING: acme()}, hits=[ACME_POSTING])
    with recovery(monkeypatch, [job(**NO_PLACE)]):
        run(world)
        row = dict(loaded("job1"), attempt=attempt("job1"))
        assert row["description_state"] == "FULL_JD" and row["description_source"] == "copy_company" and no_link(row)
        with database.get_connection() as connection:     # the page's place is kept like any recovered place
            assert connection.execute("SELECT resolved_candidate_location FROM job_enrichment_attempts").fetchall() == [
                ("Remote, US",)]


@pytest.mark.parametrize("pages", [
    {ACME_POSTING: acme(), SECOND_POSTING: acme()},                        # two postings of that title
    {ACME_POSTING: acme(extra=CLOSED)},                                    # closed
    {ACME_POSTING: acme(location="London, United Kingdom",
                        description=FULL_JD.replace("within the United States", "within the United Kingdom"))},
    {ACME_POSTING: acme(company="Acme Analytics Group")},                  # not the exact company
    {ACME_POSTING: acme(title="Senior Data Engineer II")}])                # not the full title
def test_an_alert_without_a_place_refuses_anything_less(monkeypatch, pages):
    world, row = recover(monkeypatch, list(pages), pages, **NO_PLACE)
    assert not company_used(row)


def test_an_alert_without_a_place_takes_a_copy_on_another_site(monkeypatch):
    url = "https://www.hrjobsremote.test/jobs/staff-people-analytics-engineer-reddit-b7a681"
    fields = dict(title="Staff People Analytics Engineer", company="Reddit, Inc.", location="")
    pages = {url: page(title=fields["title"], company="Reddit", location="Remote - United States")}
    assert copy_used(recover(monkeypatch, [url], pages, **fields)[1])
    pages = {url: page(title=fields["title"], company="Reddit", location="Toronto, Canada",
                       description=FULL_JD.replace("within the United States", "within Canada"))}
    assert not copy_used(recover(monkeypatch, [url], pages, **fields)[1])


def test_an_alert_without_a_place_takes_a_built_in_copy(monkeypatch):
    from src.test_readable_copies import COMPANY, TITLE
    world, row = recover(monkeypatch, [COPY], {COPY: page(title=TITLE, company=COMPANY, location="Remote, US")},
                         location="")
    assert row["state"] == "FULL_JD" and row["description_source"] == "copy_builtin"


def test_a_job_stays_plain_data_after_its_pages_are_noted():
    """The resolution graph saves the job as JSON: only the postings' address keys are kept on it."""
    import json
    from src.enrichment import company_pages
    from src.enrichment.official_job_resolver import OfficialJobCandidate, fetch_candidate_description
    html = acme()
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(200, text=html, headers={"content-type": "text/html"}, request=request)))
    with client:
        result = fetch_candidate_description(OfficialJobCandidate(url=ACME_POSTING, label="", source="search"), client,
                                             require_full_jd=True)
    job = dict(record_key="job1", company_name="Acme Analytics", title="Senior Data Engineer", location="")
    company_pages.read(job, result)
    company_pages.read(job, result)
    assert json.loads(json.dumps(job))["pages_read"] and company_pages.no_place_problem(job, result) == ""
