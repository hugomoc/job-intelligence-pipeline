"""J-21: a hybrid or on-site Ashby job is not saved as remote (user approval, December 30, 2026).

Ashby marks a hybrid job "TELECOMMUTE" in its JobPosting data; the page's own data for the posting
says workplaceType "Hybrid". The work type now comes from there. Which alert a posting belongs to
is still decided with the JobPosting data, as before. The real daily batch, matching, save and Jobs
page rows, over invented companies and pages; no network and a scratch database.
"""
from __future__ import annotations

import json

import httpx
import pytest

from src import database, enrich_jobs
from src.enrichment import ats, employer_careers
from src.enrichment.job_description import create_http_client, extract_job_description_from_html
from src.repositories import recommendation_repository as repo
from src.test_duplicate_jobs import RESUME, add, db, isolated_db, rule_matches, snapshot  # noqa: F401 (fixtures)
from src.test_host_pauses import Web
from src.test_location_order import _resume
from src.test_p16_independent_budgets import FULL_TEXT
from src.ui import daily_workflow_service as service

COMPANY, TITLE = "Fernhollow Labs", "Senior Data Engineer"
ID, OTHER_ID = "5d0c7a52-1111-4abc-8def-0123456789ab", "77777777-2222-4abc-8def-0123456789ab"
URL = f"https://jobs.ashbyhq.com/fernhollowlabs/{ID}"
BOSTON = ("Boston", "Massachusetts")
OLD_BOSTON = "Boston, Massachusetts, United States; Remote - United States"


def page(kind="Hybrid", *, place=BOSTON, others=(), telecommute=True, posting_id=ID, board=None, app_data=True):
    """One Ashby posting page: the JobPosting data and the page's own ``window.__appData``."""
    city, state = place
    ld = {"@context": "https://schema.org", "@type": "JobPosting", "title": TITLE, "description": FULL_TEXT,
          "identifier": {"@type": "PropertyValue", "name": COMPANY, "value": ID},
          "hiringOrganization": {"@type": "Organization", "name": COMPANY},
          "jobLocation": {"@type": "Place", "address": {
              "@type": "PostalAddress", "addressLocality": city, "addressRegion": state, "addressCountry": "United States"}}}
    if telecommute:
        ld |= {"jobLocationType": "TELECOMMUTE",
               "applicantLocationRequirements": {"@type": "Country", "name": "United States"}}
    posting = {"id": posting_id, "title": TITLE, "locationName": city, "secondaryLocationNames": list(others)}
    if kind is not None:
        posting["workplaceType"] = kind
    data = {"organization": {"name": COMPANY}, "posting": posting, "jobBoard": board}
    script = f"<script>\n window.__appData = {json.dumps(data)};\n start();</script>" if app_data else ""
    return (f'<html><head><title>{TITLE} @ {COMPANY}</title><script type="application/ld+json">{json.dumps(ld)}</script>'
            f"{script}</head><body><h1>{TITLE}</h1></body></html>")


@pytest.fixture
def world(db, monkeypatch, tmp_path):  # noqa: F811
    """The daily batch with only the network replaced; the resume names San Diego."""
    monkeypatch.setenv("TAVILY_API_KEY", "test-only-key")
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    monkeypatch.delenv("PUBLIC_SEARCH_PROVIDER", raising=False)
    monkeypatch.setattr(enrich_jobs.time, "sleep", lambda _: None)
    monkeypatch.setattr(service, "checkpoint_path", lambda: tmp_path / "cursor")
    monkeypatch.setattr(service, "refresh_rule_matches", lambda: 0)
    monkeypatch.setattr("src.enrichment.official_job_resolver.fetch_dynamic_job_description", lambda url: None)
    monkeypatch.setattr("src.candidate_location._active_resume_text",
                        lambda resume_hash, *args: _resume("San Diego, CA 92101") if resume_hash else None)
    for cache in (ats.ATS_DISCOVERY_CACHE, employer_careers.CAREERS_CACHE):
        cache.clear()
    enrich_jobs.initialize_enrichment_tables()

    def run(html, *alerts, url=URL):
        for number, place in enumerate(alerts):
            add(f"alert{number}", COMPANY, TITLE, place, source=("builtin", "ziprecruiter")[number])
        web = Web(pages={url: html}, hits=[url])

        def client(*args, **kwargs):
            made = create_http_client()
            made._transport, made._mounts = httpx.MockTransport(web), {}
            return made
        monkeypatch.setattr(service, "create_http_client", client)
        service.run_description_enrichment(resume_hash=RESUME, search_request_limit=100)
        with database.get_connection() as connection:
            return connection.execute("""SELECT official_url_status, official_resolved_location, resolved_candidate_location
                FROM job_enrichment_attempts ORDER BY record_key""").fetchall()
    return run


def shown():
    job, = snapshot()
    return job["work_type"], job["work_location"], job["far_from_home"]


def to_score():
    rule_matches("alert0")
    return {job["record_key"] for job in repo.load_candidate_jobs(RESUME, None, 100, 0, reuse_any_model=True)}


# ---------------------------------------------------------------- the page decides the work type
@pytest.mark.parametrize("telecommute", [True, False])
@pytest.mark.parametrize("kind, label", [("Hybrid", "Hybrid"), ("OnSite", "On-site")])
def test_hybrid_and_on_site_are_saved_and_shown_as_such(world, kind, label, telecommute):
    (status, official, read), = world(page(kind, telecommute=telecommute), "Boston, MA")
    assert status == "MATCHED_UNVERIFIED" and official == read
    assert official.startswith(f"Boston, Massachusetts, United States ({label})") and "Remote" not in official
    assert shown() == (label, "Boston, MA", True)


@pytest.mark.parametrize("telecommute, saved", [
    (True, OLD_BOSTON), (False, "Boston, Massachusetts, United States; Remote")])
def test_remote_is_saved_as_remote(world, telecommute, saved):
    (_, official, read), = world(page("Remote", telecommute=telecommute), "Boston, MA")
    assert official == read == saved
    assert shown()[0] == "Remote" and shown()[2] is False


@pytest.mark.parametrize("html", [
    page(None), page(""), page("Somewhere new"), page(app_data=False), page().replace("window.__appData = {", "window.__appData = {,"),
], ids=["not stated", "empty", "unknown word", "no page data", "broken page data"])
def test_without_a_known_workplace_type_nothing_changes(world, html):
    (_, official, read), = world(html, "Boston, MA")
    assert official == read == OLD_BOSTON
    assert shown()[0] == "Remote"


@pytest.mark.parametrize("html", [
    page("Hybrid", posting_id=OTHER_ID),
    page(None, board={"jobPostings": [{"id": OTHER_ID, "title": TITLE, "workplaceType": "Hybrid",
                                       "locationName": "Chicago", "secondaryLocationNames": ["Denver"]}]}),
], ids=["the page's posting is another one", "another job in a list"])
def test_another_jobs_data_is_never_read(world, html):
    (_, official, read), = world(html, "Boston, MA")
    assert official == read == OLD_BOSTON


def test_the_other_locations_of_the_posting_are_saved(world):
    (_, official, _), = world(page(others=["New York City", "boston", "Chicago"]), "Boston, MA")
    assert official == ("Boston, Massachusetts, United States (Hybrid); New York City (Hybrid); Chicago (Hybrid); "
                        "United States")
    assert shown()[0] == "Hybrid"


def test_the_application_address_is_the_same_posting():
    result = extract_job_description_from_html(URL, URL + "/application?utm_source=x", 200, page())
    assert result.stated_location == "Boston, Massachusetts, United States (Hybrid); United States"
    assert result.resolved_location == OLD_BOSTON                 # what alerts are compared with


def read(html, url=URL):
    return extract_job_description_from_html(url, url, 200, html)


def test_a_further_location_that_says_remote_keeps_its_own_type():
    """The posting then offers remote itself, so it is not hidden."""
    location = read(page(others=["Remote (US)"])).stated_location
    assert location == "Boston, Massachusetts, United States (Hybrid); Remote (US); United States"


def test_a_page_without_an_address_uses_the_name_ashby_shows():
    html = page().replace('"jobLocation"', '"noLocation"')
    assert read(html).stated_location == "Boston (Hybrid); United States"


def test_job_posting_data_of_another_job_gives_no_place():
    html = page().replace(f'"value": "{ID}"', f'"value": "{OTHER_ID}"')
    assert OTHER_ID in html and read(html).stated_location is None


def test_a_hybrid_job_abroad_keeps_its_country(world):
    """An alert of only "Remote" also matches a posting abroad, and its countries are saved (December 23)."""
    html = page(place=("Leeds", "England")).replace("United States", "United Kingdom")
    (status, official, _), = world(html, "Remote")
    assert status == "MATCHED_UNVERIFIED"
    assert official == "Leeds, England, United Kingdom (Hybrid); United Kingdom (countries: United Kingdom)"
    assert shown()[0] == "Hybrid"


def test_the_job_board_search_reads_the_same_work_type(monkeypatch):
    from types import SimpleNamespace
    from src.ats_search import boards
    listing = boards.Listing("ashby", "fernhollowlabs", ID, URL, TITLE, "", "", "", "")
    reader = SimpleNamespace(page=lambda site, url: (read(page(), url), ""))
    assert boards._from_page(reader, listing).location == "Boston, Massachusetts, United States (Hybrid); United States"


# ---------------------------------------------------------------- the existing rules then decide
def test_a_hybrid_job_in_new_york_is_hidden_and_not_scored(world):
    (_, official, _), = world(page(place=("New York", "New York")), "New York, NY")
    assert official == "New York, New York, United States (Hybrid); United States"
    assert shown() == ("Hybrid", "New York, NY", True)
    assert to_score() == set()


def test_a_hybrid_job_near_san_diego_stays(world):
    world(page(place=("San Diego", "California")), "San Diego, CA")
    job, = snapshot()
    assert (job["work_type"], job["work_group"], job["far_from_home"]) == ("Hybrid", "hybrid_local", False)
    assert to_score() == {"alert0"}


# ---------------------------------------------------------------- the match with an alert is as before
@pytest.mark.parametrize("kind", ["Hybrid", "OnSite", "Remote", None])
@pytest.mark.parametrize("alert", ["Remote", "Remote - US", "United States", "Austin, TX", "New York, NY (Remote)"])
def test_every_alert_that_matched_still_matches(world, kind, alert):
    """An on-site label or a missing "Remote" would refuse these alerts on a guessed board."""
    (status, official, _), = world(page(kind), alert)
    assert status == "MATCHED_UNVERIFIED"
    assert ("Remote" in official) is (kind in ("Remote", None))


def test_an_alert_that_did_not_match_still_does_not(world):
    """The page also names Austin, but the JobPosting data that decides the match does not."""
    (status, official, _), = world(page(telecommute=False, others=["Austin"]), "Austin, TX")
    assert status != "MATCHED_UNVERIFIED" and official is None


@pytest.mark.grouping_off
@pytest.mark.parametrize("kind", ["Hybrid", None])
def test_two_alerts_for_one_posting_stay_one_job(world, kind):
    rows = world(page(kind), "Austin, TX", "Denver, CO")
    assert [row[0] for row in rows] == ["MATCHED_UNVERIFIED"] * 2
    assert len(repo.load_all_jobs(RESUME)) == 1


# ---------------------------------------------------------------- other job sites
@pytest.mark.parametrize("url", ["https://jobs.lever.co/fernhollowlabs/" + ID, "https://careers.fernhollow.example/jobs/" + ID,
                                 "https://jobs.ashbyhq.com.fernhollow.example/fernhollowlabs/" + ID])
def test_other_job_sites_are_read_as_before(url):
    result = extract_job_description_from_html(url, url, 200, page())
    assert result.resolved_location == OLD_BOSTON
    assert getattr(result, "stated_location", None) is None


# ---------------------------------------------------------------- the list of jobs already saved
def test_the_list_names_the_saved_jobs_and_changes_nothing(world, capsys):
    from scripts.list_ashby_remote_jobs import main
    world(page(None), "Austin, TX", "Denver, CO")
    add("away", "Another Company", TITLE, "Remote")
    with database.get_connection() as connection:
        for key, url, location in (("away", URL.replace("ashbyhq", "example"), OLD_BOSTON),
                                   ("only", URL.replace(ID, OTHER_ID), "Remote - United States")):
            connection.execute("""INSERT INTO job_enrichment_attempts (record_key, source, requested_url, status,
                description_word_count, attempt_count, last_attempted_at, final_url, official_resolved_location)
                VALUES (?, 'builtin', ?, 'enriched', 260, 1, now(), ?, ?)""", [key, url, url, location])
        connection.execute("INSERT INTO application_status VALUES ('alert1', 'applied', now())")
    before = database.DATABASE_PATH.read_bytes()
    assert main(["--database", str(database.DATABASE_PATH)]) == 0
    said = capsys.readouterr().out
    assert said.count(f"saved: {OLD_BOSTON}") == 2 and said.count(URL) == 2 and "Another Company" not in said
    assert "Saved jobs listed: 2 (1 new, 0 of those with a score)" in said
    assert "correct all of them: 1\n" in said and "new ones only: 1\n" in said
    assert database.DATABASE_PATH.read_bytes() == before


def test_the_list_needs_an_existing_database(tmp_path, capsys):
    from scripts.list_ashby_remote_jobs import main
    assert main(["--database", str(tmp_path / "none.duckdb")]) == 1
    assert not list(tmp_path.iterdir()) and "not found" in capsys.readouterr().err
