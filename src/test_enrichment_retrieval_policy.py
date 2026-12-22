"""Offline regressions for enrichment retrieval policy and Lensa capacity."""

import asyncio
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest

from src import database, drain_enrichment_backlog, enrich_jobs, retry_targeted_enrichment
from src.browser.playwright_client import PlaywrightClient
from src.enrichment import employer_careers, official_job_resolver, retrieval_diagnostics
from src.enrichment.job_description import fetch_job_description
from src.enrichment.public_search import _search_hits
from src.test_daily_workflow_service import disposable_enrichment_database
from src.test_enrich_jobs_official_retry import create_supporting_tables, job_posting_html
from src.ui import daily_workflow_service


TRACKER = "https://SG3EMAIL.LENSA.COM./LS/CLICK/private-path?upn=private-query"
ACCOUNT = "https://lensa.com/profile-settings/job-preferences/private-account?token=private-query"
CAMPAIGN = "https://lensa.com/data-engineer-jobs/tp-jobstop/private-path?tr=private-query"
GATEWAY = "https://lensa.com/cgw/private-path?jpsi=private-query"
LEVELS = "https://www.levels.fyi/jobs?jobId=abc123"
PUBLIC = "https://employer.example/jobs/123"
ZIPRECRUITER = [
    ("https://www.ziprecruiter.com/km/private-path?auth_token=private-query", "/km"),
    ("https://www.ziprecruiter.com/%2565km/private-path", "/ekm"),
    ("https://www.ziprecruiter.com/jobs/v2/private-path/apply?apply=true", "/jobs/v2"),
]


@pytest.mark.parametrize("url", [TRACKER, ACCOUNT, CAMPAIGN, GATEWAY, LEVELS])
def test_policy_skips_before_a_request(url):
    handler = Mock(return_value=httpx.Response(403))
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        result = fetch_job_description(url, client)
    assert result.status == "policy_skipped"
    assert result.http_status is None
    handler.assert_not_called()


INDEED_TRACKER = "https://CTS.INDEED.COM./v3/private-path/private-token"


def test_indeed_email_tracker_is_protected_and_redacted():
    from src.enrichment.retrieval_policy import blocked_destination, redact_protected_urls_in_text

    handler = Mock(return_value=httpx.Response(200, text="should never be retrieved"))
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        assert fetch_job_description(INDEED_TRACKER, client).status == "policy_skipped"
    handler.assert_not_called()
    assert blocked_destination(INDEED_TRACKER) == "https://cts.indeed.com"
    assert retrieval_diagnostics.sanitize_url(INDEED_TRACKER) == "https://cts.indeed.com"
    assert redact_protected_urls_in_text(f"candidate {INDEED_TRACKER}") == "candidate https://cts.indeed.com"
    # Other Indeed hosts and lookalike hosts are unchanged.
    for url in ("https://www.indeed.com/rc/clk?jk=123", "https://www.indeed.com/viewjob?jk=123",
                "https://cts.indeed.com.example/v3/a/b", "https://notcts.indeed.com/v3/a/b"):
        assert blocked_destination(url) is None, url


@pytest.mark.parametrize("url,protected", [
    ("https://email.mg3.lensa.com/c/private-token", "https://email.mg3.lensa.com/c"),
    ("https://EMAIL.MG2.LENSA.COM./c/private-token", "https://email.mg2.lensa.com/c"),
    ("https://email.lensa.com/f/a/private-path/AAVYYhA~/private-token", "https://email.lensa.com/f/a"),
    ("https://sg1email.lensa.com/ls/click?upn=private-query", "https://sg1email.lensa.com/ls/click"),
])
def test_lensa_email_click_hosts_are_protected_and_redacted(url, protected):
    from src.enrichment.retrieval_policy import blocked_destination, skipped_destination_may_be_posting

    handler = Mock(return_value=httpx.Response(200, text="should never be retrieved"))
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        assert fetch_job_description(url, client).status == "policy_skipped"
    handler.assert_not_called()
    assert blocked_destination(url) == protected
    assert retrieval_diagnostics.sanitize_url(url) == protected
    # A tracker hides its destination, which may still be a competing posting.
    assert skipped_destination_may_be_posting(url)
    lookalike = url.lower().replace(".lensa.com", ".lensa.com.example")
    assert lookalike != url.lower() and blocked_destination(lookalike) is None


def test_redirect_stops_before_protected_destination():
    handler = Mock(side_effect=[
        httpx.Response(302, headers={"Location": ACCOUNT}),
        httpx.Response(200, text="should never be retrieved"),
    ])
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        result = fetch_job_description(PUBLIC, client)
    assert result.status == "policy_skipped"
    assert handler.call_count == 1
    assert str(handler.call_args.args[0].url) == PUBLIC
    assert "private" not in retrieval_diagnostics.sanitize_url(result.final_url)


@pytest.mark.parametrize("url,category", ZIPRECRUITER)
def test_ziprecruiter_policy_blocks_direct_http_redirects_browser_and_search(monkeypatch, url, category):
    from src.enrichment.retrieval_policy import blocked_destination, redact_protected_urls_in_text

    protected = "https://www.ziprecruiter.com" + category
    assert blocked_destination(url) == protected
    assert blocked_destination(url.replace("www.ziprecruiter.com", "notziprecruiter.com")) is None
    assert blocked_destination(PUBLIC) is None
    assert retrieval_diagnostics.sanitize_url(url) == protected
    assert redact_protected_urls_in_text(f"candidate {url}") == f"candidate {protected}"

    browser = Mock()
    monkeypatch.setattr(official_job_resolver, "fetch_dynamic_job_description", browser)
    handler = Mock(return_value=httpx.Response(302, headers={"Location": url}))
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        source = fetch_job_description(url, client)
        assert (source.status, source.requested_url, source.final_url) == (
            "policy_skipped", protected, protected,
        )
        candidate = official_job_resolver.OfficialJobCandidate(url, "", "search")
        assert official_job_resolver.fetch_candidate_description(candidate, client).status == "policy_skipped"
        assert asyncio.run(official_job_resolver.fetch_dynamic_job_description_async(url)).status == "policy_skipped"
        pages = employer_careers.PublicPages(client, [])
        assert pages.get(url) is None
        handler.assert_not_called()

        assert fetch_job_description(PUBLIC, client).status == "policy_skipped"
        assert [str(call.args[0].url) for call in handler.call_args_list] == [PUBLIC]
        handler.reset_mock()
        assert pages.get(PUBLIC) is None
        assert [str(call.args[0].url) for call in handler.call_args_list] == [PUBLIC]
        assert pages.trace[-1] == {"url": protected, "reason": "policy_skipped"}
        assert PUBLIC not in pages.cache
    browser.assert_not_called()
    assert not official_job_resolver.looks_like_official_or_ats_url(url, "ZipRecruiter")
    search = _search_hits([{"url": url, "title": "private title"}, {"url": PUBLIC}], "url")
    assert search.urls == (PUBLIC,)
    assert search.untrusted_results[0] == {"url": protected, "title": ""}


def test_ziprecruiter_legacy_redirect_resolver_and_manual_links_respect_protection():
    from urllib.request import Request

    from src.repositories import recommendation_repository as repo
    from src.ui.job_links import select_job_open_target
    from src.ui.pending_verification import usable_source_url

    protected = ZIPRECRUITER[0][0]
    opener = Mock()
    assert repo.resolve_redirect_final_url(protected, opener=opener) == ""
    assert repo.resolve_redirect_final_url("https://redirect.example/ls/click?url=" + protected, opener=opener) == ""
    opener.open.assert_not_called()
    assert repo.SkipZipRecruiterRedirects().redirect_request(
        Request("https://redirect.example/ls/click"), None, 302, "", {}, protected
    ) is None
    assert select_job_open_target({"source": "ziprecruiter", "apply_url": protected}).url is None
    assert not usable_source_url(protected)
    assert usable_source_url(PUBLIC)
    assert select_job_open_target({"source": "ziprecruiter", "apply_url": PUBLIC}).url == PUBLIC
    assert select_job_open_target({
        "source": "ziprecruiter", "apply_url": protected, "official_job_url": PUBLIC,
        "official_url_status": "FOUND_VERIFIED",
    }).url == PUBLIC


def test_browser_fallback_is_not_started_for_protected_candidate(monkeypatch):
    browser = Mock()
    monkeypatch.setattr(official_job_resolver, "fetch_dynamic_job_description", browser)
    handler = Mock(return_value=httpx.Response(200, text="requires JavaScript"))
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        candidate = official_job_resolver.OfficialJobCandidate(TRACKER, "", "search")
        result = official_job_resolver.fetch_candidate_description(candidate, client)
    assert result.status == "policy_skipped"
    handler.assert_not_called()
    browser.assert_not_called()


def test_tracker_redaction_drops_query_and_personal_path():
    for value, category in [(TRACKER, "/ls/click"), (ACCOUNT, "/profile-settings"),
                            (CAMPAIGN, "/tp-jobstop"), (GATEWAY, "/cgw")]:
        result = retrieval_diagnostics.sanitize_url(value)
        assert result.endswith(category)
        assert "private" not in result
        assert "private" not in enrich_jobs.safe_posting_url_diagnostic(value)


def test_daily_cap_backfills_in_existing_order(monkeypatch):
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    jobs = [
        dict(record_key=str(index), title="Senior Data Engineer", company_name="Employer",
             source=source, current_word_count=0, description="", application_status="new",
             discovered_at=now - timedelta(days=1), rule_score=100 - index)
        for index, source in enumerate(["lensa"] * 5 + ["linkedin"] * 3)
    ]
    monkeypatch.setattr(daily_workflow_service, "load_jobs_to_enrich", lambda **kwargs: jobs)
    monkeypatch.setattr(daily_workflow_service, "load_sources", lambda: [])
    selected, stats = daily_workflow_service.load_daily_enrichment_plan(limit=6)
    assert [job["record_key"] for job in selected] == ["0", "1", "2", "5", "6", "7"]
    assert stats["runnable"] == 8


NOW = datetime(2026, 12, 8, 20, tzinfo=timezone.utc)
COOLDOWN = timedelta(days=enrich_jobs.OFFICIAL_RETRY_COOLDOWN_DAYS)
BOUNDARIES = {
    "just_skipped": NOW,
    "one_second_before_expiry": NOW - COOLDOWN + timedelta(seconds=1),
    "at_expiry": NOW - COOLDOWN,
    "after_expiry": NOW - COOLDOWN - timedelta(seconds=1),
}
DUE = {"at_expiry", "after_expiry"}


@pytest.mark.parametrize("label", BOUNDARIES)
def test_policy_skip_obeys_the_existing_cooldown(label):
    job = dict(current_word_count=0, description_state="NEEDS_ENRICHMENT", attempt_count=0,
               previous_status="policy_skipped", previous_attempted_at=BOUNDARIES[label])
    assert enrich_jobs.needs_description_enrichment(job, 80, True, now=NOW) is (label in DUE)
    assert not enrich_jobs.needs_description_enrichment(job, 80, False, now=NOW)
    assert enrich_jobs.needs_description_enrichment(job, 80, False, force=True, now=NOW)


@pytest.mark.parametrize("url", [
    "https://lensa.com.example/ls/click?jobId=123",
    "https://notlensa.com/ls/click?jobId=123",
    "https://lensa.com/job-v1/company/city/title/123",
    "https://lensa.com/profile-settings-careers",
    "https://levels.fyi.example/jobs?jobId=123",
])
def test_policy_allows_other_hosts_and_public_paths(url):
    handler = Mock(return_value=httpx.Response(403))
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert fetch_job_description(url, client).status == "blocked"
    assert str(handler.call_args.args[0].url) == url


def test_levels_toggle_restores_direct_fetch_but_not_lensa(monkeypatch):
    monkeypatch.setenv("ENRICHMENT_SKIP_LEVELS_DIRECT", "false")
    handler = Mock(return_value=httpx.Response(404))
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert fetch_job_description(LEVELS, client).status == "fetch_error"
        assert fetch_job_description(TRACKER, client).status == "policy_skipped"
    assert str(handler.call_args.args[0].url) == LEVELS


def test_employer_page_redirect_does_not_cache_personalized_location():
    handler = Mock(return_value=httpx.Response(302, headers={"Location": ACCOUNT}))
    trace = []
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        pages = employer_careers.PublicPages(client, trace)
        assert pages.get(PUBLIC) is None
        assert pages.cache == {}
    assert handler.call_count == 1
    assert trace[-1]["reason"] == "policy_skipped"
    assert "private" not in str(trace)


def test_chromium_intercepts_redirect_hop_before_continuing_the_request():
    async def scenario():
        session = SimpleNamespace(send=AsyncMock(), on=Mock())
        browser = PlaywrightClient()
        browser._browser = SimpleNamespace(new_browser_cdp_session=AsyncMock(return_value=session))
        await browser._protect_redirects()
        assert session.send.await_args.args[0] == "Fetch.enable"
        event_name, before_request = session.on.call_args.args
        assert event_name == "Fetch.requestPaused"
        await before_request(dict(requestId="before", resourceType="Document", request={"url": PUBLIC}))
        assert session.send.await_args.args == ("Fetch.continueRequest", {"requestId": "before"})
        await before_request(dict(requestId="redirect", redirectedRequestId="before",
                                  resourceType="Document", request={"url": ACCOUNT}))
        assert session.send.await_args.args == (
            "Fetch.failRequest", {"requestId": "redirect", "errorReason": "BlockedByClient"},
        )
        assert browser.blocked_document_url == "https://lensa.com/profile-settings"
    asyncio.run(scenario())


def test_cached_search_metadata_excludes_tracker_and_account_payloads():
    response = _search_hits([{"url": TRACKER, "title": "private title"},
                             {"url": ACCOUNT, "title": "private title"},
                             {"url": PUBLIC, "title": "Public job"}], "url")
    assert "private" not in repr(response)
    assert response.result_count == 3 and "Public job" in repr(response)


def _queue():
    now = datetime.now(timezone.utc)
    return [
        dict(record_key=str(i), job_fingerprint=f"fingerprint-{i}", source=source, source_job_id=str(i),
             title="Senior Data Engineer", company_name=f"Employer {i}", apply_url=TRACKER if source == "lensa" else f"{PUBLIC}/{i}",
             application_status="new", discovered_at=now - timedelta(minutes=i),
             needs_description_enrichment=True, description="", description_state="NEEDS_ENRICHMENT",
             current_word_count=0, rule_score=100-i)
        for i, source in enumerate(["lensa"] * 5 + ["linkedin"] * 3)
    ]


def _seed(jobs):
    create_supporting_tables()
    with database.get_connection() as connection:
        for job in jobs:
            connection.execute("""
                INSERT INTO raw_jobs (record_key, job_fingerprint, source, source_job_id,
                    title, company_name, apply_url, discovered_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, [job[key] for key in ("record_key", "job_fingerprint", "source", "source_job_id",
                                       "title", "company_name", "apply_url", "discovered_at")])


def _ids(jobs):
    return [j["record_key"] for j in jobs]


def test_daily_configuration_is_independent_and_manual_source_is_exempt(monkeypatch):
    monkeypatch.setenv("ENRICHMENT_LENSA_DAILY_CAP", "1")
    monkeypatch.setenv("ENRICHMENT_LENSA_STANDALONE_CAP", "0")
    jobs = _queue()
    monkeypatch.setattr(daily_workflow_service, "load_jobs_to_enrich",
                        lambda **kw: [j for j in jobs if kw["source"] in (None, j["source"])])
    monkeypatch.setattr(daily_workflow_service, "load_sources", lambda: [])
    assert _ids(daily_workflow_service.load_daily_enrichment_plan(limit=6)[0]) == ["0", "5", "6", "7"]
    assert _ids(daily_workflow_service.load_daily_enrichment_plan(limit=6, source="lensa")[0]) == [
        "0", "1", "2", "3", "4",
    ]


@pytest.mark.parametrize("options,setting,limit", [([], None, 3), ([], "1", 1), (["--force"], "0", 5),
                                                   (["--source", "lensa"], "0", 5)])
def test_standalone_cap_and_explicit_selection(monkeypatch, options, setting, limit):
    if setting is not None:
        monkeypatch.setenv("ENRICHMENT_LENSA_STANDALONE_CAP", setting)
    monkeypatch.setenv("ENRICHMENT_LENSA_DAILY_CAP", "0")
    monkeypatch.setattr(sys, "argv", ["enrich_jobs", "--limit", "8", "--delay", "0", *options])
    process = Mock(return_value=SimpleNamespace(
        jobs_processed=0, descriptions_updated=0, totals={}, log_lines=(), stopped_for_time_budget=False,
        elapsed_seconds=0,
    ))
    monkeypatch.setattr(enrich_jobs, "process_enrichment_batch", process)
    with disposable_enrichment_database():
        jobs = _queue()
        _seed(jobs)
        baseline = enrich_jobs.load_jobs_to_enrich(8, 80, "lensa" if "--source" in options else None,
                                                   False, "--force" in options)
        enrich_jobs.main()
    selected = process.call_args.args[0]
    allowed = {job["record_key"] for job in [item for item in baseline if item["source"] == "lensa"][:limit]}
    assert len(allowed) == limit
    assert _ids(selected) == _ids([job for job in baseline
                                  if job["source"] != "lensa" or job["record_key"] in allowed])


@pytest.fixture
def drain_fixture(monkeypatch):
    manager = MagicMock()
    manager.__enter__.return_value.execute.return_value.fetchone.return_value = None
    monkeypatch.setattr(drain_enrichment_backlog, "get_connection", lambda: manager)
    processed = []

    def process(job, client, **options):
        processed.append(job["record_key"])
        return SimpleNamespace(stored_status="no_description", stored_error=None, updated=False,
                               official_resolution=None, identity_validation=None,
                               result=SimpleNamespace(http_status=200, word_count=0))
    return processed, process


def test_drain_cap_spans_batches_and_preserves_backfill(drain_fixture):
    processed, process = drain_fixture
    report = drain_enrichment_backlog.drain(None, loader=_queue, processor=process,
                                          batch_size=2, delay=0, max_jobs=7, emit=lambda text: None)
    assert processed == ["0", "1", "2", "5", "6", "7"]
    assert report["processed"] == 6 and report["batches"] == 3


def test_drain_cli_applies_its_own_cap(monkeypatch, tmp_path, drain_fixture):
    processed, process = drain_fixture
    run = drain_enrichment_backlog.drain
    monkeypatch.setattr(drain_enrichment_backlog, "drain",
                        lambda client, **kw: run(client, loader=_queue, processor=process, **kw))
    monkeypatch.setenv("ENRICHMENT_LENSA_DRAIN_CAP", "1")
    monkeypatch.setenv("ENRICHMENT_LENSA_TARGETED_RETRY_CAP", "0")
    monkeypatch.setattr(sys, "argv", ["drain", "--batch-size", "2", "--delay", "0",
                                      "--report", str(tmp_path / "report.json")])
    drain_enrichment_backlog.main()
    assert processed == ["0", "5", "6", "7"]


@pytest.mark.parametrize("setting,expected", [(None, ["0", "2", "5", "6", "7"]),
                                               ("1", ["0", "5", "6", "7"])])
def test_targeted_cli_counts_probes_in_its_own_cap(monkeypatch, tmp_path, drain_fixture, setting, expected):
    processed, process = drain_fixture
    monkeypatch.setenv("ENRICHMENT_LENSA_DRAIN_CAP", "0")
    if setting is not None:
        monkeypatch.setenv("ENRICHMENT_LENSA_TARGETED_RETRY_CAP", setting)
    monkeypatch.setattr(sys, "argv", ["retry", "--resume-hash", "synthetic", "--delay", "0",
                                      "--batch-size", "1", "--report", str(tmp_path / "report.json")])
    queues = [_queue()]
    def load(*args, **kwargs):
        # A previously probed Lensa job becomes ineligible on reload. That
        # search still consumes its slot even though it is never dispatched.
        return queues.pop() if queues else [job for job in _queue() if job["record_key"] != "1"]
    monkeypatch.setattr(retry_targeted_enrichment, "load_targeted_queue", load)
    monkeypatch.setattr(retry_targeted_enrichment, "process_one", process)
    probed = []

    def probe(jobs, _client, *, handled_skips=None):
        probed.extend(_ids(jobs)[:2])
        return True, [{"record_key": key} for key in probed]
    monkeypatch.setattr(retry_targeted_enrichment, "probe_search", probe)
    retry_targeted_enrichment.main()
    assert processed == expected
    assert probed == (["0", "1"] if setting is None else ["0", "5"])


def _negative_resolution():
    return official_job_resolver.OfficialJobResolutionResult(
        status=official_job_resolver.OFFICIAL_SEARCH_DEFERRED, official_job_url=None,
        official_url_source="search", official_url_resolved_at=datetime.now(timezone.utc),
        official_url_confidence=None, official_url_validation_reason="synthetic provider deferral",
        resolved_title=None, resolved_company=None, resolved_location=None,
    )


@pytest.mark.parametrize("url", [TRACKER, LEVELS])
def test_policy_skip_records_real_employer_attempt_without_source_failure(monkeypatch, url):
    discovery = Mock(return_value=_negative_resolution())
    monkeypatch.setattr(enrich_jobs, "resolve_official_job", discovery)
    # The tracker guard operates even on a non-Lensa label and in force mode.
    job = dict(_queue()[0], source="linkedin", apply_url=url)
    handler = Mock()
    with disposable_enrichment_database(), httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _seed([job])
        selected = enrich_jobs.load_jobs_to_enrich(1, 80, None, False, True, lensa_cap=0)
        assert selected[0]["apply_url"] == url
        summary = enrich_jobs.process_enrichment_batch(selected, client)
        discovery.assert_called_once()
        handler.assert_not_called()
        assert "private" not in repr(summary.log_lines)
        # R-01: search did not complete, so the alert stage was never reached.
        assert summary.totals["official_resolution_only"] == 1
        with database.get_connection() as connection:
            result = connection.execute(
                "SELECT status, attempt_count, official_url_status, requested_url, http_status "
                "FROM job_enrichment_attempts"
            ).fetchone()
            assert result[:3] == ("official_resolution_only", 0, official_job_resolver.OFFICIAL_SEARCH_DEFERRED)
            assert result[4] is None and "private" not in result[3]
            assert connection.execute("SELECT apply_url FROM raw_jobs").fetchone() == (url,)
        assert enrich_jobs.load_jobs_to_enrich(4, 80, None, True, False, never_attempted_only=True) == []
        # The unfinished search waits out its cooldown (only the explicit
        # --retry-official-search flag, as for any deferred search, overrides it).
        assert enrich_jobs.load_jobs_to_enrich(4, 80, None, True, False) == []
        with database.get_connection() as connection:
            connection.execute("UPDATE job_enrichment_attempts SET last_attempted_at=now()-INTERVAL 8 DAY,"
                               " official_url_resolved_at=now()-INTERVAL 8 DAY")
        assert _ids(enrich_jobs.load_jobs_to_enrich(4, 80, None, True, False, retry_official_search=True)) == ["0"]


def test_no_attempt_row_for_policy_only_and_genuine_fetch_failure_is_unchanged():
    searched = dict(needs_official_resolution=False, official_url_status="OFFICIAL_NOT_FOUND")
    bypass, failing = dict(_queue()[0], **searched), dict(_queue()[-1], **searched)
    with disposable_enrichment_database(), httpx.Client(
        transport=httpx.MockTransport(lambda _: httpx.Response(404)),
    ) as client:
        _seed([bypass, failing])
        enrich_jobs.process_enrichment_batch([bypass, failing], client)
        with database.get_connection() as connection:
            assert connection.execute(
                "SELECT record_key, status, attempt_count, http_status FROM job_enrichment_attempts"
            ).fetchall() == [(failing["record_key"], "fetch_error", 1, 404)]


@pytest.mark.parametrize("source,source_url", [("levels", LEVELS), ("ziprecruiter", ZIPRECRUITER[0][0].split("?")[0])])
def test_protected_source_allows_verified_ats_fallback_and_description_save(monkeypatch, source, source_url):
    job = dict(_queue()[0], source=source, title="Data Engineer", company_name="Example Co",
               location="Remote", apply_url=source_url, needs_official_resolution=True)
    ats_url = "https://boards.greenhouse.io/example/jobs/123"
    monkeypatch.setattr(employer_careers, "discover_employer_candidates",
                        lambda *a, **kw: [_employer_attested(ats_url, job["title"])])
    monkeypatch.setattr(official_job_resolver, "discover_ats_candidates", lambda *a, **kw: [])
    handler = Mock(return_value=httpx.Response(
        200, headers={"content-type": "text/html"}, text=job_posting_html(),
    ))
    with disposable_enrichment_database(), httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _seed([job])
        _admit_test_employer_ownership(ats_url)
        summary = enrich_jobs.process_enrichment_batch([job], client)
        assert summary.descriptions_updated == 1
        assert [str(call.args[0].url) for call in handler.call_args_list] == [ats_url]
        # Employer-first: the verified ATS posting recovers the description
        # before the protected source URL is needed.
        with database.get_connection() as connection:
            assert connection.execute(
                "SELECT official_job_url, official_url_status, attempt_count FROM job_enrichment_attempts"
            ).fetchone() == (ats_url, official_job_resolver.OFFICIAL_FOUND_VERIFIED, 1)
            assert connection.execute("SELECT apply_url FROM raw_jobs").fetchone() == (source_url,)


# Official candidates whose retrieval stops at a protected destination.
ATS_POSTING = "https://boards.greenhouse.io/example/jobs/123"
REDIRECTING = "https://boards.greenhouse.io/example/jobs/456"
MISMATCH = "https://boards.greenhouse.io/example/jobs/789"
NON_POSTING = [ACCOUNT, CAMPAIGN, GATEWAY,
               "https://lensa.com/talent/job-opportunities/private-path?token=private-query",
               "https://lensa.com/login?next=private-query", "https://lensa.com/unsubscribe/private-path"]
POSSIBLE_POSTING = [TRACKER, LEVELS]



def _admit_test_employer_ownership(url, company="Example Co"):
    """Establish registry authority for the mocked employer discovery."""
    from src import employer_ownership_registry as registry
    from src.enrichment.job_identity import normalize_company_name

    key = normalize_company_name(company)
    root = employer_careers.corporate_roots(company)[0]
    board = url.split("/jobs/")[0]

    observation = registry.open_observation(key, company)
    evidence = dict(
        company=key,
        company_name=company,
        corporate_root=root,
        corporate_url=root,
        root_source="generated",
        corporate_basis="A_jsonld",
    )
    registry.record_admission(
        observation,
        dict(evidence, kind=registry.KIND_CORPORATE_ROOT),
    )
    registry.record_admission(
        observation,
        dict(
            evidence,
            kind=registry.KIND_RECRUITMENT,
            basis="fetched_corporate_brand_and_published_careers_link",
            careers_url=board,
            published_destination=board,
        ),
    )
    registry.persist_observations([observation])
    entry_id = registry.recruitment_entry_id(key, root, url)
    assert registry.authoritative_entry(entry_id) is not None


def _employer_attested(url, title="Data Engineer", company="Example Co"):
    """A candidate whose employer ownership of the ATS tenant is attested (P1c-1).

    Without it, a same-posting ATS match is MATCHED_UNVERIFIED rather than
    FOUND_VERIFIED; retrieval protection is identical either way.
    """
    from src.enrichment.job_identity import normalize_company_name
    root = employer_careers.corporate_roots(company)[0]
    board = url.split("/jobs/")[0]
    proof = dict(company=normalize_company_name(company), basis="fetched_corporate_brand_and_published_careers_link",
                 root_source="generated", corporate_root=root, corporate_url=root,
                 careers_url=board, inventory_url=board, posting_url=url)
    return official_job_resolver.OfficialJobCandidate(url, title, "employer", employer_provenance=proof)


def _resolve_candidates(urls, destination=None):
    """REDIRECTING is an accepted ATS candidate whose fetch redirects to `destination`."""
    requested = []

    def handler(request):
        url = str(request.url)
        requested.append(url)
        if url == REDIRECTING:
            return httpx.Response(302, headers={"Location": destination})
        if url in (ATS_POSTING, MISMATCH):
            html = (job_posting_html() if url == ATS_POSTING
                    else job_posting_html(title="Warehouse Associate", company="Other Co"))
            return httpx.Response(200, headers={"content-type": "text/html"}, text=html)
        return httpx.Response(404)

    job = dict(record_key="resolver", source="linkedin", title="Data Engineer", company_name="Example Co",
               location="Remote", apply_url=PUBLIC)
    candidates = [_employer_attested(url) for url in urls]
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        official_job_resolver.protect_http_client(client)
        result = official_job_resolver._resolve_from_candidates(job, client, candidates, "greenhouse", attempts=[])
    return result, job, requested


def _policy_trace(job):
    return [entry for entry in job["candidate_validation_trace"] if entry["fetch_status"] == "policy_skipped"]


@pytest.mark.parametrize("destination", NON_POSTING)
@pytest.mark.parametrize("order", ["skipped_first", "verified_first"])
def test_protected_non_posting_destination_does_not_defer_verified_ats_match(destination, order):
    urls = [REDIRECTING, ATS_POSTING] if order == "skipped_first" else [ATS_POSTING, REDIRECTING]
    result, job, requested = _resolve_candidates(urls, destination)
    alone, _, _ = _resolve_candidates([ATS_POSTING])
    assert requested == urls  # evaluated in this order; the protected hop was never sent
    assert result.status == alone.status == official_job_resolver.OFFICIAL_FOUND_VERIFIED
    assert result.official_job_url == alone.official_job_url == ATS_POSTING
    assert [entry["potential_posting"] for entry in _policy_trace(job)] == [False]
    assert "private" not in repr(job["candidate_validation_trace"])


@pytest.mark.parametrize("destination", POSSIBLE_POSTING)
@pytest.mark.parametrize("order", ["skipped_first", "verified_first"])
def test_unretrievable_potential_posting_still_defers_verified_match(monkeypatch, destination, order):
    monkeypatch.delenv("ENRICHMENT_SKIP_LEVELS_DIRECT", raising=False)
    urls = [REDIRECTING, ATS_POSTING] if order == "skipped_first" else [ATS_POSTING, REDIRECTING]
    result, job, requested = _resolve_candidates(urls, destination)
    assert requested == urls
    assert result.status == official_job_resolver.OFFICIAL_SEARCH_DEFERRED
    assert result.official_job_url is None
    assert result.official_url_validation_reason == "candidate retrieval skipped by policy"
    assert [entry["potential_posting"] for entry in _policy_trace(job)] == [True]


@pytest.mark.parametrize("destination", [ACCOUNT, CAMPAIGN, GATEWAY, TRACKER, LEVELS])
def test_policy_skips_without_a_valid_match_never_verify(monkeypatch, destination):
    monkeypatch.delenv("ENRICHMENT_SKIP_LEVELS_DIRECT", raising=False)
    protected_only, _, _ = _resolve_candidates([REDIRECTING], destination)
    with_mismatch, _, requested = _resolve_candidates([REDIRECTING, MISMATCH], destination)
    mismatch_alone, _, _ = _resolve_candidates([MISMATCH])
    assert requested == [REDIRECTING, MISMATCH]
    for result in (protected_only, with_mismatch):
        assert result.official_job_url is None
        assert result.status != official_job_resolver.OFFICIAL_FOUND_VERIFIED
    if destination in POSSIBLE_POSTING:
        assert protected_only.status == with_mismatch.status == official_job_resolver.OFFICIAL_INSUFFICIENT_IDENTITY
        assert with_mismatch.official_url_validation_reason == "candidate retrieval skipped by policy"
    else:
        # A non-posting destination is neutral: the remaining candidates decide the outcome.
        assert ((with_mismatch.status, with_mismatch.official_url_validation_reason)
                == (mismatch_alone.status, mismatch_alone.official_url_validation_reason))
        assert protected_only.status == official_job_resolver.OFFICIAL_NOT_FOUND


@pytest.mark.parametrize("destination", [ACCOUNT, CAMPAIGN])
def test_lensa_record_saves_verified_ats_match_beside_protected_destination(monkeypatch, destination):
    job = dict(_queue()[0], title="Data Engineer", company_name="Example Co", location="Remote",
               needs_official_resolution=True)
    monkeypatch.setattr(employer_careers, "discover_employer_candidates", lambda *a, **kw: [
        _employer_attested(url, job["title"]) for url in (REDIRECTING, ATS_POSTING)])
    monkeypatch.setattr(official_job_resolver, "discover_ats_candidates", lambda *a, **kw: [])
    requested = []

    def handler(request):
        requested.append(str(request.url))
        if str(request.url) == REDIRECTING:
            return httpx.Response(302, headers={"Location": destination})
        return httpx.Response(200, headers={"content-type": "text/html"}, text=job_posting_html())

    with disposable_enrichment_database(), httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=True,
    ) as client:
        _seed([job])
        _admit_test_employer_ownership(ATS_POSTING)
        summary = enrich_jobs.process_enrichment_batch([job], client)
        assert summary.descriptions_updated == 1
        assert not any("lensa.com" in url.casefold() for url in requested)
        with database.get_connection() as connection:
            assert connection.execute(
                "SELECT official_job_url, official_url_status FROM job_enrichment_attempts"
            ).fetchone() == (ATS_POSTING, official_job_resolver.OFFICIAL_FOUND_VERIFIED)
            assert connection.execute("SELECT apply_url FROM raw_jobs").fetchone() == (TRACKER,)


# Daily planning after a policy skip, on one injected timestamp.
def _policy_skipped(path, when):
    from src.test_actionability import job as actionable_job
    from src.test_enrichment_recovery import job as planner_job

    fields = dict(attempt_count=0, previous_status="policy_skipped", previous_attempted_at=when,
                  official_url_resolved_at=when)
    if path == "description":  # trusted identity; only the description is missing
        verified = actionable_job(record_key="policy")
        fields.update({key: verified[key] for key in (
            "official_job_url", "verified_posting_key", "verified_posting_key_source", "verified_posting_key_trust")},
            official_url_status="FOUND_VERIFIED")
    else:
        fields.update(official_url_status="SEARCH_DEFERRED", official_url_source="search")
    return planner_job("policy", full=path == "employer", **fields)


@pytest.mark.parametrize("label", BOUNDARIES)
@pytest.mark.parametrize("path", ["description", "employer", "combined"])
def test_daily_plan_applies_and_reports_the_policy_skip_cooldown(path, label):
    from src.targeted_enrichment import plan_daily_enrichment

    selected, stats = plan_daily_enrichment([_policy_skipped(path, BOUNDARIES[label])], 25, now=NOW)
    due = label in DUE
    assert len(selected) == int(due)
    assert stats["cooldown"] == int(not due)
    assert stats["fresh_description"] == 0
    if due:
        assert selected[0]["daily_queue_kind"] == "deferred_retry"
        assert selected[0]["needs_description_enrichment"] is (path != "employer")
        assert selected[0]["needs_official_resolution"] is (path != "description")


def test_zero_attempt_count_with_persisted_policy_skip_is_a_prior_attempt(monkeypatch):
    from src.targeted_enrichment import first_attempt, select_targeted_retries

    # select_targeted_retries has no clock argument, so its cooldown cutoff
    # defaults to the wall clock. Evaluate the real cutoff at this test's
    # reference time instead (the cooldown arithmetic is unchanged).
    cutoff = enrich_jobs.official_retry_cutoff
    monkeypatch.setattr(enrich_jobs, "official_retry_cutoff", lambda now=None: cutoff(now or NOW))
    record = _policy_skipped("combined", NOW)
    assert not first_attempt(record)
    assert enrich_jobs.summarize_enrichment_queue([record])["previously_attempted"] == 1
    assert select_targeted_retries([record]) == []


def test_forced_retrieval_during_policy_cooldown_sends_no_request(monkeypatch):
    # A completed search: the protected alert is reached and recorded as such.
    monkeypatch.setattr(enrich_jobs, "resolve_official_job", Mock(return_value=replace(
        _negative_resolution(), status=official_job_resolver.OFFICIAL_NOT_FOUND)))
    record = dict(_queue()[0])
    handler = Mock()
    with disposable_enrichment_database(), httpx.Client(transport=httpx.MockTransport(handler)) as client:
        _seed([record])
        enrich_jobs.process_enrichment_batch(enrich_jobs.load_jobs_to_enrich(1, 80, None, False, True), client)
        assert enrich_jobs.load_jobs_to_enrich(4, 80, None, True, False) == []
        forced = enrich_jobs.load_jobs_to_enrich(4, 80, None, True, True)
        assert _ids(forced) == ["0"] and forced[0]["needs_description_enrichment"]
        enrich_jobs.process_enrichment_batch(forced, client)
        handler.assert_not_called()
        with database.get_connection() as connection:
            assert connection.execute(
                "SELECT status, attempt_count, http_status FROM job_enrichment_attempts"
            ).fetchone() == ("policy_skipped", 0, None)


# Search results.
SEARCH_ROWS = [{"url": TRACKER, "title": "private title"}, {"url": ACCOUNT, "title": "private title"},
               {"url": ATS_POSTING, "title": "Data Engineer"}, {"url": PUBLIC, "title": "Public job"},
               {"url": ATS_POSTING, "title": "Duplicate"}, "not-a-result"]


def test_protected_search_results_stay_diagnostic_and_out_of_actionable_urls():
    response = _search_hits(SEARCH_ROWS, "url")
    assert response.urls == (ATS_POSTING, PUBLIC)
    assert response.result_count == len(SEARCH_ROWS)
    assert [hit["url"] for hit in response.untrusted_results] == [
        "https://sg3email.lensa.com/ls/click", "https://lensa.com/profile-settings",
        ATS_POSTING, PUBLIC, ATS_POSTING]
    assert "private" not in repr(response)


def test_protected_search_results_do_not_displace_verified_ats_candidates(monkeypatch):
    monkeypatch.setattr(official_job_resolver, "serper_search", lambda query, client: _search_hits(SEARCH_ROWS, "url"))
    job = dict(record_key="search", source="lensa", title="Data Engineer", company_name="Example Co",
               location="Remote", apply_url=TRACKER)
    requested = []

    def handler(request):
        requested.append(str(request.url))
        if str(request.url) == ATS_POSTING:
            return httpx.Response(200, headers={"content-type": "text/html"}, text=job_posting_html())
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        official_job_resolver.protect_http_client(client)
        candidates = official_job_resolver.search_candidates(job, client, provider="serper")
        assert ATS_POSTING in [candidate.url for candidate in candidates]
        assert not any("lensa.com" in candidate.url for candidate in candidates)
        # Employer discovery attests the search hit's tenant (P1c-1 ownership).
        candidates = [_employer_attested(c.url) if c.url == ATS_POSTING else c for c in candidates]
        result = official_job_resolver._resolve_from_candidates(job, client, candidates, "search", attempts=[])
    assert result.status == official_job_resolver.OFFICIAL_FOUND_VERIFIED
    assert result.official_job_url == ATS_POSTING
    assert not any("lensa.com" in url for url in requested)
    trace = job["public_search_trace"]
    assert trace["search_results"] == len(SEARCH_ROWS)
    decisions = {entry["url"]: entry["reason"] for entry in job["public_search_diagnostics"][-1]["returned_urls"]}
    assert decisions["https[:]//lensa.com/profile-settings"] == "third_party_domain"
    assert decisions["https[:]//sg3email.lensa.com/ls/click"] == "third_party_domain"
    assert "private" not in repr(trace) + repr(job["public_search_diagnostics"])


# Browser guard placement.
def test_browser_guard_is_armed_before_any_page_or_popup_exists(monkeypatch):
    from src.browser import playwright_client

    calls = []
    session = SimpleNamespace(send=AsyncMock(side_effect=lambda method, *a: calls.append(method)), on=Mock())
    context = SimpleNamespace(set_default_timeout=Mock(),
                              route=AsyncMock(side_effect=lambda *a: calls.append("context.route")))

    async def new_context(**kwargs):
        calls.append("new_context")
        return context

    browser = SimpleNamespace(new_browser_cdp_session=AsyncMock(return_value=session), new_context=new_context)
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)))
    monkeypatch.setattr(playwright_client, "async_playwright",
                        lambda: SimpleNamespace(start=AsyncMock(return_value=driver)))
    asyncio.run(PlaywrightClient().start())
    assert calls.index("Fetch.enable") < calls.index("new_context")
    assert session.on.call_args.args[0] == "Fetch.requestPaused"


# Real Chromium, offline: every hostname resolves to a loopback fixture server, whose
# log is the complete record of what Chromium sent. Skipped where Chromium is not installed.
class _Fixture(__import__("http.server").server.BaseHTTPRequestHandler):
    log = []

    def do_GET(self):
        host = self.headers.get("Host", "").split(":")[0]
        port = self.server.server_address[1]
        self.log.append(f"http://{host}{self.path}")
        tracker = f"http://lensa.com:{port}/ls/click/private-path?upn=private-query"
        account = f"http://lensa.com:{port}/talent/job-opportunities/private-path?token=private-query"
        zip_tracking = f"http://www.ziprecruiter.com:{port}/ekm/mock-tracker"
        redirects = {"/redirect": tracker, "/job-v1/out/123": account, "/zip-redirect": zip_tracking}
        pages = {
            "/opener": f'<a id="blank" href="http://fixture.example:{port}/redirect" target="_blank">Open</a>'
                       f'<a id="public" href="http://fixture.example:{port}/public" target="_blank">Public</a>'
                       '<button id="script" onclick="window.open(\'/redirect\')">Script</button>',
            "/public": "<h1>Public posting</h1>",
            "/frame": f'<iframe src="http://frame.example:{port}/redirect"></iframe>',
            "/job-v1/company/city/title/123": '<div id="card">Data Engineer<br>Example Co'
                       f'<a href="http://lensa.com:{port}/job-v1/out/123" target="_blank">Read more</a></div>',
        }
        if self.path in redirects:
            self.send_response(302)
            self.send_header("Location", redirects[self.path])
            self.end_headers()
            return
        body = pages.get(self.path, "<p>protected body</p>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def _record_driver_processes(monkeypatch):
    """Record the Playwright driver subprocesses started during a test."""
    processes = []
    create = asyncio.create_subprocess_exec

    async def recording(*args, **kwargs):
        process = await create(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", recording)
    return processes


@pytest.fixture
def offline_chromium(monkeypatch):
    import threading
    from http.server import ThreadingHTTPServer
    from playwright.async_api import BrowserType

    drivers = _record_driver_processes(monkeypatch)
    launch = BrowserType.launch

    async def offline_launch(self, **kwargs):
        kwargs["args"] = [*(kwargs.get("args") or []), "--host-resolver-rules=MAP * 127.0.0.1",
                          "--disable-background-networking", "--no-proxy-server"]
        try:
            return await launch(self, **kwargs)
        except Exception as error:
            if "Executable doesn't exist" in str(error):
                pytest.skip("Playwright Chromium is not installed")
            raise

    monkeypatch.setattr(BrowserType, "launch", offline_launch)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Fixture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    _Fixture.log.clear()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()
    # Started, skipped or failed: no Playwright driver may outlive the test.
    assert drivers and all(process.returncode is not None for process in drivers)


async def _popup(page, port, selector):
    await page.goto(f"http://fixture.example:{port}/opener")
    async with page.context.expect_page(timeout=5_000) as info:
        await page.click(selector)
    popup = await info.value
    try:
        await popup.wait_for_load_state("domcontentloaded", timeout=3_000)
    except Exception:
        pass
    return popup


@pytest.mark.parametrize("scenario", ["link_popup", "script_popup", "lensa_read_more_popup", "frame"])
def test_real_chromium_blocks_protected_redirect_hops_in_popups(offline_chromium, scenario):
    from src.resolvers.lensa_resolver import LensaCardCandidate, click_read_more

    async def run():
        client = PlaywrightClient(headless=True, timeout_ms=5_000)
        async with client:
            page = await client.new_page()
            port = offline_chromium
            if scenario == "lensa_read_more_popup":
                await page.goto(f"http://lensa.com:{port}/job-v1/company/city/title/123")
                card = LensaCardCandidate(0, page.locator("#card"), "", "", "", None)
                await click_read_more(page=page, candidate=card)
            elif scenario == "frame":
                await page.goto(f"http://fixture.example:{port}/frame")
                await asyncio.sleep(1)
            else:
                await _popup(page, port, "#blank" if scenario == "link_popup" else "#script")
            await asyncio.sleep(0.5)
        return client.blocked_document_url

    blocked = asyncio.run(run())
    from src.enrichment.retrieval_policy import blocked_destination
    assert [url for url in _Fixture.log if blocked_destination(url)] == []
    assert blocked in {"https://lensa.com/ls/click", "https://lensa.com/talent/job-opportunities"}


def test_real_chromium_still_opens_public_popups(offline_chromium):
    async def run():
        async with PlaywrightClient(headless=True, timeout_ms=5_000) as client:
            popup = await _popup(await client.new_page(), offline_chromium, "#public")
            return await popup.content(), client.blocked_document_url

    content, blocked = asyncio.run(run())
    assert "Public posting" in content and blocked is None
    assert _Fixture.log == ["http://fixture.example/opener", "http://fixture.example/public"]


def test_ziprecruiter_real_chromium_blocks_mock_direct_request_and_redirect(offline_chromium):
    async def run():
        async with PlaywrightClient(headless=True, timeout_ms=5_000) as client:
            page = await client.new_page()
            for url, category in (
                (f"http://www.ziprecruiter.com:{offline_chromium}/jobs/v2/mock-posting/apply", "jobs/v2"),
                (f"http://fixture.example:{offline_chromium}/zip-redirect", "ekm"),
            ):
                with pytest.raises(Exception, match="net::ERR_(?:BLOCKED_BY_CLIENT|ABORTED|FAILED)"):
                    await page.goto(url)
                assert client.blocked_document_url == f"https://www.ziprecruiter.com/{category}"

    asyncio.run(run())
    assert _Fixture.log == ["http://fixture.example/zip-redirect"]


# Browser lifecycle when startup fails.
def test_failed_browser_start_stops_the_playwright_driver(monkeypatch, tmp_path):
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))  # no browsers, as in CI
    drivers = _record_driver_processes(monkeypatch)

    async def run():
        client = PlaywrightClient(headless=True)
        with pytest.raises(Exception, match="Executable doesn't exist"):
            await client.start()
        return client

    client = asyncio.run(run())
    assert (client._playwright, client._browser, client._context) == (None, None, None)
    assert len(drivers) == 1 and drivers[0].returncode is not None


def test_failed_guard_arming_closes_the_browser_and_driver(monkeypatch):
    from src.browser import playwright_client

    session = SimpleNamespace(send=AsyncMock(side_effect=RuntimeError("Fetch.enable failed")), on=Mock())
    browser = SimpleNamespace(new_browser_cdp_session=AsyncMock(return_value=session),
                              new_context=AsyncMock(), close=AsyncMock())
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser)), stop=AsyncMock())
    monkeypatch.setattr(playwright_client, "async_playwright",
                        lambda: SimpleNamespace(start=AsyncMock(return_value=driver)))
    client = PlaywrightClient()
    with pytest.raises(RuntimeError, match="Fetch.enable failed"):
        asyncio.run(client.start())
    browser.new_context.assert_not_awaited()  # no unguarded context is ever created
    browser.close.assert_awaited_once()
    driver.stop.assert_awaited_once()
    assert (client._playwright, client._browser, client._context) == (None, None, None)


def _mock_browser_stack(monkeypatch, *, arm=None, launch=None, context_close=None, browser_close=None):
    from src.browser import playwright_client

    session = SimpleNamespace(send=AsyncMock(side_effect=arm), on=Mock())
    context = SimpleNamespace(set_default_timeout=Mock(), route=AsyncMock(), close=AsyncMock(side_effect=context_close))
    browser = SimpleNamespace(new_browser_cdp_session=AsyncMock(return_value=session),
                              new_context=AsyncMock(return_value=context), close=AsyncMock(side_effect=browser_close))
    driver = SimpleNamespace(chromium=SimpleNamespace(launch=AsyncMock(return_value=browser, side_effect=launch)),
                             stop=AsyncMock())
    monkeypatch.setattr(playwright_client, "async_playwright",
                        lambda: SimpleNamespace(start=AsyncMock(return_value=driver)))
    return driver, browser, context


def test_failed_startup_and_failed_browser_cleanup_keep_the_startup_error(monkeypatch, caplog):
    driver, browser, _ = _mock_browser_stack(monkeypatch, arm=RuntimeError("Fetch.enable failed"),
                                             browser_close=OSError("browser close failed"))
    with pytest.raises(RuntimeError, match="Fetch.enable failed") as raised:
        asyncio.run(PlaywrightClient().start())
    browser.close.assert_awaited_once()
    driver.stop.assert_awaited_once()
    assert any("browser close failed" in note for note in raised.value.__notes__)
    assert "browser close failed" in caplog.text


@pytest.mark.parametrize("browser_close", [None, OSError("browser close failed")])
def test_failed_context_cleanup_still_closes_browser_and_driver(monkeypatch, browser_close):
    driver, browser, context = _mock_browser_stack(
        monkeypatch, context_close=OSError("context close failed"), browser_close=browser_close)

    async def run():
        client = PlaywrightClient()
        await client.start()
        await client.close()

    expected = OSError if browser_close is None else ExceptionGroup
    with pytest.raises(expected) as raised:
        asyncio.run(run())
    context.close.assert_awaited_once()
    browser.close.assert_awaited_once()
    driver.stop.assert_awaited_once()
    failures = [raised.value] if browser_close is None else list(raised.value.exceptions)
    assert [str(failure) for failure in failures] == (
        ["context close failed"] + ([] if browser_close is None else ["browser close failed"]))


def test_cancelled_startup_after_driver_initialization_cleans_up_and_propagates(monkeypatch):
    launched = asyncio.Event()

    async def pending_launch(**kwargs):
        launched.set()
        await asyncio.Event().wait()

    driver, _, _ = _mock_browser_stack(monkeypatch, launch=pending_launch)

    async def run():
        client = PlaywrightClient()
        task = asyncio.ensure_future(client.start())
        await launched.wait()  # the driver is running; the browser launch is pending
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return client

    client = asyncio.run(run())
    driver.stop.assert_awaited_once()
    assert (client._playwright, client._browser, client._context) == (None, None, None)


def test_body_exception_survives_failed_browser_cleanup(monkeypatch, caplog):
    driver, browser, _ = _mock_browser_stack(monkeypatch, browser_close=OSError("browser close failed"))

    async def run():
        async with PlaywrightClient():
            raise ValueError("retrieval failed")

    with pytest.raises(ValueError, match="retrieval failed") as raised:
        asyncio.run(run())
    browser.close.assert_awaited_once()
    driver.stop.assert_awaited_once()
    assert any("browser close failed" in note for note in raised.value.__notes__)
    assert "browser close failed" in caplog.text
