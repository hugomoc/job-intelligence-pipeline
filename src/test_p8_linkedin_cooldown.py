"""P8: run-scoped LinkedIn rate-limit cooldown.

Mocked HTTP (httpx.MockTransport) and an injectable clock only. No live
requests, browser, proxy or paid search calls.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from src import database, enrich_jobs
from src.enrichment import official_job_resolver, rate_limit_cooldown, retrieval_diagnostics
from src.enrichment.job_description import create_http_client, fetch_job_description
from src.enrichment.rate_limit_cooldown import (
    COOLDOWN_SIGNAL, DEFAULT_FALLBACK_SECONDS, RATE_LIMIT_DEFERRED, LinkedInCooldown, retry_after_seconds,
)
from src.test_daily_workflow_service import disposable_enrichment_database
from src.test_enrich_jobs_official_retry import create_supporting_tables

T0 = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc).timestamp()
LINKEDIN = "https://www.linkedin.com/jobs/view/{}/"
GREENHOUSE = "https://job-boards.greenhouse.io/acme/jobs/{}"
EMPLOYER = "https://careers.acme.example/jobs/{}"
PAGE = "<html><body><h1>Data Engineer</h1><p>Build pipelines.</p></body></html>"


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


class Site:
    """Mock transport: per-URL responses, recording every request actually sent."""

    def __init__(self, responses=None, default=200):
        self.responses = dict(responses or {})
        self.default = default
        self.sent: list[str] = []

    def __call__(self, request):
        url = str(request.url)
        self.sent.append(url)
        status, headers = self.responses.get(url, (self.default, {}))
        return httpx.Response(status, headers={"content-type": "text/html", **headers}, text=PAGE,
                              request=request)

    def linkedin(self):
        return [url for url in self.sent if "linkedin.com" in url]


def client_for(site, clock):
    client = httpx.Client(transport=httpx.MockTransport(site), follow_redirects=True)
    client.linkedin_cooldown = LinkedInCooldown(clock=clock)
    return client


def limited(headers=None):
    return (429, headers or {})


# ------------------------------------------------------------- cooldown core
def test_successful_linkedin_request_before_any_cooldown():
    site, clock = Site(), Clock()
    with client_for(site, clock) as client:
        result = fetch_job_description(LINKEDIN.format(1), client)
    assert site.linkedin() == [LINKEDIN.format(1)]
    assert result.status != RATE_LIMIT_DEFERRED and result.http_status == 200
    assert not client.linkedin_cooldown.active() and client.linkedin_cooldown.rate_limited == 0


def test_first_429_establishes_cooldown_and_distinct_postings_send_no_request():
    site, clock = Site({LINKEDIN.format(1): limited()}), Clock()
    with client_for(site, clock) as client:
        first = fetch_job_description(LINKEDIN.format(1), client)
        later = [fetch_job_description(LINKEDIN.format(n), client) for n in (2, 3, 4)]
    cooldown = client.linkedin_cooldown
    assert first.status == "blocked" and first.http_status == 429 and first.access_signal == "http_429"
    assert cooldown.rate_limited == 1 and cooldown.active()
    assert cooldown.until == T0 + DEFAULT_FALLBACK_SECONDS and cooldown.basis == "fallback"
    # Different posting IDs do not bypass the cooldown and send nothing.
    assert site.linkedin() == [LINKEDIN.format(1)]
    assert all(r.status == RATE_LIMIT_DEFERRED and r.http_status is None for r in later)
    assert all(r.access_signal == COOLDOWN_SIGNAL and "429" not in r.error_message for r in later)
    assert cooldown.skipped == 3


def test_cooldown_applies_to_every_linkedin_host_and_redirect_hop():
    site, clock = Site({LINKEDIN.format(1): limited(),
                        "https://lnkd.example/x": (302, {"location": LINKEDIN.format(9)})}), Clock()
    with client_for(site, clock) as client:
        fetch_job_description(LINKEDIN.format(1), client)
        redirected = fetch_job_description("https://lnkd.example/x", client)
        mobile = fetch_job_description("https://linkedin.com/jobs/view/5/", client)
    assert redirected.status == RATE_LIMIT_DEFERRED and mobile.status == RATE_LIMIT_DEFERRED
    assert LINKEDIN.format(9) not in site.sent and "https://linkedin.com/jobs/view/5/" not in site.sent


@pytest.mark.parametrize("header,expected", [
    ({"retry-after": "120"}, 120.0),
    ({"retry-after": format_datetime(datetime.fromtimestamp(T0 + 300, tz=timezone.utc), usegmt=True)}, 300.0),
])
def test_valid_retry_after_seconds_and_http_date_are_honoured(header, expected):
    site, clock = Site({LINKEDIN.format(1): limited(header)}), Clock()
    with client_for(site, clock) as client:
        fetch_job_description(LINKEDIN.format(1), client)
    assert client.linkedin_cooldown.until == pytest.approx(T0 + expected)
    assert client.linkedin_cooldown.basis == "retry_after"


@pytest.mark.parametrize("header", [
    {}, {"retry-after": ""}, {"retry-after": "soon"}, {"retry-after": "-5"}, {"retry-after": "1.5e3x"},
    {"retry-after": "0"},
    {"retry-after": format_datetime(datetime.fromtimestamp(T0 - 60, tz=timezone.utc), usegmt=True)},
    {"retry-after": "Mon, 99 Foo 2026 25:61:00 GMT"},
])
def test_missing_invalid_zero_or_expired_retry_after_uses_the_fallback(header):
    site, clock = Site({LINKEDIN.format(1): limited(header)}), Clock()
    with client_for(site, clock) as client:
        fetch_job_description(LINKEDIN.format(1), client)
    assert client.linkedin_cooldown.until == T0 + DEFAULT_FALLBACK_SECONDS
    assert client.linkedin_cooldown.basis == "fallback"


def test_retry_after_parser():
    assert retry_after_seconds("90", T0) == 90.0
    assert retry_after_seconds(" 7 ", T0) == 7.0
    assert retry_after_seconds("0", T0) is None and retry_after_seconds(None, T0) is None
    assert retry_after_seconds("Wed, 21 Oct 2015 07:28:00 GMT", T0) is None   # in the past


def test_fallback_is_configurable_and_invalid_configuration_is_ignored(monkeypatch):
    monkeypatch.setenv(rate_limit_cooldown.FALLBACK_ENVIRONMENT, "600")
    assert rate_limit_cooldown.fallback_seconds() == 600
    for value in ("0", "-1", "abc", "inf", "nan"):
        monkeypatch.setenv(rate_limit_cooldown.FALLBACK_ENVIRONMENT, value)
        assert rate_limit_cooldown.fallback_seconds() == DEFAULT_FALLBACK_SECONDS


def test_cooldown_expiry_permits_another_request():
    site, clock = Site({LINKEDIN.format(1): limited({"retry-after": "60"})}), Clock()
    with client_for(site, clock) as client:
        fetch_job_description(LINKEDIN.format(1), client)
        clock.now = T0 + 59
        assert fetch_job_description(LINKEDIN.format(2), client).status == RATE_LIMIT_DEFERRED
        clock.now = T0 + 60
        after = fetch_job_description(LINKEDIN.format(2), client)
    assert after.status != RATE_LIMIT_DEFERRED and after.http_status == 200
    assert site.linkedin() == [LINKEDIN.format(1), LINKEDIN.format(2)]


def test_repeated_skips_do_not_extend_the_cooldown():
    site, clock = Site({LINKEDIN.format(1): limited({"retry-after": "100"})}), Clock()
    with client_for(site, clock) as client:
        fetch_job_description(LINKEDIN.format(1), client)
        until = client.linkedin_cooldown.until
        for step in range(1, 50):
            clock.now = T0 + step
            fetch_job_description(LINKEDIN.format(100 + step), client)
        assert client.linkedin_cooldown.until == until and client.linkedin_cooldown.skipped == 49
        clock.now = T0 + 100
        assert fetch_job_description(LINKEDIN.format(999), client).http_status == 200


def test_a_new_429_after_expiry_starts_a_new_cooldown():
    site, clock = Site({LINKEDIN.format(1): limited({"retry-after": "10"}),
                        LINKEDIN.format(2): limited({"retry-after": "20"})}), Clock()
    with client_for(site, clock) as client:
        fetch_job_description(LINKEDIN.format(1), client)
        clock.now = T0 + 10
        fetch_job_description(LINKEDIN.format(2), client)
    assert client.linkedin_cooldown.until == T0 + 30 and client.linkedin_cooldown.rate_limited == 2


def test_employer_ats_and_unrelated_domains_are_not_affected():
    site, clock = Site({LINKEDIN.format(1): limited()}), Clock()
    with client_for(site, clock) as client:
        fetch_job_description(LINKEDIN.format(1), client)
        others = [fetch_job_description(url, client) for url in (
            GREENHOUSE.format(7), EMPLOYER.format(8), "https://www.indeed.com/viewjob?jk=1",
            "https://notlinkedin.com/jobs/view/1/", "https://linkedin.com.evil.example/jobs/view/1/")]
    assert all(r.status != RATE_LIMIT_DEFERRED and r.http_status == 200 for r in others)
    assert len(site.sent) == 6


def test_rate_limits_from_other_domains_do_not_start_a_linkedin_cooldown():
    site, clock = Site({GREENHOUSE.format(7): limited(), EMPLOYER.format(8): limited()}), Clock()
    with client_for(site, clock) as client:
        fetch_job_description(GREENHOUSE.format(7), client)
        fetch_job_description(EMPLOYER.format(8), client)
        result = fetch_job_description(LINKEDIN.format(1), client)
    assert not client.linkedin_cooldown.active() and result.http_status == 200


def test_cooldown_is_per_client_run_and_installed_once():
    with create_http_client() as first, create_http_client() as second:
        assert first.linkedin_cooldown is not second.linkedin_cooldown
        hooks = list(first.event_hooks["request"])
        from src.enrichment.retrieval_policy import protect_http_client
        protect_http_client(first)
        protect_http_client(first)
        assert first.event_hooks["request"] == hooks
        assert first.event_hooks["response"].count(first.linkedin_cooldown.response_hook) == 1


def test_no_sleep_while_waiting(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: pytest.fail("cooldown must not sleep"))
    site, clock = Site({LINKEDIN.format(1): limited({"retry-after": "3600"})}), Clock()
    with client_for(site, clock) as client:
        for n in range(1, 20):
            fetch_job_description(LINKEDIN.format(n), client)


# ---------------------------------------------------------------- diagnostics
def test_diagnostics_distinguish_rate_limited_from_cooldown_skipped():
    site, clock = Site({LINKEDIN.format(1): limited()}), Clock()
    job = {"record_key": "diag"}
    with client_for(site, clock) as client:
        first = fetch_job_description(LINKEDIN.format(1), client)
        second = fetch_job_description(LINKEDIN.format(2), client)
    limited_entry = retrieval_diagnostics.record(job, stage="source", url=LINKEDIN.format(1), result=first)
    skipped_entry = retrieval_diagnostics.record(job, stage="source", url=LINKEDIN.format(2), result=second,
                                                 method="cooldown_skip")
    assert limited_entry["access"] == retrieval_diagnostics.RATE_LIMITED and limited_entry["http_status"] == 429
    assert limited_entry["failure"] == retrieval_diagnostics.RATE_LIMITED
    assert skipped_entry["access"] == retrieval_diagnostics.RATE_LIMIT_COOLDOWN
    assert skipped_entry["http_status"] is None and skipped_entry["failure"] is None
    assert "request not sent" in skipped_entry["uncertainty"]
    assert "rate_limit_cooldown_skipped" in retrieval_diagnostics.format_line(skipped_entry)


# ------------------------------------------- enrichment batch (scratch DB)
NOW = datetime.now(timezone.utc)


def linkedin_jobs(count, **extra):
    return [dict(record_key=f"li{n}", job_fingerprint=f"fp-li{n}", source="linkedin", source_job_id=str(n),
                 title="Senior Data Engineer", company_name=f"Employer {n}", location="Remote",
                 apply_url=LINKEDIN.format(4400000000 + n), application_status="new",
                 discovered_at=NOW - timedelta(minutes=n), needs_description_enrichment=True,
                 description="", description_state="NEEDS_ENRICHMENT", current_word_count=0,
                 rule_score=100 - n, **extra)
            for n in range(1, count + 1)]


def seed(jobs):
    create_supporting_tables()
    with database.get_connection() as connection:
        for job in jobs:
            connection.execute(
                "INSERT INTO raw_jobs (record_key, job_fingerprint, source, source_job_id, title, company_name,"
                " apply_url, discovered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [job[k] for k in ("record_key", "job_fingerprint", "source", "source_job_id", "title",
                                  "company_name", "apply_url", "discovered_at")])


def not_found(stages):
    return official_job_resolver.OfficialJobResolutionResult(
        status=official_job_resolver.OFFICIAL_NOT_FOUND, official_job_url=None,
        official_url_source="employer" if official_job_resolver.SEARCH_STAGE not in stages else "search",
        official_url_resolved_at=datetime.now(timezone.utc), official_url_confidence=None,
        official_url_validation_reason="synthetic: nothing found", resolved_title=None,
        resolved_company=None, resolved_location=None)


class Discovery:
    """Stands in for employer/ATS discovery and public search; records stages per job."""

    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []

    def __call__(self, job, client, stages=None, **kwargs):
        stages = tuple(stages or ())
        self.calls.append((job["record_key"], stages))
        return not_found(stages)

    def searches(self):
        return [key for key, stages in self.calls if official_job_resolver.SEARCH_STAGE in stages]

    def employer(self):
        return [key for key, stages in self.calls if official_job_resolver.DIRECT_STAGE in stages]


def run_batch(jobs, site, clock, monkeypatch):
    discovery = Discovery()
    monkeypatch.setattr(enrich_jobs, "resolve_official_job", discovery)
    with client_for(site, clock) as client:
        summary = enrich_jobs.process_enrichment_batch(jobs, client)
    return summary, discovery, client.linkedin_cooldown


def attempt_rows():
    with database.get_connection() as connection:
        return connection.execute(
            "SELECT record_key, status, attempt_count, http_status FROM job_enrichment_attempts ORDER BY 1"
        ).fetchall()


def test_batch_defers_linkedin_jobs_during_cooldown_and_keeps_employer_discovery(monkeypatch):
    jobs = linkedin_jobs(4)
    site, clock = Site({jobs[0]["apply_url"]: limited()}), Clock()
    with disposable_enrichment_database():
        seed(jobs)
        selected = enrich_jobs.load_jobs_to_enrich(10, 80, None, False, False)
        summary, discovery, cooldown = run_batch(selected, site, clock, monkeypatch)
        # One LinkedIn request; three avoided.
        assert site.linkedin() == [jobs[0]["apply_url"]]
        assert cooldown.rate_limited == 1 and cooldown.skipped == 3
        # Employer/ATS discovery ran for every job, deferred ones included.
        assert sorted(discovery.employer()) == ["li1", "li2", "li3", "li4"]
        # R-01: public search precedes LinkedIn, so it completes for every job.
        assert discovery.searches() == ["li1", "li2", "li3", "li4"]
        # Only the real 429 is a failed attempt. The completed (paid) search of a
        # deferred job is recorded without one, so it is not repeated.
        assert attempt_rows() == [("li1", "blocked", 1, 429),
                                  *((key, "official_resolution_only", 0, None) for key in ("li2", "li3", "li4"))]
        assert summary.totals[RATE_LIMIT_DEFERRED] == 3 and summary.totals["blocked"] == 1
        # Deferred jobs stay eligible for a later run without the retry toggle,
        # for the LinkedIn page only (their employer search is complete).
        later = enrich_jobs.load_jobs_to_enrich(10, 80, None, False, False)
        assert sorted(j["record_key"] for j in later) == ["li2", "li3", "li4"]
        assert all(j["needs_description_enrichment"] and not j["needs_official_resolution"]
                   and not j.get("attempt_count") for j in later)
        log = "\n".join(summary.log_lines)
        assert "1 HTTP 429 response(s); 3 LinkedIn request(s) not sent during cooldown" in log
        assert "jobs deferred without a failed attempt: 3" in log
        assert "access=rate_limited" in log and "access=rate_limit_cooldown_skipped" in log
        assert "method=cooldown_skip" in log


def test_without_a_429_the_batch_is_unchanged(monkeypatch):
    jobs = linkedin_jobs(3)
    site, clock = Site(), Clock()
    with disposable_enrichment_database():
        seed(jobs)
        selected = enrich_jobs.load_jobs_to_enrich(10, 80, None, False, False)
        summary, discovery, cooldown = run_batch(selected, site, clock, monkeypatch)
        assert len(site.linkedin()) == 3 and cooldown.skipped == 0
        assert RATE_LIMIT_DEFERRED not in summary.totals
        assert [row[0] for row in attempt_rows()] == ["li1", "li2", "li3"]


def test_cooldown_expiry_mid_batch_resumes_linkedin_requests(monkeypatch):
    jobs = linkedin_jobs(3)
    site, clock = Site({jobs[0]["apply_url"]: limited({"retry-after": "5"})}), Clock()
    original = enrich_jobs.process_enrichment_job

    def advancing(job, client, **kwargs):
        try:
            return original(job=job, client=client, **kwargs)
        finally:
            clock.now += 3   # each job takes three seconds of simulated time
    monkeypatch.setattr(enrich_jobs, "process_enrichment_job", advancing)
    with disposable_enrichment_database():
        seed(jobs)
        selected = enrich_jobs.load_jobs_to_enrich(10, 80, None, False, False)
        summary, _, cooldown = run_batch(selected, site, clock, monkeypatch)
    assert site.linkedin() == [jobs[0]["apply_url"], jobs[2]["apply_url"]]   # job 2 deferred, job 3 sent
    assert cooldown.skipped == 1 and summary.totals[RATE_LIMIT_DEFERRED] == 1


def test_deferral_preserves_existing_state_and_exclusion_evidence(monkeypatch):
    from src.actionability import recorded_exclusion
    jobs = linkedin_jobs(2)
    site, clock = Site({jobs[0]["apply_url"]: limited()}), Clock()
    official = "https://job-boards.greenhouse.io/acme/jobs/55"
    jobs[1].update(official_job_url=official, actionability_status="INACTIVE",
                   actionability_official_url=official, actionability_checked_at="2026-12-01T00:00:00+00:00",
                   actionability_reason="Exact posting explicitly reports closed/removed")
    before = dict(jobs[1])
    with disposable_enrichment_database():
        seed(jobs)
        summary, _, _ = run_batch(jobs, site, clock, monkeypatch)
        assert attempt_rows() == [("li1", "blocked", 1, 429), ("li2", "official_resolution_only", 0, None)]
    for key in ("actionability_status", "actionability_official_url", "actionability_reason",
                "official_job_url", "needs_description_enrichment", "description_state"):
        assert jobs[1][key] == before[key]
    assert recorded_exclusion(jobs[1]) == "INACTIVE"
    assert not jobs[1].get("previous_status") and not jobs[1].get("attempt_count")


@pytest.mark.parametrize("status", [official_job_resolver.OFFICIAL_ERROR,
                                    official_job_resolver.OFFICIAL_SEARCH_DEFERRED, None])
def test_deferred_save_writes_nothing_when_no_search_completed(status):
    resolution = None if status is None else SimpleNamespace(status=status)
    result = SimpleNamespace(status=RATE_LIMIT_DEFERRED)
    with patch.object(enrich_jobs, "get_connection", side_effect=AssertionError("no write expected")):
        assert enrich_jobs.save_enrichment_attempt(job={"record_key": "x"}, result=result,
                                                   official_resolution=resolution) is None


@pytest.mark.parametrize("status", [official_job_resolver.OFFICIAL_FOUND_VERIFIED,
                                    official_job_resolver.OFFICIAL_MATCHED_UNVERIFIED])
def test_resolved_employer_posting_is_still_saved_like_a_real_rate_limit(status):
    seen = {}

    def stop(job, result, identity_validation, resolution):
        seen["called"] = True
        raise RuntimeError("stop after the deferral check")
    with patch.object(enrich_jobs, "_validate_official_identity_for_save", stop), pytest.raises(RuntimeError):
        enrich_jobs.save_enrichment_attempt(job={"record_key": "x"}, result=SimpleNamespace(status=RATE_LIMIT_DEFERRED),
                                            official_resolution=SimpleNamespace(status=status))
    assert seen == {"called": True}


def test_cooldown_skip_never_classifies_the_posting():
    from src.enrichment.retrieval_policy import POLICY_SKIPPED
    assert RATE_LIMIT_DEFERRED not in enrich_jobs.FAILED_STATUSES
    assert RATE_LIMIT_DEFERRED != POLICY_SKIPPED
    deferred = rate_limit_cooldown.deferred_result(LINKEDIN.format(1), rate_limit_cooldown.LinkedInCooldownSkip(
        LINKEDIN.format(1), T0 + 60))
    text = (deferred.error_message or "").casefold()
    assert not any(word in text for word in ("closed", "expired", "rejected", "location", "geograph", "429"))
    assert deferred.resolved_location is None and deferred.http_status is None
