"""P1c-1 interactions with the enrichment retrieval guard and Lensa caps (offline).

Synthetic fixtures, disposable databases and mocked HTTP only.
"""
from datetime import datetime, timezone

import httpx
import pytest

from src import database, enrich_jobs
from src.enrichment import official_job_resolver as resolver
from src.enrichment.job_description import policy_skipped_result
from src.test_enrich_jobs_official_retry import (
    DESCRIPTION, insert_attempt, insert_raw_job, job_posting_html, selected_jobs, with_temp_database,
)
from src.test_enrichment_recovery import job as plan_job, plan, retry

MATCHED = resolver.OFFICIAL_MATCHED_UNVERIFIED
OLD = datetime(2026, 11, 1, tzinfo=timezone.utc)
ATS_POSTING = "https://boards.greenhouse.io/example/jobs/123"
REDIRECTING = "https://boards.greenhouse.io/example/jobs/456"
TRACKER = "https://sg3email.lensa.com/ls/click/private-path?upn=private-query"
ACCOUNT = "https://lensa.com/profile-settings/job-preferences/private-account?token=private-query"
CAMPAIGN = "https://lensa.com/data-engineer-jobs/tp-jobstop/private-path?tr=private-query"


# Unattested ATS matches beside protected destinations.
def _resolve(urls, destination=None):
    requested = []

    def handler(request):
        url = str(request.url)
        requested.append(url)
        if url == REDIRECTING:
            return httpx.Response(302, headers={"Location": destination})
        if url == ATS_POSTING:
            return httpx.Response(200, headers={"content-type": "text/html"}, text=job_posting_html())
        return httpx.Response(404)

    job = dict(record_key="resolver", source="linkedin", title="Data Engineer", company_name="Example Co",
               location="Remote", apply_url="https://employer.example/jobs/1")
    candidates = [resolver.OfficialJobCandidate(url, "Data Engineer", "greenhouse") for url in urls]
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client:
        resolver.protect_http_client(client)
        result = resolver._resolve_from_candidates(job, client, candidates, "greenhouse", attempts=[])
    return result, requested


@pytest.mark.parametrize("order", ["skipped_first", "matched_first"])
@pytest.mark.parametrize("destination", [ACCOUNT, CAMPAIGN])
def test_non_posting_destination_is_neutral_for_an_unattested_match(destination, order):
    urls = [REDIRECTING, ATS_POSTING] if order == "skipped_first" else [ATS_POSTING, REDIRECTING]
    result, requested = _resolve(urls, destination)
    alone, _ = _resolve([ATS_POSTING])
    assert requested == urls
    assert alone.status == result.status == MATCHED
    assert result.official_job_url is None  # matched evidence never becomes an official URL
    assert result.description_result.final_url == ATS_POSTING


@pytest.mark.parametrize("order", ["skipped_first", "matched_first"])
def test_unretrievable_tracker_still_defers_an_unattested_match(order):
    urls = [REDIRECTING, ATS_POSTING] if order == "skipped_first" else [ATS_POSTING, REDIRECTING]
    result, requested = _resolve(urls, TRACKER)
    assert requested == urls
    assert result.status == resolver.OFFICIAL_SEARCH_DEFERRED
    assert result.official_url_validation_reason == "candidate retrieval skipped by policy"


# Complete matched backfill shares each route's Lensa cap.
def _seed_queue():
    # Aggregator alerts: complete matched jobs stay eligible for an ownership retry.
    for key in ("lensa-new", "lensa-matched-1", "lensa-matched-2", "glassdoor-matched"):
        source = "glassdoor" if key.startswith("glassdoor") else "lensa"
        matched = "matched" in key
        insert_raw_job(key, source=source, title="Senior Data Engineer", company_name="Acme",
                       description=DESCRIPTION if matched else "Short alert",
                       apply_url=f"https://www.glassdoor.com/job-listing/index.htm?jl={key}" if source == "glassdoor"
                       else f"https://lensa.com/job-v1/acme/remote/data-engineer/{key}")
        if matched:
            insert_attempt(key, source=source, status="enriched", official_status=MATCHED,
                           official_resolved_at=OLD, attempted_at=OLD)


@pytest.mark.grouping_off
@pytest.mark.parametrize("cap, expected_lensa", [(None, 3), (2, 2), (1, 1), (0, 0)])
def test_queue_backfill_respects_the_lensa_cap(cap, expected_lensa):
    def scenario():
        _seed_queue()
        selected = enrich_jobs.load_jobs_to_enrich(limit=10, minimum_words=40, source=None, retry_failed=True,
                                                   force=False, lensa_cap=cap)
        keys = [job["record_key"] for job in selected]
        assert sum(job["source"] == "lensa" for job in selected) == expected_lensa
        assert "glassdoor-matched" in keys
        if cap != 0:
            assert keys[0] == "lensa-new"  # unresolved work still precedes matched backfill
        assert [job["enrichment_queue_rank"] for job in selected] == list(range(1, len(keys) + 1))
    with_temp_database(scenario)


@pytest.mark.grouping_off
def test_forced_queue_is_not_capped():
    def scenario():
        _seed_queue()
        selected = enrich_jobs.load_jobs_to_enrich(limit=10, minimum_words=40, source=None, retry_failed=True,
                                                   force=True, lensa_cap=1)
        assert sum(job["source"] == "lensa" for job in selected) == 3
    with_temp_database(scenario)


def test_daily_plan_backfill_shares_the_lensa_cap_and_keeps_lane_order():
    lanes = [plan_job("lensa-new"), plan_job("linkedin-new", source="linkedin")]
    backfill = [retry(key, full=True, status=MATCHED, source=source)
                for key, source in (("lensa-m1", "lensa"), ("linkedin-m1", "linkedin"), ("lensa-m2", "lensa"))]
    uncapped, _ = plan(lanes + backfill)
    capped, stats = plan(lanes + backfill, lensa_cap=1)
    uncapped_keys = [job["record_key"] for job in uncapped]
    capped_keys = [job["record_key"] for job in capped]
    assert sorted(uncapped_keys[:2]) == ["lensa-new", "linkedin-new"]   # lanes before backfill
    assert capped_keys == [key for key in uncapped_keys if key in {"lensa-new", "linkedin-new", "linkedin-m1"}]
    assert stats["runnable"] == 5 and stats["selected"] == 3


# Policy skips on a stored matched record.
def _seed_matched(final_url=ATS_POSTING, attempts=3):
    insert_raw_job("m", source="lensa", title="Data Engineer", company_name="Example Co", description=DESCRIPTION,
                   apply_url=TRACKER)
    insert_attempt("m", source="lensa", status="enriched", official_status=MATCHED,
                   official_resolved_at=OLD, attempted_at=OLD, attempt_count=attempts)
    with database.get_connection() as connection:
        connection.execute("UPDATE job_enrichment_attempts SET final_url = ?, official_url_source = 'greenhouse', "
                           "description_source = ? WHERE record_key = 'm'",
                           [final_url, enrich_jobs.DESCRIPTION_SOURCE_MATCHED_UNVERIFIED])
    return [job for job in selected_jobs() if job["record_key"] == "m"][0]


def _deferred():
    return resolver.OfficialJobResolutionResult(
        status=resolver.OFFICIAL_SEARCH_DEFERRED, official_job_url=None, official_url_source="search",
        official_url_resolved_at=datetime(2026, 12, 8, 20, tzinfo=timezone.utc), official_url_confidence=None,
        official_url_validation_reason="synthetic provider deferral", resolved_title=None,
        resolved_company=None, resolved_location=None)


def _attempt_row():
    with database.get_connection() as connection:
        cursor = connection.execute("SELECT * FROM job_enrichment_attempts WHERE record_key = 'm'")
        return dict(zip([column[0] for column in cursor.description], cursor.fetchone()))


def test_policy_skip_keeps_the_matched_posting_and_attempt_count():
    def scenario():
        job = _seed_matched()
        skipped = policy_skipped_result(TRACKER, "https://sg3email.lensa.com/ls/click")
        enrich_jobs.save_enrichment_attempt(job=job, result=skipped, official_resolution=_deferred())
        row = _attempt_row()
        assert row["status"] == "policy_skipped" and row["http_status"] is None
        assert row["attempt_count"] == 3
        assert row["official_url_status"] == MATCHED and row["official_job_url"] is None
        assert row["final_url"] == ATS_POSTING
        assert row["description_source"] == enrich_jobs.DESCRIPTION_SOURCE_MATCHED_UNVERIFIED
        assert "private" not in str(row["requested_url"])
        with database.get_connection() as connection:
            assert connection.execute("SELECT description FROM raw_jobs WHERE record_key = 'm'").fetchone() == (
                DESCRIPTION,)
    with_temp_database(scenario)


def test_preserved_matched_evidence_is_redacted_when_it_is_a_protected_destination():
    def scenario():
        job = _seed_matched(final_url=TRACKER)
        skipped = policy_skipped_result(TRACKER, "https://sg3email.lensa.com/ls/click")
        enrich_jobs.save_enrichment_attempt(job=job, result=skipped, official_resolution=_deferred())
        assert _attempt_row()["final_url"] == "https://sg3email.lensa.com/ls/click"
    with_temp_database(scenario)


def test_protected_lensa_source_is_not_retrieved_even_when_it_would_reach_an_ats_posting():
    from unittest.mock import patch

    campaign = "https://lensa.com/cgw/private-path?jpsi=private-query"
    requested = []

    def handler(request):
        requested.append(str(request.url))
        if str(request.url) == campaign:
            return httpx.Response(302, headers={"location": ATS_POSTING})
        return httpx.Response(200, headers={"content-type": "text/html"}, text=job_posting_html())

    def scenario():
        insert_raw_job("src", source="lensa", title="Data Engineer", company_name="Example Co", apply_url=campaign)
        job = [j for j in selected_jobs() if j["record_key"] == "src"][0]
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client, \
                patch.object(resolver, "search_candidates", return_value=[]), \
                patch.object(resolver, "discover_ats_candidates", return_value=[]), \
                patch("src.enrichment.employer_careers.discover_employer_candidates", return_value=[]):
            enrich_jobs.process_enrichment_batch([job], client)
        assert requested == []
        with database.get_connection() as connection:
            assert connection.execute("SELECT description FROM raw_jobs WHERE record_key = 'src'").fetchone()[0] in (
                None, "")
            row = connection.execute("SELECT status, official_url_status, requested_url FROM job_enrichment_attempts "
                                     "WHERE record_key = 'src'").fetchone()
        assert row is None or (row[0] == "policy_skipped" and row[1] not in {MATCHED, resolver.OFFICIAL_FOUND_VERIFIED}
                               and "private" not in str(row[2]))
    with_temp_database(scenario)
