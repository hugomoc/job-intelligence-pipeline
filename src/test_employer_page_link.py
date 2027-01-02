"""J-40: the app keeps the address of every page it read a job from.

The page of each saved description, whatever its source, and the company's own page that is this job,
also when the description came from somewhere else.

The real planner, batch, resolver, save and card run against a scratch database and a synthetic
web. Nothing here contacts a live site. Before this change the link was saved only when the same
page also gave the description.
"""
from dataclasses import replace
import json

import httpx
import pytest

from src import database
from src.enrich_jobs import RATE_LIMIT_DEFERRED, existing_description_result, save_enrichment_attempt
from src.enrichment.company_pages import _posting_key, attach_links, card_note, save_link, settle, source_address
from src.enrichment.job_description import extract_job_description_from_html
from src.test_company_pages import COSTAR, COSTAR_JOB, costar, plain
from src.test_host_pauses import Web, new_job, posting, seed, world  # noqa: F401  (world is a fixture)
from src.test_p16_independent_budgets import attempt, loaded, pending, planned
from src.test_r01_employer_first_recovery import (
    ALERT, ATS_POST, CAREERS_POST, COMPANY, FULL_JD, GATE, REMOTE_US, TITLE, World, careers_pages, page, recovery, run,
    snapshot_card, store_gate, verified_ats_site,
)
from src.test_readable_copies import COPY, copy_page, job
from src.ui.job_links import select_job_open_target

BUTTON = "Open company posting (not verified)"
SOURCE_BUTTON = "Open description source"
OWN_TEXT = "The alert's own complete text. " + FULL_JD
ICF = "https://careers.icf.com/us/en/job/"
ICF_JOB = dict(title="Senior Data Engineer - Remote (USA)", company="ICF", location="Remote")


def recovered(monkeypatch, pages, hits, *, text=OWN_TEXT, again=None, **fields):
    """(button label, button address, card, stored attempt, description) after one run, or two."""
    world = World({ALERT: page(), **pages}, hits=hits)
    with recovery(monkeypatch, [job(**fields)]):
        if text:
            with database.get_connection() as connection:
                connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = 'job1'", [text])
        run(world)
        if again is not None:
            again()
        card = snapshot_card("job1")
        target = select_job_open_target(card)
        return target.label, target.url, card, attempt("job1"), loaded("job1")


def saved_links():
    with database.get_connection() as connection:
        if not database.table_exists(connection, "employer_page_links"):
            return []
        return [url for url, in connection.execute("SELECT url FROM employer_page_links").fetchall()]


def test_the_link_is_kept_when_the_description_is_already_complete(monkeypatch):
    label, url, card, saved, row = recovered(monkeypatch, {COSTAR: costar()}, [COSTAR], **COSTAR_JOB)
    assert (label, url) == (BUTTON, COSTAR)
    assert row["description"] == OWN_TEXT and card["description_source"] != "copy_company"
    assert saved["official_url_status"] == "OFFICIAL_NOT_FOUND" and not saved["official_job_url"]   # never verified or matched
    assert not row["resolved_candidate_url"] and not row["verified_posting_key"]


def test_the_page_that_gives_the_description_also_gives_the_link(monkeypatch):
    label, url, card, _, _ = recovered(monkeypatch, {COSTAR: costar()}, [COSTAR], text=None, **COSTAR_JOB)
    assert (label, url, card["description_source"]) == (BUTTON, COSTAR, "copy_company")


def test_of_several_openings_only_the_exact_job_is_kept(monkeypatch):
    """ICF, December 30 run: four of its pages were opened for one alert."""
    titles = {"R2604053/Senior-Data-Engineer-Remote-USA": "Senior Data Engineer - Remote (USA)",
              "R2603056/Data-Engineer-Remote": "Data Engineer - Remote",
              "R2603958/Senior-Data-Scientist-Remote": "Senior Data Scientist - Remote",
              "R2603746/Senior-Data-Engineer-Clearance-Required-Remote-US": "Senior Data Engineer, Clearance Required - Remote (US)"}
    pages = {ICF + path: plain(title, f"ICF. This is a remote position. {title}. " + FULL_JD) for path, title in titles.items()}
    label, url, *_ = recovered(monkeypatch, pages, list(pages), **ICF_JOB)
    assert (label, url) == (BUTTON, ICF + "R2604053/Senior-Data-Engineer-Remote-USA")


def test_two_openings_that_both_fit_are_not_guessed(monkeypatch):
    other = COSTAR.replace("446718847163", "446718847999")
    label, url, *_ = recovered(monkeypatch, {COSTAR: costar(), other: costar()}, [COSTAR, other], **COSTAR_JOB)
    assert url == ALERT and label != BUTTON


@pytest.mark.parametrize("changes", [
    dict(title="Senior Data Engineer II"), dict(location="Richmond, Virginia, United States"), dict(company="Another Employer"),
    dict(extra="<h1>Senior Data Engineer</h1><p>Sorry, this job is no longer accepting applications.</p>"),
    dict(description="Too short to be a job description.")], ids=["title", "place", "company", "closed", "text"])
def test_a_page_that_is_not_this_job_is_not_kept(monkeypatch, changes):
    label, url, *_ = recovered(monkeypatch, {COSTAR: costar(**changes)}, [COSTAR], **COSTAR_JOB)
    assert url == ALERT and label != BUTTON


def test_a_later_run_that_finds_nothing_keeps_the_link(monkeypatch):
    def nothing_found():
        assert saved_links() == [COSTAR]
        with database.get_connection() as connection:
            connection.execute("UPDATE job_enrichment_attempts SET official_url_resolved_at = TIMESTAMPTZ '2026-01-01 00:00:00+00',"
                               " last_attempted_at = TIMESTAMPTZ '2026-01-01 00:00:00+00'")
        run(World({ALERT: page()}, hits=[]))
    label, url, *_ = recovered(monkeypatch, {COSTAR: costar()}, [COSTAR], again=nothing_found, **COSTAR_JOB)
    assert (label, url) == (BUTTON, COSTAR)


ACME = "https://careers.acmeanalytics.com"
ACME_JOB = dict(title="Data Engineer", company="Acme Analytics", location="Remote, US")


def acme(**changes):
    return page(**{**ACME_JOB, **changes})


@pytest.mark.parametrize("address,kept", [
    ("/data-engineer/882FA4EC/job/", True), ("/job/data-engineer/133829", True), ("/team/our-opening", True),
    ("/login", False), ("/careers/open-roles/", False), ("/jobs/search/data-engineer", False), ("/", False),
    ("/job/data-engineer/133829/apply", False), ("/job/data-engineer/133829/apply%2Fstep-1", False),
    ("/jobs/data-engineer-boston/apply/12345", False), ("/job/133829?mode=apply", False), ("/job/133829?step=apply", False)])
def test_a_form_a_sign_in_or_a_list_is_never_saved(address, kept):
    url = ACME + address
    record = record_of([read_page(url)])
    settle(record)
    assert record["employer_pages"] == ([url] if kept else []) and "rejected_postings" not in record


def read_page(url, **changes):
    return read_html(url, acme(**changes))


def record_of(pages):
    return dict(record_key="k", company_name="Acme Analytics", title="Data Engineer", location="Remote, US",
                rejected_postings=list(pages), employer_page=None)


def test_an_unsafe_page_does_not_hide_the_posting():
    for unsafe in ("?mode=apply", "/apply", "#/login"):
        record = record_of([read_page(ACME + "/job/133829" + unsafe), read_page(ACME + "/job/133829")])
        settle(record)
        assert record["employer_pages"] == [ACME + "/job/133829"], unsafe


@pytest.mark.parametrize("first,second,same", [
    ("/jobs/open?opportunity=12345", "/jobs/open?opportunity=67890", False),
    ("/jobs/open-1?opportunity=12345", "/jobs/open-1?opportunity=67890", False),
    ("/careers?gh_jid=12345", "/careers?gh_jid=67890", False),
    ("/job/133829?utm_source=a", "/job/133829/?utm_source=b", True),
    ("/careers?gh_jid=12345", "/careers?gh_jid=12345&utm_source=b", True)])
def test_two_addresses_are_one_posting_only_without_another_number(first, second, same):
    assert (_posting_key(ACME + first) == _posting_key(ACME + second)) is same
    record = record_of([read_page(ACME + first), read_page(ACME + second)])
    settle(record)
    assert record["employer_pages"] == ([ACME + first] if same else [ACME + first, ACME + second])


def openings(*nodes):
    """One page whose data holds these openings: (title, number, address, description)."""
    data = [{"@type": "JobPosting", "title": title, "description": text, "hiringOrganization": {"@type": "Organization", "name": "Acme Analytics"},
             "jobLocationType": "TELECOMMUTE", "applicantLocationRequirements": {"@type": "Country", "name": "US"},
             **({"identifier": {"@type": "PropertyValue", "value": number}} if number else {}), **({"url": url} if url else {})}
            for title, number, url, text in nodes]
    return f'<h1>Data Engineer</h1><script type="application/ld+json">{json.dumps(data)}</script>'


def read_html(url, html):
    return extract_job_description_from_html(requested_url=url, final_url=url, http_status=200, html_text=html)


OTHER_TEXT = "A different opening for another team. " + FULL_JD * 2
TWO = (("Data Engineer", "12345", None, FULL_JD), ("Data Engineer", "67890", None, OTHER_TEXT))


@pytest.mark.parametrize("address,nodes,listed", [
    ("/teams/data", TWO, 2),                                                                            # one title, two requisitions
    ("/teams/data", (("Data Engineer", "12345", None, FULL_JD), ("Data Analyst", "67890", None, FULL_JD)), 2),
    ("/teams/data", (("Data Engineer", None, ACME + "/job/1111", FULL_JD), ("Data Engineer", None, ACME + "/job/2222", FULL_JD)), 2),
    ("/jobs/open?opportunity=3", (("Data Engineer", None, ACME + "/jobs/open?opportunity=1", FULL_JD),
                                  ("Data Engineer", None, ACME + "/jobs/open?opportunity=2", FULL_JD)), 2),
    ("/job/12345", TWO, 0),                                                                             # the page's own number
    ("/jobs/open?opportunity=67890", TWO, 0),
    ("/teams/data", (("Data Engineer", "12345", None, FULL_JD),) * 3, 1),                               # one opening, once for each place
    ("/teams/data", (("Data Engineer", None, None, FULL_JD),) * 2, 1),
    ("/teams/data", (("Data Engineer", "12345", None, FULL_JD),), 1)])
def test_openings_are_counted_by_number_or_address_not_only_by_title(address, nodes, listed):
    result = read_html(ACME + address, openings(*nodes))
    assert result.postings_listed == listed
    record = record_of([result])
    settle(record)
    assert record["employer_pages"] == ([] if listed > 1 else [ACME + address])


def test_a_page_takes_the_data_and_text_of_its_own_opening():
    """Before, the first node gave the number and the longest text of all openings was the description."""
    nodes = (("Data Engineer", "12345", ACME + "/jobs/open?opportunity=1", FULL_JD),
             ("Data Engineer II", "67890", ACME + "/jobs/open?opportunity=2", OTHER_TEXT))
    for number, title, other_text in (("1", "Data Engineer", False), ("2", "Data Engineer II", True)):
        result = read_html(f"{ACME}/jobs/open?opportunity={number}&utm_source=x", openings(*nodes))
        assert result.resolved_title == title and ("A different opening" in result.description) is other_text


def described(monkeypatch, pages, hits, **fields):
    """A job without a description: the button, the card and the saved pages after one run and a reload."""
    with recovery(monkeypatch, [job(**fields)]):
        run(World({ALERT: httpx.Response(403), **pages}, hits=hits))
        shown = snapshot_card("job1")
        target = select_job_open_target(shown)
        with database.get_connection() as connection:
            rows = (connection.execute("SELECT url FROM company_page_links").fetchall()
                    if database.table_exists(connection, "company_page_links") else [])
        return target.label, target.url, shown, loaded("job1"), [url for url, in rows], saved_links()


@pytest.mark.parametrize("nodes", [TWO, (("Data Engineer", "12345", None, FULL_JD), ("Data Analyst", "67890", None, FULL_JD))],
                         ids=["same_title", "two_titles"])
def test_a_page_with_several_jobs_gives_no_text_and_no_link(monkeypatch, nodes):
    """Which opening is the job is not known, so nothing of the page is saved or scored."""
    page_url = ACME + "/job/data-engineer/team-page-4711"
    label, url, shown, row, pages, employer = described(monkeypatch, {page_url: openings(*nodes)}, [page_url], **ACME_JOB)
    assert row["description_state"] != "FULL_JD" and not shown.get("description_source")
    assert pages == employer == [] and label != BUTTON and url == ALERT


def test_one_text_on_two_postings_gives_the_description_and_no_button(monkeypatch):
    """Both pages say the same words: the text is this job's, but which page is the job is not known."""
    other = COSTAR.replace("446718847163", "446718847999")
    label, url, shown, row, pages, employer = described(monkeypatch, {COSTAR: costar(), other: costar()}, [COSTAR, other], **COSTAR_JOB)
    assert row["description_state"] == "FULL_JD" and shown["description_source"] == "copy_several_jobs"
    assert label != BUTTON and url == ALERT and pages == [COSTAR] and employer == []
    assert card_note(shown) == ("Description from the company site, where more than one posting has this text: "
                                f"[open page]({COSTAR}) (not verified)")


def test_a_page_known_to_open_a_gate_does_not_hide_the_valid_posting(monkeypatch):
    """Another record saw one of the two pages open a membership page: one posting remains, and it is kept."""
    gated = COSTAR.replace("446718847163", "446718847999")
    for first, second in ((gated, COSTAR), (COSTAR, gated)):
        with recovery(monkeypatch, [job(**COSTAR_JOB), job(2, url=gated, source="otherfeed")]):
            store_gate("job2")
            run(World({ALERT: httpx.Response(403), COSTAR: costar(), gated: costar()}, hits=[first, second]))
            shown = snapshot_card("job1")
            assert saved_links() == [COSTAR] and shown["description_page_url"] == first     # the page that gave the text
            target = select_job_open_target(shown)
            assert (target.label, target.url) == (BUTTON, COSTAR)


def test_only_gated_pages_give_no_link(monkeypatch):
    with recovery(monkeypatch, [job(**COSTAR_JOB), job(2, url=COSTAR, source="otherfeed")]):
        store_gate("job2")
        run(World({ALERT: httpx.Response(403), COSTAR: costar()}, hits=[COSTAR]))
        assert loaded("job1")["description_state"] == "FULL_JD" and page_of_description() == COSTAR     # kept, never offered
        assert saved_links() == [] and select_job_open_target(snapshot_card("job1")).url != COSTAR


# ---------------------------------------------------------- every description keeps the page it came from

def page_of_description():
    with database.get_connection() as connection:
        if not database.table_exists(connection, "company_page_links"):
            return None
        row = connection.execute("SELECT url FROM company_page_links WHERE record_key = 'job1'").fetchone()
        return row and row[0]


STEP = "https://www.careercopies.test/job/lead-data-engineer-enterprise-platforms-raymond-james_9"


@pytest.mark.parametrize("pages,hits,fields,expected", [
    (lambda: {ALERT: page()}, [], dict(title=TITLE, company=COMPANY, location=REMOTE_US), ALERT),
    (careers_pages, [], dict(title=TITLE, company=COMPANY, location=REMOTE_US), CAREERS_POST),
    (verified_ats_site, [], dict(title=TITLE, company=COMPANY, location=REMOTE_US), ATS_POST),
    (lambda: {ALERT: httpx.Response(403), COSTAR: costar()}, [COSTAR], COSTAR_JOB, COSTAR),
    (lambda: {ALERT: httpx.Response(403), COPY: copy_page()}, [COPY], {}, COPY),
    (lambda: {ALERT: httpx.Response(403), STEP: copy_page()}, [STEP], {}, STEP)],
    ids=["alert", "careers_site", "job_board", "company_page", "built_in", "other_site"])
def test_every_source_saves_the_page_of_its_description(monkeypatch, pages, hits, fields, expected):
    with recovery(monkeypatch, [job(**fields)]):
        run(World(pages(), hits=hits))
        assert loaded("job1")["description_state"] == "FULL_JD" and page_of_description() == expected
        shown = snapshot_card("job1")
        assert shown["description_page_url"] == expected
        bare = {**shown, **dict.fromkeys(("apply_url", "official_job_url", "resolved_candidate_url", "employer_page_url", "company_page_url"))}
        assert select_job_open_target(bare).url == expected             # never without a link


def test_a_new_description_without_a_page_clears_the_old_one(monkeypatch):
    with recovery(monkeypatch, [job()]):
        run(World({ALERT: page(**dict(title="Lead Data Engineer - Enterprise Platforms"))}))
        with database.get_connection() as connection:
            save_link(connection, "job1", COSTAR)
            save_link(connection, "job1", None)
        assert page_of_description() is None


def test_a_private_alert_link_is_not_saved_as_the_page():
    found = read_page(ACME + "/job/133829")
    assert source_address(found) == ACME + "/job/133829"
    for private in ("https://www.ziprecruiter.com/ekm/AAGsynthetic", "", "about:blank"):
        assert source_address(replace(found, final_url=private)) is None, private


def test_a_pasted_description_has_no_page(monkeypatch):
    shown = [dict(record_key="job1", description_source="copy_company", manual_description_active=True)]
    with recovery(monkeypatch, [job()]):
        with database.get_connection() as connection:
            save_link(connection, "job1", COSTAR)
            attach_links(connection, shown)
    assert "description_page_url" not in shown[0] and "company_page_url" not in shown[0]


# ------------------------------------------------------- work that ends early: put off, refused or failed

PAUSED = "acmeanalytics1.wd5.myworkdayjobs.com"
FOUND = "https://careers.acmeanalytics1.com/job/senior-data-engineer/133829"


def test_a_page_read_before_a_needed_site_pauses_keeps_its_link(world):
    """The job is put off: no attempt, no retry time and no finished search is written, only the link."""
    web = Web(limited=[PAUSED], pages={FOUND: posting("Senior Data Engineer", "Acme Analytics 1")},
              hits=[FOUND, f"https://{PAUSED}/en-US/careers/job/Remote/Senior-Data-Engineer_R83"])
    job_1 = new_job(1)
    seed([job_1])
    with database.get_connection() as connection:       # its description is complete: only the link is wanted
        connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = 'job1'", [OWN_TEXT])
    result = world(web)
    assert result.rate_limit_deferred == 1 and attempt("job1") is None and pending("job1") is None
    assert len(planned()[0]) == 1 and saved_links() == [FOUND]
    shown = dict(record_key="job1", source="bebee", apply_url="https://bebee.com/us/jobs/x--1", company_name="Acme Analytics 1",
                 title="Senior Data Engineer", location="Remote")
    with database.get_connection() as connection:       # reloaded as the Jobs page does
        attach_links(connection, [shown])
    target = select_job_open_target(shown)
    assert (target.label, target.url) == (BUTTON, FOUND)


@pytest.mark.parametrize("status", [RATE_LIMIT_DEFERRED, "policy_skipped"])
def test_a_save_that_writes_no_attempt_still_writes_the_link(monkeypatch, status):
    with recovery(monkeypatch, [job()]):
        record = dict(loaded("job1"), employer_pages=[ACME + "/job/133829"], original_alert_withheld=status != RATE_LIMIT_DEFERRED)
        result = replace(existing_description_result(record), status=status)
        assert save_enrichment_attempt(record, result, status=status) is None
        assert attempt("job1") is None and saved_links() == [ACME + "/job/133829"]


def test_a_failure_after_the_page_was_read_keeps_its_link(monkeypatch):
    def fails(*args, **kwargs):
        raise RuntimeError("made-up failure")
    monkeypatch.setattr("src.enrich_jobs.verify_known_official_candidate", fails)
    monkeypatch.setattr("src.enrichment.readable_copies.read_copy", fails)
    world_ = World({COSTAR: costar(), ALERT: page()}, hits=[COSTAR])
    with recovery(monkeypatch, [job(**COSTAR_JOB)]):
        monkeypatch.setattr("src.enrich_jobs.public_search_concluded", fails)
        run(world_)
        assert attempt("job1")["status"] == "fetch_error" and saved_links() == [COSTAR]


# ------------------------------------------------------------- pages saved before J-40 keep the J-35 rules

def test_an_earlier_description_page_still_needs_one_postings_address():
    """Nothing was kept about an old page except its address, so the address must still name one posting."""
    old = dict(card(description_source="copy_company"), apply_url="https://bebee.com/us/jobs/x--1", source="bebee")
    for general in ("/jobs/benefits-2026", "/jobs/top-10", "/offices/92101", "/team/our-opening",
                    "/careers/data-engineer/team", "/jobs/data-engineer/benefits"):
        assert select_job_open_target(dict(old, company_page_url=ACME + general)).label != BUTTON, general
        assert select_job_open_target(dict(old, employer_page_url=ACME + general)).url == ACME + general, general
    assert select_job_open_target(dict(old, company_page_url=ACME + "/job/data-engineer/133829")).label == BUTTON


def card(**fields):
    return dict(source="ziprecruiter", apply_url=None, company_name="Acme Analytics", title="Data Engineer", location="Remote", **fields)


OTHER = "https://www.careercopies.test/job/data-engineer-acme_90349955"


@pytest.mark.parametrize("source,url", [
    ("copy_other", OTHER), ("copy_builtin", "https://www.builtinsf.com/job/data-engineer/7239437"),
    ("copy_dice", "https://www.dice.com/job-detail/01234567-89ab-cdef-0123-456789abcdef")])
def test_a_job_whose_description_was_read_from_a_page_always_has_a_link(source, url):
    target = select_job_open_target(card(description_source=source, company_page_url=url))
    assert (target.label, target.url) == (SOURCE_BUTTON, url)
    alert = dict(card(description_source=source, company_page_url=url), apply_url="https://bebee.com/us/jobs/x--1", source="bebee")
    assert select_job_open_target(alert).url == "https://bebee.com/us/jobs/x--1"        # a copy never goes before the alert


def test_the_description_source_is_no_form_sign_in_or_private_link():
    for url in (OTHER + "/apply", OTHER + "#/login", OTHER + "?mode=apply", "https://www.careercopies.test/", "http://www.careercopies.test/job/1",
                "https://www.clearancejobs.com/jobs/1/x", "https://www.ziprecruiter.com/ekm/AAGsynthetic", GATE):
        assert select_job_open_target(card(description_source="copy_other", description_page_url=url)).url is None, url


def test_a_built_in_copy_saves_its_address(monkeypatch):
    world = World({ALERT: httpx.Response(403), COPY: copy_page()}, hits=[COPY])
    with recovery(monkeypatch, [job()]):
        run(world)
        shown = snapshot_card("job1")
        assert (shown["description_source"], shown["description_page_url"]) == ("copy_builtin", COPY)
        assert select_job_open_target(dict(shown, apply_url=None)).url == COPY
        assert card_note(shown) is None        # its own "Description from Built In" note stays
