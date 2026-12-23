"""One host's HTTP 429 pauses that host, not the run; the jobs that needed it are deferred.

Offline: the real batch, resolver, save and planner over httpx.MockTransport and a scratch
database. The production run bebf56cb (December 23, 2026) stopped after 64 of 418 jobs.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from src import database, drain_enrichment_backlog as drain, enrich_jobs
from src import workflow_observability as obs
from src.drain_enrichment_backlog import RateLimitGuard
from src.enrichment import ats, employer_careers, public_search
from src.enrichment.job_description import create_http_client, fetch_job_description
from src.enrichment.rate_limit_cooldown import RATE_LIMIT_DEFERRED
from src.test_daily_workflow_service import disposable_enrichment_database
from src.test_p16_independent_budgets import FULL_TEXT, attempt, new_job, pending, planned, seed, seed_attempt
from src.ui import daily_workflow_service as service

GREENHOUSE = "boards-api.greenhouse.io"
LEVER = "api.lever.co"
T0 = datetime(2026, 12, 23, 9, tzinfo=timezone.utc).timestamp()


def posting(title, company):
    import json
    data = json.dumps({"@context": "https://schema.org", "@type": "JobPosting", "title": title, "description": FULL_TEXT,
                       "hiringOrganization": {"@type": "Organization", "name": company},
                       "jobLocationType": "TELECOMMUTE"})
    return (f'<html><head><script type="application/ld+json">{data}</script></head>'
            f"<body><h1>{title}</h1><p>{FULL_TEXT}</p></body></html>")


class Web:
    """Answers by host: 429 where listed, saved pages, Tavily hits; anything else is a 404."""

    def __init__(self, limited=(), pages=None, hits=(), headers=None):
        self.limited, self.pages, self.hits = set(limited), dict(pages or {}), list(hits)
        self.headers = headers or {}
        self.sent: list[str] = []

    def __call__(self, request):
        url = str(request.url)
        self.sent.append(url)
        if url == public_search.TAVILY_URL:
            return httpx.Response(200, request=request, json={"results": [
                {"url": hit, "title": "Senior Data Engineer", "content": ""} for hit in self.hits]})
        if request.url.host in self.limited:
            return httpx.Response(429, headers=self.headers, text="slow down", request=request)
        page = self.pages.get(url)
        if page is None:
            return httpx.Response(404, text="missing", request=request)
        if isinstance(page, str):
            return httpx.Response(200, headers={"content-type": "text/html"}, text=page, request=request)
        return httpx.Response(200, json=page, request=request)

    def to(self, host):
        return [url for url in self.sent if urlsplit(url).hostname == host]


@pytest.fixture
def world(monkeypatch, tmp_path):
    """The daily run with only the network replaced."""
    monkeypatch.setenv("TAVILY_API_KEY", "test-only-key")
    monkeypatch.delenv("SERPER_API_KEY", raising=False)
    monkeypatch.delenv("PUBLIC_SEARCH_PROVIDER", raising=False)
    monkeypatch.setattr(enrich_jobs.time, "sleep", lambda _: None)
    monkeypatch.setattr(service, "checkpoint_path", lambda: tmp_path / "cursor")
    monkeypatch.setattr(service, "refresh_rule_matches", lambda: 0)
    monkeypatch.setattr("src.enrichment.official_job_resolver.fetch_dynamic_job_description", lambda url: None)
    for cache in (ats.ATS_DISCOVERY_CACHE, employer_careers.CAREERS_CACHE):
        cache.clear()

    def run(web, jobs=(), budget=100):
        def client(*args, **kwargs):
            made = create_http_client()
            made._transport = httpx.MockTransport(web)
            made._mounts = {}
            return made
        monkeypatch.setattr(service, "create_http_client", client)
        if jobs:
            seed(jobs)
        return service.run_description_enrichment(resume_hash="x", search_request_limit=budget)
    with disposable_enrichment_database():
        yield run


def guarded(web, clock=None, guard=None):
    guard = guard or (RateLimitGuard(clock=clock) if clock else RateLimitGuard())
    client = httpx.Client(transport=httpx.MockTransport(web), follow_redirects=True)
    guard.install(client)
    return client, guard


# --- The run goes on ---------------------------------------------------------------------

def test_one_rate_limited_board_host_does_not_stop_the_run(world):
    web = Web(limited=[GREENHOUSE])
    result = world(web, [new_job(n) for n in range(1, 13)])
    assert result.jobs_processed == 12 and result.queue_coverage["stop_reason"] is None
    assert len(web.to(GREENHOUSE)) == 1                        # paused after its first 429
    assert len(web.to(LEVER)) >= 12                            # every job still tried the other hosts
    assert result.queue_coverage["postings"]["rate_limit"] == 0


def test_jobs_that_needed_a_paused_host_are_deferred_and_stay_eligible(world):
    web = Web(limited=[GREENHOUSE])
    result = world(web, [new_job(n) for n in range(1, 5)])
    counts = result.queue_coverage["postings"]
    assert counts["host_cooldown"] == counts["remaining"] == 4 and counts["unsuccessful"] == 0
    assert result.rate_limit_deferred == 4 and result.genuine_failures == 0
    # The unfinished ATS stage is not bypassed: no paid search and no alert is used up.
    assert not web.to("api.tavily.com") and not web.to("jobs.example-source.test")
    assert all(attempt(f"job{n}") is None and pending(f"job{n}") is None for n in range(1, 5))
    assert {job["record_key"] for job in planned(retry_failed=False)[0]} == {"job1", "job2", "job3", "job4"}


def test_a_deferral_keeps_the_earlier_outcome_and_attempt_count(world):
    seed([new_job(1)])
    long_ago = datetime.now(timezone.utc) - timedelta(days=60)
    seed_attempt("job1", status="no_description", attempt_count=3, attempted_at=long_ago,
                 official_status="OFFICIAL_NOT_FOUND", official_source="search", official_at=long_ago)
    before = attempt("job1")
    result = world(Web(limited=[GREENHOUSE]))
    assert result.jobs_processed == 1 and result.rate_limit_deferred == 1
    assert attempt("job1") == before and len(planned()[0]) == 1


def test_a_deferred_job_is_finished_by_the_next_run(world):
    world(Web(limited=[GREENHOUSE]), [new_job(1)])
    board = {"jobs": [{"id": 101, "title": "Senior Data Engineer", "location": {"name": "Remote"},
                       "absolute_url": "https://boards.greenhouse.io/acmeanalytics1/jobs/101"}]}
    web = Web(pages={f"https://{GREENHOUSE}/v1/boards/acmeanalytics1/jobs?content=true": board,
                     "https://boards.greenhouse.io/acmeanalytics1/jobs/101": posting("Senior Data Engineer", "Acme Analytics 1")})
    result = world(web)
    assert result.descriptions_updated == 1 and result.queue_coverage["postings"]["recovered"] == 1


def test_a_job_completed_by_another_host_is_not_deferred(world):
    lever = [{"id": "0f8fad5b-d9cb-469f-a165-70867728950e", "text": "Senior Data Engineer",
              "categories": {"location": "Remote"},
              "hostedUrl": "https://jobs.lever.co/acmeanalytics1/0f8fad5b-d9cb-469f-a165-70867728950e"}]
    web = Web(limited=[GREENHOUSE], pages={
        f"https://{LEVER}/v0/postings/acmeanalytics1?mode=json": lever,
        lever[0]["hostedUrl"]: posting("Senior Data Engineer", "Acme Analytics 1")})
    result = world(web, [new_job(1)])
    assert result.descriptions_updated == 1 and result.rate_limit_deferred == 0
    assert result.queue_coverage["postings"]["completed"] == 1


def test_a_posting_found_by_search_on_a_paused_host_is_not_a_miss(world):
    tenant = "acmeanalytics.wd5.myworkdayjobs.com"
    web = Web(limited=[tenant], hits=[f"https://{tenant}/en-US/careers/job/Remote/Senior-Data-Engineer_R83"])
    result = world(web, [new_job(1), new_job(2)])
    assert len(web.to(tenant)) == 1 and result.rate_limit_deferred == 2
    assert attempt("job1") is None and attempt("job2") is None and len(planned()[0]) == 2


def test_an_unrelated_site_in_the_search_results_is_paused_but_defers_no_job(world):
    """trabajo.org answered 429 three times in the run: it was only a possible company site."""
    web = Web(limited=["us.trabajo.org"], hits=["https://us.trabajo.org/"])
    result = world(web, [new_job(1), new_job(2)])
    assert len(web.to("us.trabajo.org")) == 1 and result.rate_limit_deferred == 0
    assert attempt("job1")["official_url_status"] == "OFFICIAL_NOT_FOUND"
    assert len(web.to("api.tavily.com")) == 2                  # never paid for again: the search is saved


def test_a_rate_limited_alert_site_leaves_only_the_alert_owed(world):
    web = Web(limited=["jobs.example-source.test"])
    result = world(web, [new_job(1), new_job(2)])
    assert len(web.to("jobs.example-source.test")) == 1 and result.rate_limit_deferred == 2
    for key in ("job1", "job2"):
        saved = attempt(key)
        assert saved["status"] == "official_resolution_only" and saved["attempt_count"] == 0
        assert saved["official_url_status"] == "OFFICIAL_NOT_FOUND"     # the finished search is kept
    assert len(planned(retry_failed=False)[0]) == 2


def test_a_link_found_before_the_pause_is_saved_and_the_description_stays_owed(world, monkeypatch):
    from dataclasses import replace
    from src.enrichment import official_job_resolver as resolver
    from src.test_p16_independent_budgets import EmployerStages
    found = EmployerStages("job1")

    def stage(job, client, **kwargs):
        resolution = found(job, client, **kwargs)
        client.get(f"https://{GREENHOUSE}/v1/boards/acme/jobs")
        short = replace(resolution.description_result, description="Build data pipelines.", word_count=3)
        return replace(resolution, description_result=short)
    monkeypatch.setattr(enrich_jobs, "resolve_official_job", stage)
    result = world(Web(limited=[GREENHOUSE]), [new_job(1)])
    saved = attempt("job1")
    assert saved["official_url_status"] == resolver.OFFICIAL_MATCHED_UNVERIFIED and saved["attempt_count"] == 0
    assert result.rate_limit_deferred == 1 and result.queue_coverage["postings"]["remaining"] == 1
    assert [job["record_key"] for job in planned(retry_failed=False)[0]] == ["job1"]


# --- Pausing one host ----------------------------------------------------------------------

def test_retry_after_is_honoured_and_a_host_is_never_asked_early():
    now = [T0]
    web = Web(limited=[GREENHOUSE], headers={"retry-after": "120"})
    client, _ = guarded(web, lambda: now[0])
    assert client.get(f"https://{GREENHOUSE}/a").status_code == 429
    for later in (1, 60, 119):
        now[0] = T0 + later
        with pytest.raises(httpx.RequestError):
            client.get(f"https://{GREENHOUSE}/b")
    assert client.get(f"https://{LEVER}/other").status_code == 404
    web.limited.clear()
    now[0] = T0 + 120
    assert client.get(f"https://{GREENHOUSE}/b").status_code == 404 and len(web.to(GREENHOUSE)) == 2


@pytest.mark.parametrize("headers", [{}, {"retry-after": "soon"}, {"retry-after": "0"}])
def test_without_a_usable_retry_after_the_host_is_paused_for_the_rest_of_the_run(headers):
    now = [T0]
    client, _ = guarded(Web(limited=[GREENHOUSE], headers=headers), lambda: now[0])
    client.get(f"https://{GREENHOUSE}/a")
    now[0] = T0 + 24 * 3600
    with pytest.raises(httpx.RequestError):
        client.get(f"https://{GREENHOUSE}/b")


def test_a_redirect_to_a_paused_host_is_refused():
    def web(request):
        if request.url.host == "links.example":
            return httpx.Response(302, headers={"location": "https://busy.example/job"}, request=request)
        return httpx.Response(429, request=request)
    client, guard = guarded(web)
    client.get("https://busy.example/")
    result = fetch_job_description("https://links.example/x", client)
    assert result.status == RATE_LIMIT_DEFERRED and guard.total == 1


def test_a_429_page_is_not_reused_after_the_pause_ends():
    now = [T0]
    web = Web(limited=["acme.com"], headers={"retry-after": "30"}, pages={"https://acme.com/": "<html>Acme</html>"})
    client, _ = guarded(web, lambda: now[0])
    pages = employer_careers.PublicPages(client, [])
    assert pages.get("https://acme.com/") is None
    web.limited.clear()
    now[0] = T0 + 31
    assert pages.get("https://acme.com/") is not None


# --- Stopping the whole run ------------------------------------------------------------------

def limited(guard, *hosts):
    for host in hosts:
        guard.observe(httpx.Response(429, request=httpx.Request("GET", f"https://{host}/x")))


def test_the_run_stops_only_when_five_hosts_answer_429_close_together():
    now = [T0]
    guard = RateLimitGuard(clock=lambda: now[0])
    limited(guard, *["one.example"] * 30)
    assert not guard.stopped
    limited(guard, "two.example", "three.example", "four.example")
    assert not guard.stopped
    limited(guard, "five.example")
    assert guard.stopped


def test_five_hosts_spread_over_the_run_do_not_stop_it():
    now = [T0]
    guard = RateLimitGuard(clock=lambda: now[0])
    for number in range(12):
        limited(guard, f"host{number}.example")
        now[0] += 60
    assert not guard.stopped and guard.total == 12


def test_search_providers_and_linkedin_keep_their_own_protection():
    guard = RateLimitGuard()
    limited(guard, "api.tavily.com", "google.serper.dev", "duckduckgo.com", "html.duckduckgo.com", "a.example",
            "b.example", "c.example")
    assert guard.total == 3 and not guard.stopped
    web = Web(limited=["www.linkedin.com"], headers={"retry-after": "60"})
    client, _ = guarded(web, guard=guard)
    first = fetch_job_description("https://www.linkedin.com/jobs/view/1/", client)
    second = fetch_job_description("https://www.linkedin.com/jobs/view/2/", client)
    assert first.status == "blocked" and second.access_signal == "cooldown:linkedin"
    assert client.linkedin_cooldown.rate_limited == 1 and client.linkedin_cooldown.skipped == 1


def test_five_rate_limited_hosts_stop_the_daily_run(world, monkeypatch):
    hosts = iter(f"site{n}.example" for n in range(50))
    original = enrich_jobs.process_enrichment_job

    def work(job, client, **kwargs):
        client.get(f"https://{next(hosts)}/")
        return original(job=job, client=client, **kwargs)
    monkeypatch.setattr(enrich_jobs, "process_enrichment_job", work)
    web = Web(limited=[f"site{n}.example" for n in range(50)])
    report = world(web, [new_job(n) for n in range(1, 9)]).queue_coverage
    assert report["stop_reason"] == "global_rate_limit" and report["postings"]["attempted"] == 5


def test_the_backlog_drain_continues_when_one_host_limits_every_job():
    guard, saved = RateLimitGuard(), []
    queue = [dict(record_key=str(n), title="Data Engineer", company_name="Acme", attempt_count=0,
                  needs_description_enrichment=True, description_state="NEEDS_ENRICHMENT") for n in range(9)]

    def work(job, client):
        limited(guard, "busy.example")
        saved.append(job["record_key"])
        return SimpleNamespace(result=SimpleNamespace(http_status=429, word_count=0), stored_status="blocked",
                               stored_error="HTTP 429", official_resolution=None, updated=False)
    with disposable_enrichment_database():
        enrich_jobs.initialize_enrichment_tables()
        report = drain.drain(None, loader=lambda: [j for j in queue if j["record_key"] not in saved], processor=work,
                             guard=guard, emit=lambda line: None, sleeper=lambda seconds: None)
    assert report["processed"] == 9 and report["stop_reason"] is None
    (host,) = report["rate_limited_hosts"]
    assert host["host"] == "busy.example" and host["responses"] == 9


# --- The log -----------------------------------------------------------------------------------

def test_every_paused_host_is_logged_with_its_count_and_deferred_jobs(world, monkeypatch, tmp_path):
    monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "1")
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "observability"))
    recording = obs.Workflow("daily")
    with obs.bind(recording):
        result = world(Web(limited=[GREENHOUSE], headers={"retry-after": "3600"}), [new_job(n) for n in range(1, 4)])
    recording.finish()
    (line,) = [line for line in result.log_lines if line.startswith("Rate-limited host")]
    for part in (GREENHOUSE, "greenhouse job board", "HTTP 429 responses: 1", "jobs deferred: 3", "Retry-After"):
        assert part in line
    (saved,) = [line for line in (recording.directory / "workflow.log").read_text().splitlines()
                if line.startswith("Rate-limited host")]
    for part in (f"url=https://{GREENHOUSE}", "platform=greenhouse", "rate_limit_responses=1", "jobs_deferred=3"):
        assert part in saved


# --- Activity checks in the same run ------------------------------------------------------------

def test_activity_checks_do_not_ask_a_host_the_run_paused(world, monkeypatch):
    from src import actionability
    url = "https://boards.greenhouse.io/acme/jobs/1"
    guard = RateLimitGuard()
    limited(guard, "boards.greenhouse.io")
    web = Web()
    monkeypatch.setattr(actionability, "create_http_client", lambda **kwargs: httpx.Client(
        transport=httpx.MockTransport(web)))
    monkeypatch.setattr(actionability, "trusted_key", lambda job: "greenhouse:1")
    monkeypatch.setattr(actionability, "is_fit_recommended", lambda job: True)
    job = dict(new_job(1), official_job_url=url, official_url_status="FOUND_VERIFIED")
    seed([job])
    metrics = actionability.refresh_daily([job], guard=guard)
    assert not web.sent and metrics["deferred"] == 1 and metrics["checks"] == 0
    with database.get_connection() as connection:
        assert not connection.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_name = 'job_actionability'").fetchone() or \
            not connection.execute("SELECT 1 FROM job_actionability").fetchone()
