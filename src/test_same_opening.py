"""J-40, final correction: title, number and description of one opening, the description's real page,
and no private link from a listing service. Synthetic pages only; nothing here contacts a live site.
"""
import json

import httpx
import pytest

from src import database
from src.enrichment.jsearch_copies import _save, decide
from src.test_company_pages import COSTAR, COSTAR_JOB, costar
from src.test_employer_page_link import ACME, ACME_JOB, BUTTON, described, page_of_description, read_html, saved_links
from src.test_r01_employer_first_recovery import ALERT, FULL_JD, World, recovery, run, snapshot_card, store_gate
from src.test_readable_copies import job
from src.ui.job_links import select_job_open_target

NURSE = "Registered nurse for the night ward. " + FULL_JD * 2
OTHER = "Another team and another requisition. " + FULL_JD * 2


def opening(title="Data Engineer", number=None, url=None, text=FULL_JD, company="Acme Analytics"):
    return {"@type": "JobPosting", "title": title, "hiringOrganization": {"@type": "Organization", "name": company},
            "jobLocationType": "TELECOMMUTE", "applicantLocationRequirements": {"@type": "Country", "name": "US"},
            **({"description": text} if text else {}), **({"url": url} if url else {}),
            **({"identifier": {"@type": "PropertyValue", "value": number}} if number else {})}


def listing(*nodes, body=""):
    return f'<h1>Data Engineer</h1>{body}<script type="application/ld+json">{json.dumps(nodes)}</script>'


def read(address, *nodes, body=""):
    return read_html(ACME + address, listing(*nodes, body=body))


def no_opening(result, listed=2):
    """Nothing of any opening: no text to save or score, and no title or number of one of them."""
    return (result.status, result.description, result.resolved_job_id, result.postings_listed) == ("no_description", "", None, listed)


# ------------------------------------------------------------------------ A. one opening gives everything

@pytest.mark.parametrize("bound", [dict(number="12345"), dict(url=ACME + "/job/12345")], ids=["number", "address"])
@pytest.mark.parametrize("reverse", [False, True])
def test_an_opening_without_text_never_gets_the_text_of_another(bound, reverse):
    nodes = [opening(text=None, **bound), opening("Registered Nurse", "67890", text=NURSE)]
    ward = f'<div class="job-description">{NURSE}</div>'
    for body in ("", ward):             # the visible text of a page with two openings is nobody's either
        result = read("/job/12345", *(reversed(nodes) if reverse else nodes), body=body)
        assert (result.status, result.description, result.resolved_title) == ("no_description", "", "Data Engineer")


def test_an_only_opening_without_text_in_its_data_still_uses_the_visible_text():
    result = read("/job/12345", opening(text=None, number="12345"), body=f'<div class="job-description">{FULL_JD}</div>')
    assert result.status == "enriched" and result.resolved_job_id == "12345"


@pytest.mark.parametrize("name", ["opportunity", "gh_jid", "guid", "ref", "s"])
def test_two_openings_on_one_path_are_told_apart_by_their_parameter(name):
    nodes = [opening(url=f"{ACME}/jobs/open?{name}=1"), opening("Data Engineer II", url=f"{ACME}/jobs/open?{name}=2", text=OTHER)]
    for number, title, text in ((1, "Data Engineer", FULL_JD), (2, "Data Engineer II", OTHER)):
        result = read(f"/jobs/open?{name}={number}", *nodes)
        assert result.resolved_title == title and result.description.startswith(text[:30])
    assert no_opening(read("/jobs/open", *nodes)) and no_opening(read(f"/jobs/open?{name}=3", *nodes))


def test_an_address_without_the_number_is_not_the_page_with_one():
    nodes = [opening(url=ACME + "/jobs/open"), opening("Data Engineer II", url=ACME + "/jobs/open?opportunity=2", text=OTHER)]
    assert no_opening(read("/jobs/open?opportunity=1", *nodes))
    assert read("/jobs/open?opportunity=2", *nodes).resolved_title == "Data Engineer II"


@pytest.mark.parametrize("name", ["utm_campaign", "utm_content", "campaign", "gclid", "ref", "gh_src", "source", "campaign_id", "trackingId", "jobsource"])
def test_a_marketing_parameter_is_never_a_job_number(name):
    nodes = [opening(number="12345"), opening("Data Analyst", "67890", text=OTHER)]
    assert no_opening(read(f"/teams/data?{name}=12345", *nodes))


@pytest.mark.parametrize("address", ["/job/12345", "/jobs/open?opportunity=12345", "/careers?gh_jid=12345", "/x?reqId=12345&utm_campaign=67890",
                                     "/job-12345-data-engineer"])
def test_a_job_number_in_the_address_still_names_the_opening(address):
    result = read(address, opening("Data Analyst", "67890", text=OTHER), opening(number="12345"))
    assert (result.status, result.resolved_title, result.resolved_job_id) == ("enriched", "Data Engineer", "12345")
    assert "Another team" not in result.description


def test_one_number_for_every_opening_is_the_companys_number():
    nodes = [opening(number="4711x"), opening("Registered Nurse", "4711x", text=NURSE)]
    assert no_opening(read("/company/4711x", *nodes)) and no_opening(read("/teams/data", *nodes))


@pytest.mark.parametrize("nodes", [
    [opening(number="12345")] * 3, [opening()] * 2, [opening(number="12345"), opening()],
    [opening(number="12345", url=ACME + "/job/12345/austin"), opening(number="12345", url=ACME + "/job/12345/boston")]],
    ids=["same_number", "same_title", "number_and_bare", "one_for_each_place"])
def test_one_opening_that_is_repeated_is_still_read(nodes):
    result = read("/teams/data", *nodes)
    assert result.status == "enriched" and result.resolved_title == "Data Engineer" and result.postings_listed == 1


def test_an_alert_link_that_opens_several_openings_saves_nothing(monkeypatch):
    with recovery(monkeypatch, [job(**ACME_JOB)]):
        run(World({ALERT: listing(opening(number="12345"), opening("Registered Nurse", "67890", text=NURSE))}))
        assert page_of_description() is None and "night ward" not in str(snapshot_card("job1").get("description"))


# --------------------------------------------------------------- B. the page that really supplied the text

def test_another_page_on_the_button_never_replaces_the_descriptions_page(monkeypatch):
    gated = COSTAR.replace("446718847163", "446718847999")
    with recovery(monkeypatch, [job(**COSTAR_JOB), job(2, url=gated, source="otherfeed")]):
        store_gate("job2")
        run(World({ALERT: httpx.Response(403), COSTAR: costar(), gated: costar()}, hits=[gated, COSTAR]))
        assert page_of_description() == gated and saved_links() == [COSTAR]
        shown = snapshot_card("job1")
        target = select_job_open_target(shown)
        assert (target.label, target.url) == (BUTTON, COSTAR) and page_of_description() == gated
        assert gated not in str((target, shown.get("description_note")))


# ------------------------------------------------------------------- C. no private link from a listing service

PRIVATE = "https://www.ziprecruiter.com/ekm/AAGsynthetic-private-token"


@pytest.mark.parametrize("link", [PRIVATE, "https://careers.acmeanalytics.com/job/12345"])
def test_a_jsearch_application_link_is_neither_saved_nor_called_the_page(monkeypatch, link):
    found = dict(job_title="Lead Data Engineer - Enterprise Platforms", employer_name="Raymond James", job_city="", job_state="",
                 job_country="US", job_location="United States", job_is_remote=True, job_publisher="ZipRecruiter",
                 job_description=FULL_JD, job_apply_link=link, job_google_link=link, apply_options=[{"apply_link": link}])
    with recovery(monkeypatch, [job()]):
        from src.test_p16_independent_budgets import loaded
        run(World({ALERT: httpx.Response(403)}))
        record = loaded("job1")
        decision = decide(record, [dict(found, job_title=record["title"], employer_name=record["company_name"])])
        assert decision.result is not None and decision.result.final_url is None
        assert _save(record, decision, [dict(found)])
        with database.get_connection() as connection:
            tables = [name for name, in connection.execute("SELECT '\"' || table_schema || '\".\"' || table_name || '\"' FROM information_schema.tables WHERE table_type = 'BASE TABLE'").fetchall()]
            everything = str([connection.execute(f"SELECT * FROM {name}").fetchall() for name in tables])
        assert link not in everything and page_of_description() is None
        assert loaded("job1")["description_state"] == "FULL_JD"


# ------------------------------------------------- independent review, January 1: employer, number, private link

def nameless(**given):
    node = opening(**given)
    del node["hiringOrganization"]
    return node


@pytest.mark.parametrize("other", [dict(), dict(number="12345"), dict(url=ACME + "/job/12345")], ids=["bare", "same_number", "same_address"])
@pytest.mark.parametrize("reverse", [False, True])
def test_another_employers_opening_with_the_same_title_is_another_opening(other, reverse):
    nodes = [opening(number="12345", url=ACME + "/job/12345", text=None), opening(text=NURSE, company="Other Health", **other)]
    result = read("/job/12345", *(reversed(nodes) if reverse else nodes))
    assert result.status == "no_description" and not result.description and result.resolved_company != "Other Health"


@pytest.mark.parametrize("name", ["Acme Analytics", "Acme Analytics, Inc.", "ACME ANALYTICS LLC"])
def test_an_equivalent_employer_name_is_the_same_employer(name):
    result = read("/job/12345", opening(number="12345", text=None), opening(company=name))
    assert result.status == "enriched" and result.resolved_job_id == "12345"


@pytest.mark.parametrize("reverse", [False, True])
def test_a_missing_employer_neither_contradicts_nor_proves(reverse):
    def both(*nodes):
        return read("/job/12345", *(reversed(nodes) if reverse else nodes))
    assert both(opening(number="12345", text=None), nameless(text=NURSE)).status == "no_description"        # title alone
    assert both(opening(number="12345", text=None), nameless(number="12345")).status == "enriched"          # same number
    assert no_opening(read("/teams/data", nameless(text=NURSE), nameless(text=OTHER)))
    assert read("/teams/data", nameless(), nameless()).postings_listed == 1                                  # same text


@pytest.mark.parametrize("reverse", [False, True])
def test_a_text_that_fits_two_openings_is_given_to_neither(reverse):
    nodes = [opening(number="12345", text=None), opening(number="67890", text=None), opening(text=OTHER)]
    assert not read("/job/12345", *(reversed(nodes) if reverse else nodes)).description
    nodes = [nameless(number="12345", text=None), opening(number="12345"), opening(number="12345", text=NURSE, company="Other Health")]
    assert not read("/job/12345", *(reversed(nodes) if reverse else nodes)).description


def page(query, number=None, source="jobposting_json_ld", site=ACME + "/jobs/open"):
    from types import SimpleNamespace
    return SimpleNamespace(final_url=site + query, resolved_job_id=number, resolved_job_id_source=source if number else None)


GREENHOUSE = "https://boards.greenhouse.io/acme/jobs/4567890"


@pytest.mark.parametrize("pages,count", [
    ([page("?ref=1", "1111"), page("?ref=2", "2222")], 2),
    ([page("?ref=1", "1111"), page("?ref=2", "1111")], 1),                              # one job seen through two links
    ([page("?ref=1", "r-1111"), page("?ref=2", "R-1111 ")], 1),
    ([page("?utm_source=a"), page("?utm_source=b"), page("")], 1),                      # no number: tracking still ignored
    ([page("?ref=1", "1111"), page("?ref=2")], 1),
    ([page("?ref=1", "1111"), page("?ref=2"), page("?ref=3", "2222")], 2),
    ([page("?ref=1", "1111"), page("?ref=2", "2222", "other_data")], 2),
    ([page("?opportunity=1"), page("?opportunity=2")], 2),
    ([page("", "4567890", "api", GREENHOUSE), page("?gh_src=x", "REQ-9", site=GREENHOUSE)], 1),   # two kinds of number
    ([page("", "REQ-8", site=GREENHOUSE), page("?gh_src=x", "REQ-9", site=GREENHOUSE)], 2)])
def test_requisition_numbers_go_before_the_address(pages, count):
    from itertools import permutations
    from src.enrichment.company_pages import different_postings, posting_identity
    for order in permutations(pages):
        identities = [posting_identity(one) for one in order]
        assert len(different_postings(identities)) == count
        assert len(different_postings(json.loads(json.dumps(identities)))) == count


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("second,links", [("2222", 0), ("1111", 1)], ids=["two_requisitions", "one_requisition"])
def test_the_saved_employer_link_follows_the_requisition(monkeypatch, second, links, reverse):
    """Through the run, save, reload and card: two addresses that differ only in a tracking parameter."""
    urls = [f"{ACME}/job/data-engineer?ref={number}" for number in ("1", "2")]
    nodes = [listing(opening(number=number, url=url)) for number, url in zip(("1111", second), urls)]
    hits = urls[::-1] if reverse else urls
    label, url, shown, row, pages, employer = described(monkeypatch, dict(zip(urls, nodes)), hits, **ACME_JOB)
    assert len(employer) == links and (label == BUTTON) == bool(links)
    assert row["description_state"] == "FULL_JD" and pages and pages[0] in urls


@pytest.mark.parametrize("address", ["https://alerts.acmeanalytics.com/ls/click/PRIVATE", "https://go.acmeanalytics.com/track/click/PRIVATE"])
def test_a_click_tracker_is_never_saved_as_the_descriptions_page(monkeypatch, address):
    with recovery(monkeypatch, [job(**dict(ACME_JOB, url=address))]):
        run(World({address: listing(opening(number="12345"))}))
        assert page_of_description() is None
