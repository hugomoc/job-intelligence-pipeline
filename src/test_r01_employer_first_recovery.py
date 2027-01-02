"""R-01: one employer-first recovery order for descriptions and application links.

Employer careers -> employer ATS -> public search -> permitted original alert.

The real planner, batch, resolver, employer/ATS discovery, search budget, circuit
and save run against a scratch database and an httpx.MockTransport. Every request
is recorded in order, so each case asserts an actual request trace. Nothing here
contacts a live provider, a mailbox, a paid API or the production database.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from src import database, enrich_jobs
from src.enrichment import employer_careers as careers
from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats import ATS_DISCOVERY_CACHE
from src.enrichment.public_search import SearchRequestBudget, TAVILY_URL
from src.enrichment.rate_limit_cooldown import LinkedInCooldown
from src.test_daily_workflow_service import disposable_enrichment_database
from src.test_p16_independent_budgets import (
    attempt, daily_selection, loaded, new_job, pending, planned, seed, seed_attempt, seed_pending,
)
from src.repositories.recommendation_repository import (
    load_all_jobs, passes_source_trust_gate, update_application_status,
)
from src.test_p11_deduplication_reuse import groups as posting_groups
from src.test_recommendation_repository import create_review_supporting_tables
from src.test_streamlit_labels import compact_card_app
from src.ui.job_links import select_job_open_target
from src.ui.job_visibility import REVIEW_FILTER_ALL_RELEVANT, filter_jobs_by_review_filter
from src.ui.pending_verification import pending_verification_rows, render_pending_verification

NOW = datetime.now(timezone.utc)
TITLE = "Senior Data Engineer"
COMPANY = "Acme Analytics"
ROOT = "https://acmeanalytics.com/"
CAREERS_SITE = "https://careers.acmeanalytics.com/"
CAREERS_SEARCH = CAREERS_SITE + "search?k=Senior+Data+Engineer&board=12"
CAREERS_POST = CAREERS_SITE + "job/remote/senior-data-engineer/12345"
ATS_API = "https://boards-api.greenhouse.io/v1/boards/acmeanalytics/jobs?content=true"
ATS_POST = "https://job-boards.greenhouse.io/acmeanalytics/jobs/101"
# A tenant that cannot be guessed from the company name: only search finds it.
SEARCH_POST = "https://job-boards.greenhouse.io/acmehq/jobs/202"
ALERT = "https://alerts.jobfeed-one.test/view/1"
LISTING = "https://www.jobfeed-one.test/listing/1"
GATE = "https://www.jobfeed-one.test/upgrade-membership?plan=premium"
LINKEDIN = "https://www.linkedin.com/jobs/view/4400000001/"
FULL_JD = (
    "Responsibilities: design and operate batch and streaming data pipelines, model warehouse tables "
    "in dbt, review SQL for correctness and performance, and partner with analysts. Requirements: five "
    "years of data engineering experience, strong SQL and Python, cloud warehouses such as Snowflake, "
    "orchestration with Airflow, testing data quality, and clear written communication with stakeholders "
    "across product, finance and operations. Benefits: remote work within the United States, health "
    "coverage, retirement matching and a learning budget for courses every year. "
) * 2
# A guessed job board needs a confirmed location: remote in the same country (December 23, 2026).
REMOTE_US = "Remote, US"
PARTIAL_JD = " ".join(["Acme builds modern data products for customers across many regions today."] * 5)


def page(title=TITLE, company=COMPANY, location=REMOTE_US, description=FULL_JD, req=None, extra=""):
    node = {"@context": "https://schema.org", "@type": "JobPosting", "title": title, "description": description,
            "hiringOrganization": {"@type": "Organization", "name": company},
            "jobLocation": {"@type": "Place", "address": {"addressLocality": location}}}
    if req:
        node["identifier"] = {"value": req}
    return f"<title>{title}</title><script type='application/ld+json'>{json.dumps(node)}</script>{extra}"


def redirect(url):
    return httpx.Response(302, headers={"location": url})


def careers_pages(posting=None):
    organization = {"@type": "Organization", "name": COMPANY, "url": ROOT}
    return {
        ROOT: f"<script type='application/ld+json'>{json.dumps(organization)}</script>"
              f"<a href='{CAREERS_SITE}'>Careers</a>",
        CAREERS_SITE: f"<title>{COMPANY} Careers</title><a href='{ROOT}'>Corporate</a><form action='/search'>"
                      "<input type='search' name='k'><input type='hidden' name='board' value='12'></form>",
        CAREERS_SEARCH: f"<title>{COMPANY}</title><a href='{CAREERS_POST}'>{TITLE}</a>",
        CAREERS_POST: posting or page(req="456"),
    }


def ats_pages(posting=None, title=TITLE):
    return {ATS_API: {"jobs": [{"id": 101, "title": title, "absolute_url": ATS_POST,
                                "location": {"name": REMOTE_US}}]},
            ATS_POST: posting or page()}


class World:
    """Synthetic web. ``trace`` is the ordered list of (stage, method, url)."""

    def __init__(self, pages=None, hits=(), alert_hosts=("jobfeed-one.test", "jobfeed-two.test", "linkedin.com",
                                                          "ziprecruiter.com", "ladders.co", "theladders.com")):
        self.pages, self.hits, self.alert_hosts = dict(pages or {}), list(hits), alert_hosts
        self.trace: list[tuple[str, str, str]] = []
        self.searched = False
        self.search_status = 200

    def stage(self, url):
        host = urlsplit(url).hostname or ""
        if url == TAVILY_URL:
            return "search"
        if any(host == name or host.endswith("." + name) for name in self.alert_hosts):
            return "alert"
        if self.searched:
            return "search_result"
        return "ats" if resolver.ats_type_for_url(url) or host.endswith(".workable.com") else "careers"

    def __call__(self, request):
        url = str(request.url)
        stage = self.stage(url)
        self.trace.append((stage, request.method, url))
        if stage == "search":
            self.searched = True
            if self.search_status != 200:
                return httpx.Response(self.search_status, request=request)
            return httpx.Response(200, request=request, json={"results": [
                {"url": hit, "title": TITLE, "content": ""} for hit in self.hits]})
        found = self.pages.get(url)
        if isinstance(found, httpx.Response):
            return httpx.Response(found.status_code, headers=found.headers, content=found.content, request=request)
        if isinstance(found, dict):
            return httpx.Response(200, json=found, request=request)
        if found is None:
            return httpx.Response(404, text="missing", request=request)
        return httpx.Response(200, text=found, headers={"content-type": "text/html"}, request=request)

    @property
    def order(self):
        """Stages in first-request order (repeated requests in one stage collapse)."""
        stages = []
        for stage, _, _ in self.trace:
            if not stages or stages[-1] != stage:
                stages.append(stage)
        return stages

    def urls(self, stage):
        return [url for name, _, url in self.trace if name == stage]


def export_trace(name, world, note=""):
    """Optional evidence export (R01_TRACE_DIR); never used by the assertions."""
    if directory := os.environ.get("R01_TRACE_DIR"):
        Path(directory).mkdir(parents=True, exist_ok=True)
        Path(directory, name + ".json").write_text(json.dumps(dict(
            case=name, note=note, stage_order=world.order,
            requests=[dict(n=n, stage=s, method=m, url=u) for n, (s, m, u) in enumerate(world.trace, 1)]),
            indent=2) + "\n")


@contextmanager
def recovery(monkeypatch, jobs, *, provider=True):
    monkeypatch.setenv("TAVILY_API_KEY", "test-only-key" if provider else "")
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    monkeypatch.delenv("PUBLIC_SEARCH_PROVIDER", raising=False)
    monkeypatch.setattr(resolver, "fetch_dynamic_job_description", lambda url: None)
    clear_caches()
    with disposable_enrichment_database():
        seed(jobs)
        with database.get_connection() as connection:
            connection.execute("DROP TABLE IF EXISTS job_matches")   # the dashboard needs the full tables
        create_review_supporting_tables()
        yield
    clear_caches()


def clear_caches():
    careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()


def alert_job(url=ALERT, n=1, **extra):
    fields = dict(source="jobfeed", company=COMPANY, location=REMOTE_US)
    fields.update(extra)
    return new_job(n, apply_url=url, **fields)


def run(world, record_keys=("job1",), *, budget=5, retry_failed=True, jobs=None, circuit=None, cooldown=None,
        name=None):
    """Plan from the database, process and save, exactly as the daily route does."""
    clear_caches()
    world.searched = False
    jobs = daily_selection(set(record_keys), retry_failed) if jobs is None else jobs
    client = httpx.Client(transport=httpx.MockTransport(world), follow_redirects=True)
    client.search_request_budget = SearchRequestBudget(budget)
    client.linkedin_cooldown = cooldown or LinkedInCooldown()
    with client:
        summary = enrich_jobs.process_enrichment_batch(
            jobs, client, search_circuit=circuit or resolver.PublicSearchCircuit())
    if name:
        export_trace(name, world)
    return SimpleNamespace(jobs=jobs, summary=summary, log="\n".join(summary.log_lines))


def stored(record_key="job1"):
    return loaded(record_key)["description_state"]


def card_job(record_key):
    """The stored row under the dashboard's own field names."""
    job = loaded(record_key)
    return dict(job, enrichment_status=job.get("previous_status"), enrichment_attempted_at=job.get("previous_attempted_at"),
                enrichment_error_message=job.get("previous_error_message"),
                enrichment_attempt_count=job.get("attempt_count"))


def later(record_key="job1", days=8):
    """Move this record's recorded times into the past (a later run, same database)."""
    with database.get_connection() as connection:
        connection.execute("UPDATE job_enrichment_attempts SET last_attempted_at = last_attempted_at - to_days(?),"
                           " official_url_resolved_at = official_url_resolved_at - to_days(?) WHERE record_key = ?",
                           [days, days, record_key])


# ------------------------------------------------------------- A-D: the order
def test_a_careers_success_never_contacts_later_stages(monkeypatch):
    world = World({**careers_pages(), **ats_pages(), ALERT: page()}, hits=[SEARCH_POST])
    with recovery(monkeypatch, [alert_job()]):
        run(world, name="A_careers_success")
        row = attempt("job1")
        assert row["official_url_status"] == "FOUND_VERIFIED" and row["official_job_url"] == CAREERS_POST
        assert stored() == "FULL_JD"
    assert world.order == ["careers"]


def test_b_ats_success_after_a_careers_miss(monkeypatch):
    world = World({**ats_pages(), ALERT: page()}, hits=[SEARCH_POST])
    with recovery(monkeypatch, [alert_job()]):
        run(world, name="B_ats_success")
        assert attempt("job1")["official_url_status"] == "MATCHED_UNVERIFIED"
        assert loaded("job1")["resolved_candidate_url"] == ATS_POST and stored() == "FULL_JD"
    assert world.order == ["careers", "ats"]


def test_c_search_success_never_contacts_the_alert(monkeypatch):
    world = World({SEARCH_POST: page(), ALERT: page()}, hits=[SEARCH_POST])
    with recovery(monkeypatch, [alert_job()]):
        run(world, name="C_search_success")
        assert loaded("job1")["resolved_candidate_url"] == SEARCH_POST and stored() == "FULL_JD"
    assert world.order == ["careers", "ats", "search", "search_result"]
    assert world.urls("alert") == []


def test_d_permitted_alert_is_contacted_last_and_only_after_search(monkeypatch):
    world = World({ALERT: page()})
    with recovery(monkeypatch, [alert_job()]):
        run(world, name="D_alert_last")
        assert attempt("job1")["official_url_status"] == "OFFICIAL_NOT_FOUND" and stored() == "FULL_JD"
    assert world.order == ["careers", "ats", "search", "alert"]
    assert world.urls("alert") == [ALERT]


# -------------------------------------------------- E, F: protected destinations
@pytest.mark.parametrize("name, url", [
    ("email_tracker", "https://www.ziprecruiter.com/km/AAsynthetic"),
    ("email_tracker_ekm", "https://www.ziprecruiter.com/ekm/AAsynthetic"),
    ("membership", GATE),
    ("sign_in", "https://www.jobfeed-one.test/login?next=/listing/1"),
    ("application_form", "https://www.jobfeed-one.test/jobs/1/apps/new"),
])
def test_e_protected_alert_never_suppresses_earlier_stages(monkeypatch, name, url):
    world = World({SEARCH_POST: page()}, hits=[SEARCH_POST])
    with recovery(monkeypatch, [alert_job(url)]):
        run(world, name="E_protected_" + name)
        assert loaded("job1")["resolved_candidate_url"] == SEARCH_POST and stored() == "FULL_JD"
    assert world.order == ["careers", "ats", "search", "search_result"]


@pytest.mark.parametrize("url", [GATE, "https://www.jobfeed-one.test/login?next=/listing/1",
                                 "https://www.ziprecruiter.com/km/AAsynthetic"])
def test_e_unresolved_protected_alert_records_the_policy_without_a_failed_attempt(monkeypatch, url):
    world = World({url: page()})
    with recovery(monkeypatch, [alert_job(url)]):
        run(world)
        row = attempt("job1")
        assert (row["status"], row["attempt_count"]) == ("policy_skipped", 0)
        assert row["official_url_status"] == "OFFICIAL_NOT_FOUND"
        assert stored() == "NEEDS_ENRICHMENT"
        assert select_job_open_target(card_job("job1")).url is None
    assert world.order == ["careers", "ats", "search"]   # the protected URL is never requested


class Screen:
    """Records what a Streamlit surface would draw."""
    def __init__(self):
        self.links = []

    def link_button(self, label, url, **_):
        self.links.append(url)

    def container(self, **_):
        return nullcontext()

    def __getattr__(self, name):
        return lambda *args, **kwargs: None


def snapshot_card(record_key):
    """The card exactly as the dashboard's own snapshot loader builds it."""
    return next((job for job in load_all_jobs("synthetic-resume", for_session_snapshot=True)
                 if job["record_key"] == record_key), None)


def shown_links(record_key):
    """Every link the job card and the pending-verification page would offer."""
    card = snapshot_card(record_key)
    rows = pending_verification_rows([card], [])
    # That page lists aggregator alerts only; a direct source has just its card.
    assert [row["record_key"] for row in rows] == ([] if passes_source_trust_gate(card) else [record_key])
    screen = Screen()
    render_pending_verification(screen, rows)
    links = {"card": select_job_open_target(card).url, "record": select_job_open_target(card_job(record_key)).url,
             "pending_verification": screen.links[0] if screen.links else None}
    assert all(row["original_source_url"] == card["apply_url"] for row in rows)      # provenance is kept
    return links


def assert_no_link_is_shown(record_key):
    assert set(shown_links(record_key).values()) == {None}


@pytest.mark.parametrize("name, target, body", [
    ("membership_path", GATE, page()),
    ("sign_in_path", "https://www.jobfeed-one.test/account/login", page()),
    ("membership_page", "https://www.jobfeed-one.test/welcome/abc",
     "<title>Upgrade your membership to view this job</title><main><h1>Upgrade your membership</h1><p>"
     + PARTIAL_JD + "</p></main>"),
    ("sign_in_page", "https://www.jobfeed-one.test/welcome/abc",
     "<title>Sign in to view this job</title><main><p>" + FULL_JD + "</p></main>"),
], ids=["membership_path", "sign_in_path", "membership_page", "sign_in_page"])
def test_f_unknown_alert_redirecting_to_a_gate_is_protected_not_a_description(monkeypatch, name, target, body):
    world = World({ALERT: redirect(target), target: body})
    with recovery(monkeypatch, [alert_job()]):
        run(world, name="F_gate_" + name)
        row = attempt("job1")
        assert (row["status"], row["attempt_count"]) == ("policy_skipped", 0)
        assert stored() == "NEEDS_ENRICHMENT"
        # The ordinary-looking alert URL leads to the gate: no link is shown on
        # any surface, and the stored URL stays as provenance.
        assert_no_link_is_shown("job1")
        assert loaded("job1")["apply_url"] == ALERT
    assert world.order == ["careers", "ats", "search", "alert"]


# ------------------------------------------------ G-I: independent objectives
def test_g_complete_description_without_a_link_still_recovers_the_link(monkeypatch):
    world = World({**careers_pages(), ALERT: page()})
    with recovery(monkeypatch, [alert_job()]):
        with database.get_connection() as connection:
            connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = 'job1'", [FULL_JD])
        assert stored() == "FULL_JD"
        run(world, name="G_description_without_link")
        assert attempt("job1")["official_job_url"] == CAREERS_POST
        assert loaded("job1")["description"].strip() == FULL_JD.strip()
    assert world.order == ["careers"]


def test_g_description_recovered_from_the_alert_does_not_end_link_recovery(monkeypatch):
    """The alert supplied the description last week; the employer link is still owed."""
    world = World({ALERT: page()})
    with recovery(monkeypatch, [alert_job()]):
        run(world)
        assert stored() == "FULL_JD" and attempt("job1")["official_job_url"] is None
        later()
        second = World({**careers_pages(), ALERT: page()})
        run(second)
        assert attempt("job1")["official_job_url"] == CAREERS_POST
        assert second.urls("alert") == []                     # completed work is not repeated


def verified_without_description(world):
    """A FOUND_VERIFIED posting persisted by the real save, whose text is then missing."""
    run(world)
    assert attempt("job1")["official_url_status"] == "FOUND_VERIFIED"
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = '' WHERE record_key = 'job1'")
        connection.execute("UPDATE job_enrichment_attempts SET status = 'no_description', description_hash = NULL"
                           " WHERE record_key = 'job1'")
    later()


def verified_ats_site():
    board = "https://job-boards.greenhouse.io/acmeanalytics"
    organization = {"@type": "Organization", "name": COMPANY, "url": ROOT}
    return {ROOT: f"<script type='application/ld+json'>{json.dumps(organization)}</script>"
                  f"<a href='{board}'>Careers</a>",
            board: f"<title>{COMPANY} Jobs</title>", **ats_pages()}


def test_h_verified_link_without_description_continues_for_the_description_only(monkeypatch):
    with recovery(monkeypatch, [alert_job()]):
        verified_without_description(World(verified_ats_site()))
        before = attempt("job1")
        # The verified posting itself no longer yields text; the alert does.
        world = World({ATS_POST: httpx.Response(503), ALERT: page(description=FULL_JD * 3)})
        run(world, name="H_verified_link_without_description")
        after = attempt("job1")
        assert stored() == "FULL_JD"
        for field in ("official_url_status", "official_job_url", "official_url_source"):
            assert after[field] == before[field]
        assert select_job_open_target(card_job("job1")).url == ATS_POST
    assert world.order == ["ats", "search", "alert"]     # the known posting is reused in its own tier


def test_i_longer_alert_description_never_replaces_the_verified_link(monkeypatch):
    pages = {**careers_pages(posting=page(req="REQ-456", description=PARTIAL_JD)), ALERT: page(description=FULL_JD * 4)}
    world = World(pages)
    with recovery(monkeypatch, [alert_job()]):
        run(world, name="I_longer_alert_description")
        row = attempt("job1")
        assert row["official_url_status"] == "FOUND_VERIFIED" and row["official_job_url"] == CAREERS_POST
        assert stored() == "FULL_JD"
        assert select_job_open_target(card_job("job1")).url == CAREERS_POST
        # The alert text is not labelled as supplied by the verified employer.
        with database.get_connection() as connection:
            source = connection.execute("SELECT description_source FROM job_enrichment_attempts").fetchone()[0]
        assert source not in {"employer", "verified_official_direct"}
    assert world.order == ["careers", "ats", "search", "alert"]


def test_i_verified_complete_description_ends_recovery(monkeypatch):
    world = World({**careers_pages(), ALERT: page(description=FULL_JD * 4)})
    with recovery(monkeypatch, [alert_job()]):
        run(world)
        assert loaded("job1")["description"].strip() == FULL_JD.strip()
    assert world.urls("alert") == []


# --------------------------------------------------- J, K: budgets and resume
def test_j_exhausted_budget_never_falls_through_to_the_alert(monkeypatch):
    world = World({ALERT: page()})
    with recovery(monkeypatch, [alert_job()]):
        run(world, budget=0, name="J_budget_exhausted")
        assert world.order == ["careers", "ats"]
        assert attempt("job1")["attempt_count"] == 0
        assert pending("job1")["employer_ats_completed_at"] is not None
        assert pending("job1")["source_completed_at"] is None
        assert stored() == "NEEDS_ENRICHMENT"


def test_k_resume_starts_at_the_owed_search_then_uses_the_alert(monkeypatch):
    with recovery(monkeypatch, [alert_job()]):
        run(World({ALERT: page()}), budget=0)
        world = World({ALERT: page()})
        run(world, retry_failed=False, name="K_resume_after_deferral")
        assert world.order == ["search", "alert"]          # completed employer/ATS work is reused
        assert pending("job1") is None and stored() == "FULL_JD"
        assert attempt("job1")["attempt_count"] == 1


def test_k_repeated_deferral_stays_pending_without_any_request(monkeypatch):
    with recovery(monkeypatch, [alert_job()]):
        run(World({ALERT: page()}), budget=0)
        first = pending("job1")
        world = World({ALERT: page()})
        run(world, budget=0)
        assert world.trace == [] and pending("job1") == first


def test_k_completed_alert_retrieval_is_not_a_completed_search(monkeypatch):
    """Rows written by the previous order: the alert was read before the search."""
    with recovery(monkeypatch, [alert_job()]):
        seed_attempt("job1", status="no_description", attempt_count=1, http_status=200, attempted_at=NOW)
        recent = NOW - timedelta(days=1)
        seed_pending("job1", since=recent, employer_at=recent, source_at=recent)
        world = World({ALERT: page()})
        run(world)
        assert world.order == ["search"]                   # owed search runs; the alert is not read twice
        assert attempt("job1")["official_url_status"] == "OFFICIAL_NOT_FOUND"


def test_k_provider_outage_is_resumable_and_does_not_bypass_to_the_alert(monkeypatch):
    with recovery(monkeypatch, [alert_job()]):
        circuit = resolver.PublicSearchCircuit()
        circuit.open = True
        world = World({ALERT: page()})
        run(world, circuit=circuit)
        assert world.order == ["careers", "ats"]
        assert attempt("job1")["attempt_count"] == 0
        second = World({ALERT: page()})
        run(second)
        assert second.order == ["search", "alert"] and stored() == "FULL_JD"


def test_k_time_budget_spent_before_search_resumes_at_search(monkeypatch):
    with recovery(monkeypatch, [alert_job()]):
        world = World({ALERT: page()})
        real = resolver._resolve_search_stage
        monkeypatch.setattr(resolver, "_resolve_search_stage",
                            lambda job, client, circuit, deadline, timing: real(job, client, circuit, 0.0, timing))
        run(world)
        assert world.order == ["careers", "ats"]
        monkeypatch.setattr(resolver, "_resolve_search_stage", real)
        second = World({ALERT: page()})
        run(second)
        assert second.order == ["search", "alert"] and stored() == "FULL_JD"


def test_k_no_configured_provider_is_recorded_and_the_alert_may_run(monkeypatch):
    world = World({ALERT: page()})
    with recovery(monkeypatch, [alert_job()], provider=False):
        result = run(world)
        assert stored() == "FULL_JD"
        assert result.jobs[0]["search_skipped_reason"] == "public_search_not_configured"
    assert world.order == ["careers", "ats", "alert"]


def test_k_source_cooldown_defers_only_the_alert(monkeypatch):
    cooldown = LinkedInCooldown()
    cooldown.until = cooldown.clock() + 3600
    with recovery(monkeypatch, [alert_job(LINKEDIN, source="linkedin")]):
        world = World({LINKEDIN: page()})
        run(world, cooldown=cooldown, name="K_source_cooldown_first_run")
        assert world.order == ["careers", "ats", "search"]
        row = attempt("job1")
        assert (row["attempt_count"], row["official_url_status"]) == (0, "OFFICIAL_NOT_FOUND")
        # The next run owes only the alert: no second paid search.
        second = World({LINKEDIN: page()})
        run(second, name="K_source_cooldown_second_run")
        assert second.order == ["alert"] and stored() == "FULL_JD"
        assert attempt("job1")["official_url_status"] == "OFFICIAL_NOT_FOUND"


# -------------------------------------------------- L, M: source independence
def test_l_unrelated_providers_receive_identical_treatment(monkeypatch):
    jobs = [alert_job("https://click.jobfeed-one.test/go/1", 1, source="jobfeed_one", company="Acme Analytics 1"),
            alert_job("https://mail.jobfeed-two.test/open/2", 2, source="jobfeed_two", company="Acme Analytics 2")]
    worlds = []
    with recovery(monkeypatch, jobs):
        for n, host in ((1, "www.jobfeed-one.test"), (2, "www.jobfeed-two.test")):
            gate = f"https://{host}/subscription/upgrade"
            world = World({jobs[n - 1]["apply_url"]: redirect(gate), gate: page(company=f"Acme Analytics {n}")})
            run(world, {f"job{n}"}, name=f"L_provider_{n}")
            worlds.append(world)
        rows = [attempt("job1"), attempt("job2")]
        assert worlds[0].order == worlds[1].order == ["careers", "ats", "search", "alert"]
        for field in ("status", "attempt_count", "official_url_status", "official_job_url"):
            assert rows[0][field] == rows[1][field]
        targets = [select_job_open_target(card_job(key)) for key in ("job1", "job2")]
        assert targets[0].label == targets[1].label and targets[0].note == targets[1].note


def test_m_new_provider_with_a_usable_alert_is_the_final_fallback(monkeypatch):
    alert, listing = "https://alerts.jobfeed-two.test/a/9", "https://www.jobfeed-two.test/listing/9"
    world = World({alert: redirect(listing), listing: page()})
    with recovery(monkeypatch, [alert_job(alert, source="jobfeed_two")]):
        run(world, name="M_new_provider_usable_alert")
        assert stored() == "FULL_JD"
        assert select_job_open_target(card_job("job1")).url == listing
    assert world.order == ["careers", "ats", "search", "alert"]


# --------------------------------------------------- N, O, P: identity safety
@pytest.mark.parametrize("name, posting", [
    ("employer", page(company="Zenith Freight")),
    ("title", page(title="Registered Nurse")),
    ("region", page(location="London, United Kingdom")),
], ids=["employer", "title", "region"])
def test_n_wrong_posting_found_by_search_is_rejected_then_the_alert_is_last(monkeypatch, name, posting):
    job = alert_job(location="Austin, TX")
    world = World({SEARCH_POST: posting, ALERT: page(location="Austin, TX")}, hits=[SEARCH_POST])
    with recovery(monkeypatch, [job]):
        run(world, name="N_wrong_" + name)
        row = attempt("job1")
        assert row["official_job_url"] is None and row["official_url_status"] not in {
            "FOUND_VERIFIED", "MATCHED_UNVERIFIED"}
        assert loaded("job1")["resolved_candidate_url"] != SEARCH_POST
    assert world.order == ["careers", "ats", "search", "search_result", "alert"]


def test_n_ambiguous_ats_postings_are_searched_before_the_alert_and_stay_unresolved(monkeypatch):
    """Search repeating one of two equal ATS postings must not break the tie."""
    other = "https://job-boards.greenhouse.io/acmeanalytics/jobs/102"
    listing = {"jobs": [{"id": n, "title": TITLE, "absolute_url": url, "location": {"name": REMOTE_US}}
                        for n, url in ((101, ATS_POST), (102, other))]}
    world = World({ATS_API: listing, ATS_POST: page(), other: page(description=FULL_JD + " Second opening."),
                   ALERT: page()}, hits=[ATS_POST])
    with recovery(monkeypatch, [alert_job()]):
        run(world, name="N_ambiguous_ats")
        row = attempt("job1")
        assert row["official_url_status"] == "AMBIGUOUS" and row["official_job_url"] is None
        assert stored() == "FULL_JD"
    assert [s for s in world.order if s != "search_result"] == ["careers", "ats", "search", "alert"]


def test_o_absent_posting_is_retained_and_not_manufactured(monkeypatch):
    world = World()
    with recovery(monkeypatch, [alert_job()]):
        run(world, name="O_absent_everywhere")
        row = attempt("job1")
        assert row["official_url_status"] == "OFFICIAL_NOT_FOUND" and row["official_job_url"] is None
        assert row["attempt_count"] == 1 and stored() == "NEEDS_ENRICHMENT"
        assert loaded("job1")["record_key"] == "job1"
    assert world.order == ["careers", "ats", "search", "alert"]


def test_p_ats_alert_url_is_reused_in_its_own_tier(monkeypatch):
    """The alert URL is itself the employer's ATS posting: a known posting, not an alert page."""
    world = World({SEARCH_POST: page()})
    job = alert_job(SEARCH_POST)
    with recovery(monkeypatch, [job]):
        run(world, name="P_known_ats_posting")
        assert stored() == "FULL_JD"
    assert world.trace[0][2] == SEARCH_POST


def test_p_staffing_agency_keeps_its_approved_route(monkeypatch):
    job = alert_job(company="Robert Half")
    world = World({ALERT: page(company="Robert Half")})
    with recovery(monkeypatch, [job]):
        run(world, name="P_staffing_agency")
        assert stored() == "FULL_JD"
    assert "search" not in world.order and world.order[-1] == "alert"


def test_p_staffing_agency_is_never_searched_for_on_later_runs(monkeypatch):
    """A protected or read alert leaves employer-only work: still no search for an agency."""
    for alert in ("https://www.ziprecruiter.com/km/AAsynthetic", ALERT):
        world = World({ALERT: page(company="Robert Half")})
        with recovery(monkeypatch, [alert_job(url=alert, company="Robert Half")]):
            run(world)
            for _ in range(2):
                run(world)
            assert "search" not in world.order
            assert pending("job1") is None


# ---------------------------------------------------- generic destination safety
@pytest.mark.parametrize("url", [
    "https://www.theladders.com/upgrade-membership", GATE,
    "https://members.jobfeed-two.test/subscribe", "https://www.jobfeed-two.test/subscription/upgrade",
    "https://www.jobfeed-two.test/en/become-a-member", "https://www.jobfeed-two.test/paywall/abc",
    "https://www.jobfeed-two.test/create-account", "https://www.jobfeed-two.test/pricing/",
])
def test_membership_destinations_are_protected_by_shape_not_by_name(url):
    from src.enrichment.retrieval_policy import classify_blocked_destination
    destination, kind = classify_blocked_destination(url)
    assert kind == "membership" and "?" not in destination


@pytest.mark.parametrize("url", [
    "https://jobs.lever.co/upgrade", "https://api.ashbyhq.com/posting-api/job-board/upgrade",
    "https://job-boards.greenhouse.io/membership/jobs/12345", "https://careers.example.org/jobs/membership-manager",
    "https://www.example.org/membership/jobs/123", "https://jobs.ashbyhq.com/join9am/32680534-8eca-451a-a398-8a2f2eab851d",
    "https://www.example.com/careers/pricing-analyst-123", "https://www.theladders.com/job/data-engineer-x_90137094",
])
def test_ordinary_postings_are_not_mistaken_for_membership_pages(url):
    from src.enrichment.retrieval_policy import classify_blocked_destination
    assert classify_blocked_destination(url) is None


@pytest.mark.parametrize("url", [
    GATE, "https://www.jobfeed-one.test/login", "https://www.jobfeed-one.test/jobs/1/apps/new",
    "https://www.ziprecruiter.com/km/AAsynthetic", "https://cts.indeed.com/v3/abc",
    "https://t.jobfeed-one.test/f/a/tokentoken~~/AAR~/xyz", "https://email.jobfeed-one.test/ls/click?upn=u001.token",
])
def test_unsafe_urls_are_never_offered_as_links(url):
    from src.ui.pending_verification import usable_source_url
    for job in (dict(apply_url=url, source="jobfeed"), dict(apply_url=url, source="lensa"),
                dict(apply_url=url, source="jobfeed", official_url_status="OFFICIAL_NOT_FOUND"),
                dict(apply_url=url, source="jobfeed", enrichment_status="enriched", resolved_candidate_url=url)):
        assert select_job_open_target(job).url is None
    assert not usable_source_url(url)


# --------------------------------------------------------- dashboard messages
def test_verified_posting_with_only_a_form_link_says_so():
    target = card(official_url_status="FOUND_VERIFIED", official_job_url="https://careers.acme.test/jobs/9/apps/new",
                  apply_url="https://t.jobfeed-one.test/f/a/tokentoken~~/AAR~/xyz")
    assert target.url is None and "verified" in target.note and "pending" not in target.label.casefold()


def card(**fields):
    base = dict(record_key="c", title=TITLE, company_name=COMPANY, source="jobfeed", application_status="new",
                apply_url="https://www.ziprecruiter.com/km/AAsynthetic", description_state="NEEDS_ENRICHMENT")
    base.update(fields)
    return select_job_open_target(base)


def test_ui_states_are_distinct_and_manual_lookup_waits_for_completed_recovery():
    recent = NOW - timedelta(days=1)
    untouched = card()
    budget = card(pending_paid_search_since=recent, pending_paid_search_last_deferred_at=recent)
    cooling = card(enrichment_status="official_resolution_only", official_url_status="OFFICIAL_NOT_FOUND",
                   official_url_resolved_at=recent, enrichment_error_message=(
                       "LinkedIn rate-limit cooldown active until 2026-12-22T00:00:00+00:00; request not sent."))
    exhausted = card(enrichment_status="policy_skipped", official_url_status="OFFICIAL_NOT_FOUND",
                     official_url_resolved_at=recent, enrichment_attempted_at=recent)
    labels = [target.label for target in (untouched, budget, cooling, exhausted)]
    assert all(target.url is None for target in (untouched, budget, cooling, exhausted))
    assert len(set(labels)) == 4
    for target in (untouched, budget, cooling):
        assert "manual" not in (target.label + " " + (target.note or "")).casefold()
    assert "manually" in exhausted.note
    verified = card(official_job_url=ATS_POST, official_url_status="FOUND_VERIFIED")
    matched = card(official_url_status="MATCHED_UNVERIFIED", resolved_candidate_url=ATS_POST)
    alert = card(apply_url=LISTING, official_url_status="OFFICIAL_NOT_FOUND")
    assert (verified.url, matched.url, alert.url) == (ATS_POST, ATS_POST, LISTING)
    assert len({verified.label, matched.label, alert.label}) == 3
    assert "not verified" in matched.label


def test_ui_does_not_promise_recovery_for_jobs_the_queue_will_not_process():
    for fields in (dict(title="Registered Nurse"), dict(application_status="removed"),
                   dict(critical_skill_gaps=["Clearance"])):
        assert "pending" not in card(**fields).label.casefold()


def test_ui_card_shows_the_recovery_state_instead_of_a_fixed_manual_message():
    source = Path(__file__).resolve().parents[1].joinpath("streamlit_app.py").read_text()
    assert "st.caption(MANUAL_LOOKUP_REQUIRED)" not in source
    assert "st.caption(open_target.label)" in source


# --------------------------------------------------- queue eligibility (planner)
def test_planner_keeps_an_owed_alert_eligible_without_reopening_employer_search(monkeypatch):
    with recovery(monkeypatch, [alert_job()]):
        seed_attempt("job1", status="official_resolution_only", attempt_count=0, attempted_at=NOW,
                     official_status="OFFICIAL_NOT_FOUND", official_source="search", official_at=NOW,
                     reason="no official or known ATS candidates found")
        selected, stats = planned(retry_failed=False)
        assert [j["record_key"] for j in selected] == ["job1"]
        assert selected[0]["needs_description_enrichment"] and not selected[0]["needs_official_resolution"]


def test_unfinished_search_in_cooldown_is_not_replaced_by_an_alert_fetch(monkeypatch):
    """A caller that suppresses employer lookups cannot turn that into alert-first."""
    with recovery(monkeypatch, [alert_job()]):
        seed_attempt("job1", status="no_description", attempted_at=NOW, official_status="ERROR",
                     official_source="search", official_at=NOW, reason="timed out")
        job = dict(loaded("job1"), needs_description_enrichment=True, needs_official_resolution=False)
        world = World({ALERT: page()})
        run(world, jobs=[job])
        assert world.trace == []
        assert attempt("job1")["official_url_status"] == "ERROR"


# =============================================================== revision 2
# ------------------------------------ 1: careers -> ATS for an open description
def partial_careers_pages():
    """A verified careers posting whose page carries only a short description."""
    return careers_pages(posting=page(req="REQ-456", description=PARTIAL_JD))


def test_r2_partial_careers_posting_continues_to_the_ats_for_the_description(monkeypatch):
    world = World({**partial_careers_pages(), **ats_pages(), SEARCH_POST: page(), ALERT: page()}, hits=[SEARCH_POST])
    with recovery(monkeypatch, [alert_job()]):
        run(world, name="R2_partial_careers_then_ats")
        row = attempt("job1")
        assert (row["official_url_status"], row["official_job_url"]) == ("FOUND_VERIFIED", CAREERS_POST)
        assert stored() == "FULL_JD" and loaded("job1")["description"].strip() == FULL_JD.strip()
        assert select_job_open_target(card_job("job1")).url == CAREERS_POST
        with database.get_connection() as connection:
            source, final_url = connection.execute(
                "SELECT description_source, final_url FROM job_enrichment_attempts").fetchone()
        assert source not in {"employer", "verified_official_direct"}   # not labelled as the careers page's text
        assert final_url == CAREERS_POST
    assert world.order == ["careers", "ats"]                            # nothing is left for search or the alert


def test_r2_known_careers_posting_without_description_uses_the_ats_before_search(monkeypatch):
    """The careers link was stored earlier: its tier is reused, the ATS tier is not skipped."""
    with recovery(monkeypatch, [alert_job()]):
        verified_without_description(World({**careers_pages(), ALERT: page()}))
        before = attempt("job1")
        world = World({CAREERS_POST: httpx.Response(503), **ats_pages(), ALERT: page()})
        run(world, name="R2_known_careers_then_ats")
        after = attempt("job1")
        assert stored() == "FULL_JD"
        for field in ("official_url_status", "official_job_url", "official_url_source"):
            assert after[field] == before[field]
    assert world.order == ["careers", "ats"]


def test_r2_known_careers_posting_exhausts_every_tier_in_order(monkeypatch):
    with recovery(monkeypatch, [alert_job()]):
        verified_without_description(World({**careers_pages(), ALERT: page()}))
        world = World({CAREERS_POST: httpx.Response(503), ALERT: page()})
        run(world, name="R2_known_careers_all_tiers")
        assert stored() == "FULL_JD" and attempt("job1")["official_job_url"] == CAREERS_POST
    assert world.order == ["careers", "ats", "search", "alert"]


@pytest.mark.parametrize("name, posting", [
    ("requisition", page(location="Austin, TX", req="REQ-999")),
    ("employer", page(company="Zenith Freight", location="Austin, TX", req="REQ-456")),
    ("region", page(location="London, United Kingdom", req="REQ-456")),
], ids=["requisition", "employer", "region"])
def test_r2_a_different_ats_posting_never_supplies_the_description(monkeypatch, name, posting):
    pages = {**careers_pages(posting=page(location="Austin, TX", req="REQ-456", description=PARTIAL_JD)),
             **ats_pages(posting), ALERT: httpx.Response(404)}
    world = World(pages)
    with recovery(monkeypatch, [alert_job(location="Austin, TX")]):
        run(world, name="R2_wrong_ats_" + name)
        assert attempt("job1")["official_job_url"] == CAREERS_POST
        assert stored() != "FULL_JD"
    assert world.order == ["careers", "ats", "search", "alert"]


def test_r2_the_same_requisition_on_the_ats_supplies_the_description(monkeypatch):
    """Positive control for the requisition check."""
    world = World({**partial_careers_pages(), **ats_pages(page(req="REQ-456")), ALERT: page()})
    with recovery(monkeypatch, [alert_job()]):
        run(world)
        assert stored() == "FULL_JD" and attempt("job1")["official_job_url"] == CAREERS_POST
    assert world.order == ["careers", "ats"]


def test_r2_a_stored_description_does_not_send_a_careers_link_to_the_ats(monkeypatch):
    """Positive control: only an incomplete objective continues."""
    world = World({**partial_careers_pages(), **ats_pages(), ALERT: page()})
    with recovery(monkeypatch, [alert_job()]):
        store_description()
        run(world)
        assert attempt("job1")["official_job_url"] == CAREERS_POST
        assert loaded("job1")["description"].strip() == FULL_JD.strip()
    assert world.order == ["careers"]


def test_r2_deferral_after_a_partial_careers_posting_resumes_at_search(monkeypatch):
    """The finished ATS stage is not repeated, and the owed search is not bypassed."""
    with recovery(monkeypatch, [alert_job()]):
        first = World({**partial_careers_pages(), ALERT: page()})
        run(first, budget=0)
        assert first.order == ["careers", "ats"]
        assert pending("job1")["employer_ats_completed_at"] is not None
        assert attempt("job1")["attempt_count"] == 0 and attempt("job1")["official_job_url"] == CAREERS_POST
        second = World({**partial_careers_pages(), ALERT: page()})
        run(second, retry_failed=False)
        assert [stage for stage in second.order if stage != "careers"] == ["search", "alert"]
        assert second.urls("ats") == [] and stored() == "FULL_JD" and pending("job1") is None
        assert attempt("job1")["official_job_url"] == CAREERS_POST


def test_r2_ambiguous_careers_postings_continue_to_the_ats_and_are_not_guessed(monkeypatch):
    second = CAREERS_SITE + "job/remote/senior-data-engineer/67890"
    pages = {**careers_pages(), second: page(req="789", description=FULL_JD + " Second opening."),
             CAREERS_SEARCH: f"<title>{COMPANY}</title><a href='{CAREERS_POST}'>{TITLE}</a><a href='{second}'>{TITLE}</a>",
             ALERT: page()}
    world = World(pages)
    with recovery(monkeypatch, [alert_job()]):
        run(world, name="R2_ambiguous_careers")
        row = attempt("job1")
        assert row["official_url_status"] == "AMBIGUOUS" and row["official_job_url"] is None
    assert world.order == ["careers", "ats", "search", "alert"]


# ------------------------------------- 2: an unfinished search is never finished
def store_description(record_key="job1"):
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = ?", [FULL_JD, record_key])


def ambiguous_ats_pages():
    other = "https://job-boards.greenhouse.io/acmeanalytics/jobs/102"
    listing = {"jobs": [{"id": n, "title": TITLE, "absolute_url": url, "location": {"name": REMOTE_US}}
                        for n, url in ((101, ATS_POST), (102, other))]}
    return {ATS_API: listing, ATS_POST: page(), other: page(description=FULL_JD + " Second opening.")}


def interrupted_run(monkeypatch, world, kind):
    if kind == "budget":
        return run(world, budget=0)
    if kind == "outage":
        world.search_status = 503
        return run(world)
    if kind == "circuit":
        circuit = resolver.PublicSearchCircuit()
        circuit.open = True
        return run(world, circuit=circuit)
    with monkeypatch.context() as patched:                     # the per-job time limit ends before search
        real = resolver._resolve_search_stage
        patched.setattr(resolver, "_resolve_search_stage",
                        lambda job, client, circuit, deadline, timing: real(job, client, circuit, 0.0, timing))
        return run(world)


@pytest.mark.parametrize("kind", ["budget", "outage", "circuit", "time_limit"])
@pytest.mark.parametrize("employer", ["ambiguous", "nothing_found"])
@pytest.mark.parametrize("objective", ["description_and_link", "link_only"])
def test_r2_unfinished_search_stays_owed_and_resumes(monkeypatch, objective, employer, kind):
    ambiguous = employer == "ambiguous"
    pages = {**(ambiguous_ats_pages() if ambiguous else {}), ALERT: page()}
    with recovery(monkeypatch, [alert_job()]):
        if objective == "link_only":
            store_description()
        first = World(pages)
        outcome = interrupted_run(monkeypatch, first, kind)
        export_trace(f"R2_unfinished_{objective}_{employer}_{kind}", first)
        row = attempt("job1")
        assert first.urls("alert") == []                                    # no way around the search
        assert row["attempt_count"] == 0 and pending("job1") is not None    # owed, not failed
        # The ambiguity is kept as what it is; it is never a completed miss.
        assert row["official_url_status"] == ("AMBIGUOUS" if ambiguous else None)
        assert row["official_job_url"] is None
        assert outcome.summary.accounting["genuine_failures"] == 0
        # The owed search resumes on the next run without any retry toggle.
        jobs = daily_selection({"job1"}, retry_failed=False)
        assert [job["daily_queue_kind"] for job in jobs] == ["paid_search_deferred"]
        second = World(pages)
        run(second, jobs=jobs)
        assert second.urls("search") and pending("job1") is None
        assert attempt("job1")["official_url_status"] == ("AMBIGUOUS" if ambiguous else "OFFICIAL_NOT_FOUND")
        assert bool(second.urls("alert")) == (objective == "description_and_link")
        assert stored() == "FULL_JD"
        if second.urls("alert"):
            assert second.order.index("search") < second.order.index("alert")


@pytest.mark.parametrize("objective", ["description_and_link", "link_only"])
def test_r2_repeated_outages_never_count_as_failures(monkeypatch, objective):
    with recovery(monkeypatch, [alert_job()]):
        if objective == "link_only":
            store_description()
        for _ in range(3):
            world = World({ALERT: page()})
            interrupted_run(monkeypatch, world, "outage")
            assert world.urls("alert") == [] and attempt("job1")["attempt_count"] == 0
            assert pending("job1") is not None


@pytest.mark.parametrize("objective", ["description_and_link", "link_only"])
def test_r2_employer_stage_interrupted_by_the_time_limit_is_owed_work(monkeypatch, objective):
    with recovery(monkeypatch, [alert_job()]):
        if objective == "link_only":
            store_description()
        world = World({**ats_pages(), ALERT: page()})
        real = resolver.resolve_from_candidates
        with monkeypatch.context() as patched:
            patched.setattr(resolver, "resolve_from_candidates",
                            lambda *args, **kwargs: real(*args, **dict(kwargs, deadline=0.0)))
            run(world)
        assert world.urls("alert") == world.urls("search") == []
        assert attempt("job1")["attempt_count"] == 0 and pending("job1") is not None
        assert pending("job1")["employer_ats_completed_at"] is None        # that stage did not finish
        second = World({**ats_pages(), ALERT: page()})
        run(second, retry_failed=False)
        assert loaded("job1")["resolved_candidate_url"] == ATS_POST and pending("job1") is None
        assert second.urls("alert") == []


def test_r2_a_deferral_never_erases_a_stored_match(monkeypatch):
    """Positive control: a matched posting outlives a later ambiguous, unfinished retry."""
    with recovery(monkeypatch, [alert_job()]):
        run(World({**ats_pages(), ALERT: page()}))
        assert attempt("job1")["official_url_status"] == "MATCHED_UNVERIFIED"
        later()
        interrupted_run(monkeypatch, World({**ambiguous_ats_pages(), ALERT: page()}), "outage")
        assert attempt("job1")["official_url_status"] == "MATCHED_UNVERIFIED"
        assert loaded("job1")["resolved_candidate_url"] == ATS_POST
        assert attempt("job1")["attempt_count"] == 1 and pending("job1") is not None


def test_r2_combined_resolver_call_keeps_ambiguity_apart_from_search_completion(monkeypatch):
    """The public resolver entry point used by callers outside the daily route."""
    job = dict(alert_job(), description="", enrichment_timing={})
    with recovery(monkeypatch, []):
        for status, finished in ((503, False), (200, True)):
            world = World(ambiguous_ats_pages())
            world.search_status = status
            client = httpx.Client(transport=httpx.MockTransport(world), follow_redirects=True)
            client.search_request_budget = SearchRequestBudget(5)
            clear_caches()
            this = dict(job, paid_search_completed=False)
            with client:
                found = resolver.resolve_official_job(this, client, resolver.PublicSearchCircuit())
            assert found.status == "AMBIGUOUS"
            assert resolver.public_search_concluded(this, found) is finished


@pytest.mark.grouping_off
def test_r2_unfinished_search_label_names_the_reason(monkeypatch):
    with recovery(monkeypatch, [alert_job("https://www.ziprecruiter.com/km/AAsynthetic", 1),
                                alert_job("https://www.ziprecruiter.com/km/AAsynthetic2", 2, company="Acme Analytics 2")]):
        for key in ("job1", "job2"):
            store_description(key)
        world = World()
        world.search_status = 503
        run(world, {"job1"})
        run(World(), {"job2"}, budget=0)
        assert select_job_open_target(card_job("job1")).label == "Link recovery deferred: search unavailable"
        assert select_job_open_target(card_job("job2")).label == "Link recovery deferred: search budget"


# --------------------------------------- 3: an observed gate is never offered
@pytest.mark.parametrize("target", [
    GATE, "https://www.jobfeed-one.test/account/login", "https://www.jobfeed-one.test/jobs/1/apps/new",
    "https://www.jobfeed-one.test/jobs/1?mode=apply"], ids=["membership", "sign_in", "form", "form_by_query"])
@pytest.mark.parametrize("source, alert", [
    ("jobfeed", ALERT), ("ladders", "https://www.theladders.com/job/senior-data-engineer_1"),
    ("linkedin", LINKEDIN), ("glassdoor", "https://www.glassdoor.com/partner/jobListing.htm?jobListingId=1")])
def test_r2_observed_gate_is_hidden_for_every_provider_and_surface(monkeypatch, source, alert, target):
    with recovery(monkeypatch, [alert_job(alert, source=source)]):
        world = World({alert: redirect(target)}, alert_hosts=World().alert_hosts + ("glassdoor.com",))
        run(world)
        assert world.urls("alert") == [alert]                  # observed once; the gate is never requested
        assert_no_link_is_shown("job1")
        assert loaded("job1")["apply_url"] == alert


@pytest.mark.parametrize("retry", ["timeout", "server_error", "budget", "outage", "careers_link"])
def test_r2_observed_gate_survives_later_runs(monkeypatch, retry):
    """The observation is not lost when a later run says nothing new about the alert URL."""
    with recovery(monkeypatch, [alert_job()]):
        run(World({ALERT: redirect(GATE)}))
        later()
        world = World({ALERT: httpx.Response(503)})
        if retry == "careers_link":
            world = World({**careers_pages(), ALERT: redirect(GATE)})
        if retry in {"budget", "outage"}:
            interrupted_run(monkeypatch, world, retry)
        else:
            if retry == "timeout":
                monkeypatch.setattr(enrich_jobs, "fetch_job_description", timed_out)
            run(world)
        if retry == "careers_link":
            # A safe, independently recovered posting still wins.
            assert select_job_open_target(snapshot_card("job1")).url == CAREERS_POST
            with database.get_connection() as connection:
                connection.execute("UPDATE job_enrichment_attempts SET official_job_url = NULL,"
                                   " official_url_status = 'OFFICIAL_NOT_FOUND', final_url = NULL")
            # J-40: the page its description was read from is still known. The gated alert is never offered.
            target = select_job_open_target(snapshot_card("job1"))
            assert (target.label, target.url) == ("Open description source", CAREERS_POST)
            with database.get_connection() as connection:
                connection.execute("DELETE FROM company_page_links")
            assert select_job_open_target(snapshot_card("job1")).url is None
        else:
            assert_no_link_is_shown("job1")


def timed_out(url, client, **_):
    from src.enrichment.job_description import JobDescriptionResult
    return JobDescriptionResult(requested_url=url, final_url=None, status="fetch_error", http_status=None,
                                extraction_method=None, description="", word_count=0,
                                error_message="The request timed out.")


def test_r2_a_page_that_is_public_again_is_offered_again(monkeypatch):
    """Positive control: the alert URL itself is read again and is no longer a gate."""
    with recovery(monkeypatch, [alert_job()]):
        run(World({ALERT: redirect(GATE)}))
        assert_no_link_is_shown("job1")
        later()
        run(World({ALERT: page()}))
        assert stored() == "FULL_JD"
        assert select_job_open_target(snapshot_card("job1")).url == ALERT


def test_r2_gate_seen_when_only_the_alert_was_owed_is_recorded(monkeypatch):
    cooldown = LinkedInCooldown()
    cooldown.until = cooldown.clock() + 3600
    with recovery(monkeypatch, [alert_job(LINKEDIN, source="linkedin")]):
        run(World(), cooldown=cooldown)
        second = World({LINKEDIN: redirect("https://www.linkedin.com/login")})
        run(second)
        assert second.order == ["alert"]
        row = attempt("job1")
        assert (row["status"], row["attempt_count"]) == ("policy_skipped", 0)
        assert row["official_url_status"] == "OFFICIAL_NOT_FOUND"      # the finished search stands
        assert_no_link_is_shown("job1")
        third = World({LINKEDIN: redirect("https://www.linkedin.com/login")})
        run(third, retry_failed=False)
        assert third.trace == []                                       # not requested again every run


def test_r2_gate_evidence_follows_the_alert_url_between_records(monkeypatch):
    """Another alert with the same URL is gated too; one with a different URL is not."""
    jobs = [alert_job(ALERT, 1), alert_job(ALERT, 2, company="Acme Analytics 2"),
            alert_job("https://alerts.jobfeed-one.test/view/3", 3, company="Acme Analytics 3")]
    with recovery(monkeypatch, jobs):
        run(World({ALERT: redirect(GATE)}), {"job1"})
        assert attempt("job2") is None and attempt("job3") is None
        assert select_job_open_target(snapshot_card("job2")).url is None
        assert select_job_open_target(snapshot_card("job3")).url == jobs[2]["apply_url"]


def test_r2_attempts_stored_before_this_revision_are_understood(monkeypatch):
    """Rows written earlier carry only the policy message; no migration is needed."""
    messages = {"job1": "Automated retrieval not permitted (membership): https://www.jobfeed-one.test/upgrade-membership",
                "job2": "Automated retrieval not permitted (application form): https://www.jobfeed-one.test/jobs/1",
                "job3": "Retrieval skipped by policy: https://sg3email.lensa.com/ls/click",
                "job4": "Retrieval skipped by policy: https://www.levels.fyi/jobs"}
    jobs = [alert_job(f"https://alerts.jobfeed-one.test/view/{n}", n, company=f"Acme Analytics {n}") for n in range(1, 5)]
    with recovery(monkeypatch, jobs):
        for key, message in messages.items():
            seed_attempt(key, status="policy_skipped", attempt_count=0)
            with database.get_connection() as connection:
                connection.execute("UPDATE job_enrichment_attempts SET error_message = ? WHERE record_key = ?", [message, key])
        for key in ("job1", "job2", "job3"):
            assert select_job_open_target(snapshot_card(key)).url is None
            assert select_job_open_target(card_job(key)).url is None
        # A public listing that is only excluded from automation can still be opened.
        assert select_job_open_target(snapshot_card("job4")).url == jobs[3]["apply_url"]


def test_r2_a_blocked_employer_page_does_not_hide_a_usable_alert(monkeypatch):
    """Positive control: the evidence must be about the alert URL, not another page."""
    with recovery(monkeypatch, [alert_job()]):
        verified_without_description(World({**careers_pages(), ALERT: page()}))
        run(World({CAREERS_POST: redirect("https://careers.acmeanalytics.com/login"), ALERT: page()}))
        with database.get_connection() as connection:
            connection.execute("UPDATE job_enrichment_attempts SET official_job_url = NULL,"
                               " official_url_status = 'OFFICIAL_NOT_FOUND', final_url = NULL")
        assert select_job_open_target(snapshot_card("job1")).url == ALERT


def test_r2_the_ats_continuation_passes_the_same_registry_check(monkeypatch):
    """An ownership claim without a current registry entry is demoted there too."""
    captured = []
    real = enrich_jobs.resolve_official_job

    def claimed(**kwargs):
        found = real(**kwargs)
        if getattr(found, "ats_continuation", None) is not None:
            claim = replace(found.ats_continuation, status="FOUND_VERIFIED", official_job_url=ATS_POST,
                            ownership_attestation="registry")
            found = replace(found, ats_continuation=claim)
        return found

    stage = enrich_jobs._official_resolution_stage
    monkeypatch.setattr(enrich_jobs, "resolve_official_job", claimed)
    monkeypatch.setattr(enrich_jobs, "_official_resolution_stage",
                        lambda *args: captured.append(stage(*args)) or captured[-1])
    with recovery(monkeypatch, [alert_job()]):
        run(World({**partial_careers_pages(), **ats_pages(), ALERT: page()}))
        assert captured[0].status == "FOUND_VERIFIED"
        assert captured[0].ats_continuation.status == "MATCHED_UNVERIFIED"
        assert stored() == "FULL_JD" and attempt("job1")["official_job_url"] == CAREERS_POST


# ============================================================= revision 2.1
GATED_MESSAGE = f"Automated retrieval not permitted (membership): {GATE} Original alert leads to a protected page (membership)."
EMPLOYER_LOGIN_MESSAGE = "Automated retrieval not permitted (authentication): https://careers.acmeanalytics.com/login"
OTHER_POSTING = "https://alerts.jobfeed-one.test/view/2"      # same site, another posting
# The same page under the repository's existing URL normalization.
ALERT_VARIANTS = {"identical": ALERT, "tracking": ALERT + "?utm_source=email&utm_medium=alert", "slash": ALERT + "/",
                  "host_case": ALERT.replace("alerts.jobfeed", "Alerts.JobFeed"), "fragment": ALERT + "#apply"}


def store_attempt(record_key, message=None, **fields):
    """One stored attempt, with the exact columns the dashboard reads."""
    seed_attempt(record_key, **{key: fields.pop(key) for key in ("status", "official_status", "official_url", "final_url")
                                if key in fields})
    with database.get_connection() as connection:
        connection.execute("UPDATE job_enrichment_attempts SET error_message = ?, identity_confidence = ?"
                           " WHERE record_key = ?", [message, fields.pop("confidence", None), record_key])
    assert not fields


def store_gate(record_key):
    store_attempt(record_key, GATED_MESSAGE, status="policy_skipped", official_status="OFFICIAL_NOT_FOUND")


def store_no_evidence(record_key):
    """A policy skip about the record's verified employer page: it says nothing about the alert."""
    store_attempt(record_key, EMPLOYER_LOGIN_MESSAGE, status="policy_skipped", official_status="FOUND_VERIFIED",
                  official_url=CAREERS_POST)


def matched(url):
    """An earlier accepted page, as the reviewer reproduced it."""
    return dict(status="enriched", final_url=url, confidence=0.95)


@pytest.mark.parametrize("order", [("gate", "none"), ("none", "gate"), ("none", "gate", "none")], ids="-".join)
@pytest.mark.parametrize("variant", ["identical", "tracking"])
def test_r21_missing_evidence_never_cancels_an_observed_gate(monkeypatch, order, variant):
    jobs = [alert_job(ALERT_VARIANTS[variant] if kind == "none" else ALERT, n, company=f"Acme Analytics {n}")
            for n, kind in enumerate(order, 1)]
    jobs.append(alert_job(ALERT, 9, company="Acme Analytics 9"))       # never attempted
    with recovery(monkeypatch, jobs):
        for n, kind in enumerate(order, 1):
            (store_gate if kind == "gate" else store_no_evidence)(f"job{n}")
        cards = [snapshot_card(job["record_key"]) for job in jobs]
        assert [card["alert_url_gate"] for card in cards] == ["membership"] * len(jobs)
        assert ALERT not in [select_job_open_target(card).url for card in cards]
        assert select_job_open_target(cards[-1]).url is None


def test_r21_records_without_evidence_do_not_hide_a_link(monkeypatch):
    """Positive control: two rows without gate evidence leave the alert openable."""
    jobs = [alert_job(ALERT, n, company=f"Acme Analytics {n}") for n in (1, 2, 3)]
    with recovery(monkeypatch, jobs):
        store_no_evidence("job1")
        store_no_evidence("job2")
        assert select_job_open_target(snapshot_card("job3")).url == ALERT


@pytest.mark.parametrize("variant", ALERT_VARIANTS)
def test_r21_url_variants_of_a_gated_alert_are_hidden(monkeypatch, variant):
    jobs = [alert_job(ALERT, 1), alert_job(ALERT_VARIANTS[variant], 2, company="Acme Analytics 2", source="glassdoor")]
    with recovery(monkeypatch, jobs):
        store_gate("job1")
        store_attempt("job2", status="no_description", official_status="OFFICIAL_NOT_FOUND")
        card = snapshot_card("job2")
        screen = Screen()
        rows = pending_verification_rows([card], [])
        render_pending_verification(screen, rows)
        assert select_job_open_target(card).url is None and screen.links == []
        assert [row["original_source_url"] for row in rows] == [ALERT_VARIANTS[variant]]   # provenance kept


@pytest.mark.parametrize("url", [OTHER_POSTING, ALERT + "?job=2", "https://jobs.jobfeed-one.test/view/1"],
                         ids=["path", "query", "host"])
def test_r21_a_distinct_posting_on_the_same_domain_stays_openable(monkeypatch, url):
    """Positive control: as an alert and as a recovered posting."""
    jobs = [alert_job(ALERT, 1), alert_job(url, 2, company="Acme Analytics 2"), alert_job(ALERT, 3, company="Acme Analytics 3")]
    with recovery(monkeypatch, jobs):
        store_gate("job1")
        store_attempt("job3", GATED_MESSAGE, **matched(url))
        assert select_job_open_target(snapshot_card("job2")).url == url
        assert select_job_open_target(snapshot_card("job3")).url == url
        assert select_job_open_target(card_job("job3")).url == url


@pytest.mark.parametrize("variant", ALERT_VARIANTS)
@pytest.mark.parametrize("field", ["resolved", "matched", "official"])
def test_r21_a_gated_alert_is_hidden_in_every_link_field(monkeypatch, field, variant):
    url = ALERT_VARIANTS[variant]
    stored_link = {"resolved": matched(url), "matched": dict(matched(url), official_status="MATCHED_UNVERIFIED"),
                   "official": dict(status="no_description", official_status="FOUND_VERIFIED", official_url=url)}[field]
    # job1 observed the gate itself; job2 came from another alert, and only job3 observed it.
    jobs = [alert_job(ALERT, 1), alert_job(GATE, 2, company="Acme Analytics 2"), alert_job(ALERT, 3, company="Acme Analytics 3")]
    with recovery(monkeypatch, jobs):
        store_attempt("job1", GATED_MESSAGE, **stored_link)
        store_attempt("job2", **stored_link)
        store_gate("job3")
        for key in ("job1", "job2"):
            card = snapshot_card(key)
            assert card["official_job_url" if field == "official" else "resolved_candidate_url"] == url
            assert select_job_open_target(card).url is None, key
        assert select_job_open_target(card_job("job1")).url is None


@pytest.mark.parametrize("own_evidence", [True, False], ids=["own_gate", "other_records_gate"])
def test_r21_a_link_the_card_rewrites_into_the_gated_url_is_hidden(monkeypatch, own_evidence):
    """A stored Greenhouse API address opens as its public page; that page is the gated alert."""
    public, api = ("https://job-boards.greenhouse.io/acmeanalytics/jobs/",
                   "https://boards-api.greenhouse.io/v1/boards/acmeanalytics/jobs/")
    jobs = [alert_job(public + "101", 1), alert_job(public + "101" if own_evidence else GATE, 2, company="Acme Analytics 2"),
            alert_job(GATE, 3, company="Acme Analytics 3")]
    with recovery(monkeypatch, jobs):
        store_gate("job1")
        store_attempt("job2", GATED_MESSAGE if own_evidence else None, **matched(api + "101"))
        store_attempt("job3", **matched(api + "202"))
        assert select_job_open_target(snapshot_card("job2")).url is None
        if own_evidence:
            assert select_job_open_target(card_job("job2")).url is None
        assert select_job_open_target(snapshot_card("job3")).url == public + "202"      # another posting: kept


def test_r21_another_records_gate_never_blocks_a_usable_alert(monkeypatch):
    """Only the gated candidate is dropped; the card's own alert remains."""
    jobs = [alert_job(ALERT, 1), alert_job(OTHER_POSTING, 2, company="Acme Analytics 2")]
    with recovery(monkeypatch, jobs):
        store_gate("job1")
        store_attempt("job2", **matched(ALERT))
        assert select_job_open_target(snapshot_card("job2")).url == OTHER_POSTING


def test_r21_a_distinct_recovered_posting_still_wins(monkeypatch):
    """Positive control: verified and matched postings elsewhere are untouched."""
    jobs = [alert_job(ALERT, 1), alert_job(ALERT, 2, company="Acme Analytics 2")]
    with recovery(monkeypatch, jobs):
        store_attempt("job1", GATED_MESSAGE, status="no_description", official_status="FOUND_VERIFIED", official_url=CAREERS_POST)
        store_attempt("job2", GATED_MESSAGE, **dict(matched(ATS_POST), official_status="MATCHED_UNVERIFIED"))
        assert select_job_open_target(snapshot_card("job1")).url == CAREERS_POST
        assert select_job_open_target(snapshot_card("job2")).url == ATS_POST


def test_r21_a_job_without_an_openable_link_stays_visible(monkeypatch):
    """Existing behaviour, pinned: the job is listed and its card says why there is no link."""
    jobs = [alert_job(ALERT, 1), alert_job(ALERT, 2, company="Acme Analytics 2", source="glassdoor")]
    with recovery(monkeypatch, jobs):
        store_gate("job1")
        store_gate("job2")
        loaded_jobs = load_all_jobs("synthetic-resume", for_session_snapshot=True)
        assert {"job1", "job2"} <= {job["record_key"] for job in loaded_jobs}
        assert {"job1", "job2"} <= {job["record_key"] for job in filter_jobs_by_review_filter(
            loaded_jobs, REVIEW_FILTER_ALL_RELEVANT)}
        assert [row["record_key"] for row in pending_verification_rows(loaded_jobs, [])] == ["job2"]
        for key in ("job1", "job2"):
            target = select_job_open_target(snapshot_card(key))
            assert target.url is None and target.label == "Link recovery pending"
            assert "leads to a membership page" in target.note
    app = compact_card_app(source="jobfeed", apply_url=ALERT, alert_url_gate="membership", resolved_candidate_url=None,
                           enrichment_status="policy_skipped", official_url_status="OFFICIAL_NOT_FOUND")
    assert not app.exception and app.subheader[0].value == "Senior Data Engineer"
    assert app.get("link_button") == []
    captions = " ".join(item.value for item in app.caption)
    assert "Link recovery pending" in captions and "leads to a membership page" in captions


@pytest.mark.parametrize("url", ["https://alerts.jobfeed-one.test:bad/view/1", "https://[bad/view/1"])
def test_r21_a_malformed_stored_url_never_stops_the_job_list(monkeypatch, url):
    """Positive control: such a URL is compared as written."""
    jobs = [alert_job(ALERT, 1), alert_job(OTHER_POSTING, 2, company="Acme Analytics 2")]
    with recovery(monkeypatch, jobs):
        store_gate("job1")
        store_attempt("job2", **matched(url))
        assert snapshot_card("job1")["alert_url_gate"] == "membership" and snapshot_card("job2") is not None


# ================================================ integration with P11 (PR #114)
def posting_cards():
    """The dashboard's consolidated cards (P11 grouping), by representative record."""
    return {job["record_key"]: job for job in load_all_jobs("synthetic-resume")}


def two_alerts(**second):
    return [alert_job(ALERT, 1), alert_job("https://alerts.jobfeed-two.test/view/9", 2, source="glassdoor", **second)]


@pytest.mark.grouping_off
def test_p11_alerts_recovered_to_one_ats_posting_share_a_card_status_and_queue_slot(monkeypatch):
    """R-01 recovers both alerts employer-first; P11 then treats them as one posting."""
    world = World({**ats_pages(), ALERT: redirect(GATE)})
    with recovery(monkeypatch, two_alerts()):
        run(world, ("job1", "job2"), name="P11_two_alerts_one_posting")
        assert [attempt(key)["official_url_status"] for key in ("job1", "job2")] == ["MATCHED_UNVERIFIED"] * 2
        assert len(set(posting_groups().values())) == 1
        cards = posting_cards()
        assert len(cards) == 1
        assert [select_job_open_target(card).url for card in cards.values()] == [ATS_POST]
        update_application_status("job1", "removed")
        assert {card["application_status"] for card in posting_cards().values()} == {"removed"}
        assert daily_selection({"job1", "job2"}, True) == []        # a handled posting is not recovered again
    assert "alert" not in world.order and "search" not in world.order


@pytest.mark.grouping_off
def test_p11_a_gate_seen_by_one_copy_never_hides_the_posting_the_copies_share(monkeypatch):
    """The gated alert stays hidden, the shared safe posting is offered, and each record keeps its own gate."""
    with recovery(monkeypatch, two_alerts()):
        run(World(ats_pages()), ("job1", "job2"))
        with database.get_connection() as connection:
            connection.execute("UPDATE job_enrichment_attempts SET error_message = ? WHERE record_key = 'job1'",
                               [GATED_MESSAGE])
        assert len(posting_cards()) == 1
        assert {key: snapshot_card(key)["alert_url_gate"] for key in ("job1", "job2")} == {
            "job1": "membership", "job2": None}
        for card in (*posting_cards().values(), snapshot_card("job1"), snapshot_card("job2")):
            assert select_job_open_target(card).url == ATS_POST


def test_p11_a_contradictory_copy_keeps_its_own_card_and_gate(monkeypatch):
    """P11 withholds a copy whose stored location contradicts the posting; R-01's gate stays on that card."""
    with recovery(monkeypatch, two_alerts()):
        run(World(ats_pages(page(location="San Diego, CA"))), ("job1", "job2"))
        assert len(posting_cards()) == 1
        with database.get_connection() as connection:
            connection.execute("UPDATE raw_jobs SET location = 'San Diego, CA' WHERE record_key = 'job1'")
            connection.execute("UPDATE raw_jobs SET location = 'Boston, MA' WHERE record_key = 'job2'")
            connection.execute("UPDATE job_enrichment_attempts SET official_resolved_location = 'Boston, MA',"
                               " error_message = ? WHERE record_key = 'job2'", [GATED_MESSAGE])
        cards = posting_cards()
        assert set(cards) == {"job1", "job2"} and len(set(posting_groups().values())) == 2
        assert (cards["job1"]["alert_url_gate"], cards["job2"]["alert_url_gate"]) == (None, "membership")


@pytest.mark.grouping_off
@pytest.mark.parametrize("requisition, supplied", [("REQ-999", False), ("REQ-456", True)], ids=["other", "same"])
def test_p11_a_supplied_description_never_changes_which_posting_a_record_is(monkeypatch, requisition, supplied):
    """R-01 may read the ATS copy of a careers posting for its text; P11's identity stays the linked posting."""
    ats = ats_pages(page(location="Austin, TX", req=requisition))
    careers_site = careers_pages(page(location="Austin, TX", req="REQ-456", description=PARTIAL_JD))
    with recovery(monkeypatch, [alert_job(ALERT, 1, location="Austin, TX"),
                                alert_job("https://alerts.jobfeed-two.test/view/9", 2, source="glassdoor",
                                          location="Austin, TX")]):
        run(World({**careers_site, **ats, ALERT: httpx.Response(404)}), ("job1",))
        run(World(ats), ("job2",))
        assert attempt("job1")["official_job_url"] == CAREERS_POST
        assert (stored("job1") == "FULL_JD") is supplied
        with database.get_connection() as connection:      # P11 reads a matched posting's identity from final_url
            assert connection.execute("SELECT final_url FROM job_enrichment_attempts ORDER BY record_key").fetchall() == [
                (CAREERS_POST,), (ATS_POST,)]
        assert attempt("job2")["official_url_status"] == "MATCHED_UNVERIFIED"
        groups = posting_groups()
        assert groups["job1"] != groups["job2"] and set(posting_cards()) == {"job1", "job2"}


def test_p11_card_shows_the_reused_score_and_the_recovery_state_together():
    app = compact_card_app(source="jobfeed", apply_url=ALERT, alert_url_gate="membership", resolved_candidate_url=None,
                           enrichment_status="policy_skipped", official_url_status="OFFICIAL_NOT_FOUND",
                           ai_score_scope="verified_posting")
    assert not app.exception and app.get("link_button") == []
    captions = " ".join(item.value for item in app.caption)
    assert "AI score reused from another copy of this posting." in captions and "Link recovery pending" in captions
