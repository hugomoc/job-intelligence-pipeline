"""J-35: the job card opens the company's own saved posting instead of the alert link.

Only ``company_page_url`` changes: its button and its "open page" note. The rules for
``official_job_url``, ``resolved_candidate_url`` and ``apply_url`` stay as they were; their
expected values below were captured from the code before this change. Offline: made-up jobs,
except the addresses of real postings that are regression examples.
"""
import pytest

from src import database
from src.enrichment.company_pages import card_note
from src.test_r01_employer_first_recovery import (
    ALERT, ALERT_VARIANTS, COMPANY, GATE, alert_job, recovery, snapshot_card, store_attempt, store_gate,
)
from src.test_streamlit_labels import compact_card_app
from src.ui.job_links import (
    LINK_PENDING, LOGIN_REQUIRED_LABEL, LOGIN_REQUIRED_NOTE, select_job_open_target,
)

BUTTON = "Open company posting (not verified)"
BEBEE = "https://bebee.com/us/jobs/data-engineer-acme-analytics-remote--1"
LINKEDIN = "https://www.linkedin.com/jobs/view/4400000001/"
SITE = "https://careers.acmeanalytics.com"
PAGE = SITE + "/job/data-engineer/133829"
OFFICIAL = "https://boards.greenhouse.io/acme/jobs/123"
RAPID7 = "https://careers.rapid7.com/jobs/senior-analytics-engineer-boston-ma-united-states"
AGGREGATOR = ("Open original source listing — unverified",
              "Aggregator listing. Employer posting and current activity are not verified.")
UUID = "01234567-89ab-cdef-0123-456789abcdef"


def job(page=PAGE, **fields):
    saved = dict(company_page_url=page, description_source="copy_company") if page else {}
    return {"source": "bebee", "apply_url": BEBEE, "company_name": "Acme Analytics", "title": "Data Engineer",
            "location": "Remote", **saved, **fields}


def opened(record):
    target = select_job_open_target(record)
    return target.label, target.url


def is_button(page, **fields):
    record = job(page, **fields)
    return opened(record) == (BUTTON, page)


# ------------------------------------------------------------------------------ the order

VERIFIED = dict(official_job_url=OFFICIAL, official_url_status="FOUND_VERIFIED")
MATCHED = dict(resolved_candidate_url="https://jobs.acme.example/jobs/456", official_url_status="MATCHED_UNVERIFIED",
               enrichment_status="enriched", identity_confidence=0.95)


@pytest.mark.parametrize("source,alert", [("bebee", BEBEE), ("linkedin", LINKEDIN)])
def test_verified_then_matched_then_company_page_then_alert_then_nothing(source, alert):
    fields = dict(source=source, apply_url=alert)
    assert opened(job(**fields, **{**MATCHED, **VERIFIED}))[1] == OFFICIAL
    assert opened(job(**fields, **MATCHED)) == ("Open matched posting (not verified)", MATCHED["resolved_candidate_url"])
    assert opened(job(**fields)) == (BUTTON, PAGE)
    assert opened(job(None, **fields))[1] == alert
    assert opened(job(None, **{**fields, "apply_url": GATE}))[1] is None


def test_a_company_page_replaces_a_missing_or_blocked_alert_link():
    for alert in (None, "", GATE, "https://t.ladders.co/f/a/token~~/AARv~/x"):
        assert opened(job(apply_url=alert)) == (BUTTON, PAGE)


def test_a_job_that_the_residency_rules_close_keeps_its_label():
    assert opened(job(residency_status="INELIGIBLE")) == ("Inspect posting", PAGE)


def test_the_address_opens_exactly_as_it_was_saved():
    for page in (PAGE + "/?utm_source=alert&b=2&a=1", PAGE + "?a=%20b#apply", SITE + "/Job/Data-Engineer/133829/",
                 "https://CAREERS.acmeanalytics.com/job/data-engineer/133829"):
        assert is_button(page), page


# ---------------------------------------------------------------------- one posting's address

@pytest.mark.parametrize("page,fields", [
    ("https://careers.aspirus.org/posting/business-intelligence-developer---business-intelligence/133829/", {}),
    ("https://www.gdit.com/careers/job/74d64c94f/data-architect-senior-developer/", {}),
    ("https://jobsusa.innovasolutions.com/job/data-analytics-engineer-in-austin-tx-7324647", {}),
    ("https://careers.mantech.com/en_US/careers/JobDetail/Senior-Data-Platform-Engineer/67718", {}),
    ("https://jobs.montagehealth.org/sr-business-intelligence-developer/job/7C088F180BFEBB12B58FF8DC3AEE1CB7", {}),
    ("https://careers.evercommerce.com/us/en/job/R-106798/EverHealth-Data-Engineer-Remote-US", {}),
    ("https://jobs.gearpartners.com/jobs/54", {}),
    ("https://axos.wd5.myworkdayjobs.com/en-US/Axos/job/JBATA--Data-Engineer_JR5192-1", {}),
    ("https://costar.eightfold.ai/careers/job/446718847163", {}),
    (f"{SITE}/openings/{UUID}", {}),
    (SITE + "/careers?gh_jid=4567", {}), (SITE + "/open?jobId=R-12", {}),
])
def test_a_posting_number_or_code_names_one_posting(page, fields):
    assert is_button(page, title="Some other words", **fields), page


@pytest.mark.parametrize("page", [
    SITE, SITE + "/", SITE + "/careers", SITE + "/jobs", SITE + "/jobs/top-10", SITE + "/jobs/team-2",
    SITE + "/jobs/benefits-2026", SITE + "/jobs/2026", SITE + "/jobs/data-team", SITE + "/jobs/office365",
    SITE + "/jobs/search/133829", SITE + "/jobs/data-engineer-jobs", SITE + "/jobs?q=data&page=2",
    SITE + "/jobs/category/data-engineer", SITE + "/careers?gh_jid=", SITE + "/careers?gh_jid=all",
    "https://www.acmeanalytics.com/blog/data-engineer", "https://www.acmeanalytics.com/offices/92101",
])
def test_a_home_list_or_general_page_is_not_a_posting(page):
    record = job(page)
    assert opened(record) == (AGGREGATOR[0], BEBEE), page


def test_a_posting_without_a_number_is_known_by_the_jobs_title():
    rapid7 = dict(company_name="Rapid7", title="Senior Analytics Engineer", location="Boston")
    assert is_button(RAPID7, **rapid7)
    for title, location, folder in (
            ("Data Engineer", "Remote", "jobs/data-engineer"), ("Sr. Data Engineer", "Austin, TX", "careers/senior-data-engineer-austin-tx"),
            ("Data Engineer (Remote)", "Remote", "open-positions/data-engineer"), ("BI Developer", "", "job-openings/business-intelligence-developer")):
        assert is_button(f"{SITE}/{folder}", title=title, location=location), folder
    # Another job's title, and the right title outside a posting folder.
    assert not is_button(RAPID7, **{**rapid7, "title": "Analytics Engineer"})
    assert not is_button(RAPID7.replace("/jobs/", "/teams/"), **rapid7)
    assert not is_button(RAPID7, **{**rapid7, "title": None})


# ------------------------------------------------------------------- refused in button and note

REFUSED = [
    "https://careers.acmeanalytics.com/#/jobs/133829", PAGE + "#/login", PAGE + "#!/apply", PAGE + "#/",
    PAGE + "/apply", PAGE + "/Apply/", PAGE + "/apply/step-1", PAGE + "/application", PAGE + "/application-form",
    PAGE + "/apply-now", PAGE + "/login", PAGE + "/sign_in", PAGE + "/register", PAGE + "/registration/1",
    PAGE + "/sign-up", PAGE + "/%61pply", PAGE + "?mode=apply", SITE + "/jobs/data-engineer/apply",
    PAGE + "/apply%2Fstep-1", PAGE + "/applications/step-1", SITE + "/jobs/data-engineer-boston/apply/12345",
    SITE + "/apply?gh_jid=4567",
]


@pytest.mark.parametrize("page", REFUSED)
def test_a_route_or_a_form_after_the_posting_is_offered_nowhere(page):
    record = job(page)
    assert opened(record) == (AGGREGATOR[0], BEBEE)
    assert card_note(record) == "Description from the company site"


def test_a_form_route_of_a_copy_on_another_site_is_not_in_the_note():
    page = "https://www.careercopies.test/job/data-engineer-acme_90349955"
    copy = job(page, description_source="copy_other")
    assert card_note(copy) == f"Description from another site: [open page]({page}) (not verified)"
    assert card_note(dict(copy, company_page_url=page + "/apply")) == "Description from another site"
    assert card_note(dict(copy, company_page_url=page + "#/login")) == "Description from another site"


@pytest.mark.parametrize("page", [
    SITE + "/apply/133829/data-engineer", SITE + "/register/jobs/133829", PAGE + "#apply", PAGE + "#main",
    "https://axos.wd5.myworkdayjobs.com/en-US/Apply/job/San-Diego/Data-Engineer_JR5192-1",
    SITE + "/job/data-engineer-login-systems-133829", SITE + "/job/133829/application-engineer"])
def test_the_same_words_before_or_inside_the_posting_are_no_form(page):
    assert is_button(page)


def test_a_page_that_is_not_one_posting_stays_in_the_note():
    record = job(SITE + "/jobs/top-10")
    assert card_note(record) == f"Description from the company site: [open page]({SITE}/jobs/top-10) (not verified)"


# --------------------------------------------------------------------- the company's own site

@pytest.mark.parametrize("company,page,expected", [
    ("Greystar", "https://jobs.greystar.com/job/michigan/associate-analytics-engineer/35302/100135538384", True),
    ("VeriiPro", "https://veriipro.com/job/senior-snowflake-data-engineer-job-contract-23150/", True),
    ("Pharming Group", "https://careers.pharming.com/job/Warren-Data-Engineer-NJ/1373380055/", False),   # a part of the name
    ("Acme Analytics", "https://talents.vaia.com/companies/acme-analytics/data-engineer-272206384/", False),
    ("Acme Analytics", "https://jobs.othercompany.com/job/data-engineer/133829", False),
    ("Acme Analytics", "https://recruiting.paylocity.com/recruiting/jobs/Details/4604676/Acme-Analytics/Data-Engineer", False),
])
def test_a_copy_is_the_button_only_on_the_companys_own_site(company, page, expected):
    assert is_button(page, company_name=company, description_source="copy_other") is expected
    record = job(page, company_name=company, description_source="copy_other")
    if not expected:
        assert opened(record) == (AGGREGATOR[0], BEBEE)


def test_a_page_of_another_description_source_is_never_offered():
    for source in (None, "official", "copy_builtin", "alert"):
        assert opened(job(description_source=source)) == (AGGREGATOR[0], BEBEE)


@pytest.mark.parametrize("page", ["http://careers.acmeanalytics.com/job/data-engineer/133829", "https://[bad/job/133829",
                                  "https://careers.acmeanalytics.com:bad/job/133829", "https://user@careers.acmeanalytics.com/job/133829",
                                  "javascript:alert(133829)", " "])
def test_an_address_that_is_no_plain_https_page_is_not_the_button(page):
    assert opened(job(page)) == (AGGREGATOR[0], BEBEE)


# ----------------------------------------------------------------- the employer's own alert link

@pytest.mark.parametrize("alert", [SITE, SITE + "/careers", SITE + "/jobs", SITE + "/jobs?q=data", SITE + "/jobs/top-10",
                                   "https://www.acmeanalytics.com/about"])
@pytest.mark.parametrize("source", ["bebee", "company"])
def test_a_general_page_of_the_employer_does_not_hide_the_posting(source, alert):
    assert opened(job(source=source, apply_url=alert)) == (BUTTON, PAGE)


@pytest.mark.parametrize("alert", [SITE + "/job/data-engineer/999999", SITE + "/jobs/data-engineer", PAGE,
                                   "https://jobs.acmeanalytics.com/job/999999"])
@pytest.mark.parametrize("source", ["bebee", "company"])
def test_an_alert_that_opens_one_posting_on_the_employers_site_is_kept(source, alert):
    record = job(source=source, apply_url=alert)
    assert select_job_open_target(record) == select_job_open_target(dict(record, company_page_url=None))
    assert opened(record)[1] == alert


def test_the_employers_site_is_also_known_by_the_saved_page():
    """"Aspirus Health" is on aspirus.org: the site carries a part of the name, the saved page passed the checks."""
    aspirus = dict(company_name="Aspirus Health")
    page, other = ("https://careers.aspirus.org/posting/bi-developer/133829/", "https://careers.aspirus.org/posting/x/144444/")
    assert opened(job(page, apply_url=other, **aspirus))[1] == other
    assert opened(job(page, apply_url="https://careers.aspirus.org/", **aspirus)) == (BUTTON, page)


# ------------------------------------------------------------------------------ R-01, by the loader

def save_page(key, url, source="copy_company"):
    with database.get_connection() as connection:
        connection.execute("UPDATE job_enrichment_attempts SET description_source = ? WHERE record_key = ?", [source, key])
        connection.execute("CREATE TABLE IF NOT EXISTS company_page_links (record_key VARCHAR PRIMARY KEY, url VARCHAR NOT NULL)")
        connection.execute("INSERT OR REPLACE INTO company_page_links VALUES (?, ?)", [key, url])


@pytest.mark.parametrize("variant", ["", "/", "?utm_source=email", "#apply"])
@pytest.mark.parametrize("alert", [ALERT, PAGE], ids=["other_alert", "same_alert"])
def test_a_page_that_any_record_saw_open_a_gate_is_never_offered(monkeypatch, alert, variant):
    """job1's alert is that page and opened a membership page; job2 saved it as the company page."""
    jobs = [alert_job(PAGE, 1), alert_job(alert, 2, company="Acme Analytics")]
    with recovery(monkeypatch, jobs):
        store_gate("job1")
        store_attempt("job2", status="no_description", official_status="OFFICIAL_NOT_FOUND")
        save_page("job2", PAGE + variant)
        card = snapshot_card("job2")
        assert card["company_page_url"] == PAGE + variant
        assert card["recovered_link_gates"].get("company_page_url") == "membership"
        assert select_job_open_target(card).url == (ALERT if alert == ALERT else None)
        assert card_note(card) == "Description from the company site"


def test_the_records_own_gate_counts_before_its_alert_link_is_removed():
    """Without the loader's evidence: the alert link is the page, and this record saw it open a gate."""
    record = job(apply_url=PAGE, enrichment_status="policy_skipped", official_url_status="OFFICIAL_NOT_FOUND",
                 enrichment_error_message=f"Automated retrieval not permitted (membership): {GATE} "
                                          "Original alert leads to a protected page (membership).")
    assert opened(record) == (LINK_PENDING, None)
    assert card_note(record) == "Description from the company site"


@pytest.mark.parametrize("source,company", [("copy_company", COMPANY), ("copy_other", "Acme Analytics")])
def test_a_gate_on_the_alert_link_leaves_another_page_open(monkeypatch, source, company):
    jobs = [alert_job(ALERT, 1), alert_job(ALERT_VARIANTS["tracking"], 2, company=company)]
    with recovery(monkeypatch, jobs):
        store_gate("job1")
        store_attempt("job2", status="no_description", official_status="OFFICIAL_NOT_FOUND")
        assert select_job_open_target(snapshot_card("job2")).url is None
        save_page("job2", PAGE, source)
        card = snapshot_card("job2")
        assert card["alert_url_gate"] == "membership" and opened(card) == (BUTTON, PAGE)
        assert f"[open page]({PAGE})" in card_note(card)


def test_the_card_shows_the_button_and_the_note():
    app = compact_card_app(source="bebee", apply_url=BEBEE, company_name="Acme Analytics", title="Data Engineer",
                           resolved_candidate_url=None, official_url_status="OFFICIAL_NOT_FOUND",
                           company_page_url=PAGE, description_source="copy_company")
    assert not app.exception
    assert [(link.proto.label, link.proto.url) for link in app.get("link_button")] == [(BUTTON, PAGE)]
    assert f"[open page]({PAGE}) (not verified)" in " ".join(item.value for item in app.caption)


# -------------------------------------------------- the other three fields: values from before the change

DEFAULT_NOTE = "Verified official application link unavailable; this opens the source listing."
MATCHED_NOTE = "Resolved page passed identity validation."
UNCONFIRMED = "Current actionability is unconfirmed."
ATS_POSTINGS = [f"https://jobs.lever.co/{tenant}/{UUID}" for tenant in ("step1", "apply", "register", "login1")] + [
    f"https://jobs.ashbyhq.com/{tenant}/{UUID}" for tenant in ("step1", "apply", "register")] + [
    f"https://boards.greenhouse.io/{tenant}/jobs/123" for tenant in ("step1", "apply", "register")] + [
    f"https://apply.workable.com/{tenant}/j/ABCDEF1234/" for tenant in ("step1", "apply", "register")] + [
    f"https://{tenant}.applytojob.com/apply/AbCdEf1234/Data-Engineer" for tenant in ("step1", "apply", "register")] + [
    f"https://{tenant}.wd5.myworkdayjobs.com/en-US/{tenant}/job/San-Diego/Data-Engineer_JR5192"
    for tenant in ("step1", "apply", "register")]
OTHER_FIELD_URLS = [*ATS_POSTINGS, SITE + "/#/login", SITE + "/#/jobs/1", SITE + "/#!/job/1", PAGE + "/apply/step-1",
                    PAGE + "/apply", SITE + "/jobs/top-10", SITE + "/careers", SITE]


@pytest.mark.parametrize("url", OTHER_FIELD_URLS)
def test_the_other_link_fields_answer_as_before(url):
    def all_of(**fields):
        target = select_job_open_target(dict(source="linkedin", company_name="Acme Analytics", title="Data Engineer", **fields))
        return target.label, target.url, target.note
    assert all_of(official_job_url=url, official_url_status="FOUND_VERIFIED", apply_url=LINKEDIN) == (
        "Open official job", url, UNCONFIRMED)
    assert all_of(resolved_candidate_url=url, official_url_status="MATCHED_UNVERIFIED", enrichment_status="enriched",
                  apply_url=LINKEDIN) == ("Open matched posting (not verified)", url, MATCHED_NOTE)
    assert all_of(resolved_candidate_url=url, enrichment_status="enriched", apply_url=LINKEDIN) == (
        "Open matched posting (not verified)", url, MATCHED_NOTE)
    assert all_of(apply_url=url) == ("Open job", url, DEFAULT_NOTE)
    assert all_of(apply_url=url, official_url_status="OFFICIAL_NOT_FOUND") == (
        "Open source page", url, "Official job link status: OFFICIAL_NOT_FOUND.")


@pytest.mark.parametrize("fields,expected", [
    (dict(), (AGGREGATOR[0], BEBEE, AGGREGATOR[1])),
    (dict(source="linkedin", apply_url=LINKEDIN), ("Open job", LINKEDIN, DEFAULT_NOTE)),
    (dict(apply_url="https://www.clearancejobs.com/jobs/1/x"), (LOGIN_REQUIRED_LABEL, "https://www.clearancejobs.com/jobs/1/x",
                                                                LOGIN_REQUIRED_NOTE)),
    (dict(official_job_url="https://www.builtinsf.com/job/data-engineer/7239437", official_url_status="FOUND_VERIFIED"),
     ("Inspect third-party listing", "https://www.builtinsf.com/job/data-engineer/7239437",
      "Third-party listing; not verified employer/ATS evidence. Current actionability is unknown.")),
    (dict(apply_url=GATE), (LINK_PENDING, None, "The original alert link leads to a membership page. "
                                                "Automatic recovery has not finished for this job yet.")),
])
@pytest.mark.parametrize("source", [None, "copy_company", "copy_other"])
def test_cards_without_a_company_page_answer_as_before(fields, expected, source):
    record = job(None, description_source=source, **fields)
    target = select_job_open_target(record)
    assert (target.label, target.url, target.note) == expected
    assert card_note(record) == {None: None, "copy_company": "Description from the company site",
                                 "copy_other": "Description from another site"}[source]
