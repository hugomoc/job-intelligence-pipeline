"""P5: fit recommendations are independent of official-link verification.

Three dimensions stay separate: fit (APPLY / REVIEW / SKIP), description
integrity (accepted FULL_JD) and application-link verification. Offline only.
"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

import duckdb
import httpx

from src.actionability import (
    PRESERVED_EXCLUSION, SCHEMA, Settings, activity_check_due, attach_cached, effective_status, is_fit_recommended,
    recorded_exclusion, refresh, trusted_key,
)
from src.ai.resume_matcher import MATCHER_PROMPT_VERSION
from src.enrichment.retrieval_policy import RetrievalPolicySkip, check_retrieval_url
from src.residency_eligibility import INELIGIBLE, effective_recommendation
from src.ui.job_links import LINK_PENDING, select_job_open_target
from src.ui.job_visibility import (
    JOB_STATE_UNVERIFIED_SCORED, REVIEW_BUCKET_LOW_FIT, REVIEW_BUCKET_NEEDS_REVIEW, REVIEW_BUCKET_RECOMMENDED,
    REVIEW_FILTER_ALL_RELEVANT, REVIEW_FILTER_NEEDS_REVIEW, REVIEW_FILTER_RECOMMENDED,
    classify_job_fit_bucket, classify_job_review_bucket, count_job_review_buckets, filter_jobs_by_review_filter,
    has_accepted_full_description, is_employer_verified, job_card_state,
)

NOW = datetime(2026, 12, 15, 18, 0, tzinfo=timezone.utc)
CONFIG = Settings(country="United States")
OFFICIAL = "https://job-boards.greenhouse.io/example/jobs/123"
MATCHED = "https://careers.example.com/jobs/123-senior-data-engineer"
SOURCE = "https://www.linkedin.com/jobs/view/4000000001"
EVALUATION = (CONFIG, NOW)


def apply_job(**changes) -> dict:
    """APPLY fit, accepted FULL_JD, no official link and no activity check."""
    job = dict(
        record_key="p5", source="linkedin", source_job_id="4000000001",
        title="Senior Data Engineer", company_name="Example Co", location="Remote",
        apply_url=SOURCE, official_job_url=None, official_url_status="NOT_FOUND",
        resolved_candidate_url=None, enrichment_status="enriched", identity_confidence=0.9,
        application_status="new", ai_score=85, ai_prompt_version=MATCHER_PROMPT_VERSION,
        recommendation="apply", confidence="high", fit_priority_label="High",
        fit_priority_source="AI assessment", has_current_complete_ai_assessment=True,
        candidate_assessment_id="assessment-p5", description_state="FULL_JD",
        description_complete=True, has_incomplete_description=False,
        raw_description_word_count=420, description_word_count=420, description_quality_signals=True,
        ai_scored_at=NOW - timedelta(hours=1), description_updated_at=NOW - timedelta(hours=2),
    )
    job.update(changes)
    return job


def verified(**changes) -> dict:
    return apply_job(**dict(dict(
        official_job_url=OFFICIAL, official_url_status="FOUND_VERIFIED",
        verified_posting_key="greenhouse:123", verified_posting_key_source="official_found_verified",
        verified_posting_key_trust="trusted"), **changes))


def checked(job: dict, status: str, *, age=timedelta(hours=1), context=None) -> dict:
    return dict(job, actionability_status=status, actionability_checked_at=(NOW - age).isoformat(),
                actionability_posting_key=job.get("verified_posting_key") or "",
                actionability_official_url=job.get("official_job_url") or "",
                actionability_candidate_context=context or CONFIG.context, actionability_reason="test",
                actionability_evidence="{}")


def bucket(job: dict) -> str:
    return classify_job_review_bucket(job, actionability_config=CONFIG, now=NOW)


class FitIndependentOfLinkTests(unittest.TestCase):
    def test_verified_official_active_link_remains_actionable(self):
        job = checked(verified(), "ACTIVE")
        self.assertEqual(bucket(job), REVIEW_BUCKET_RECOMMENDED)
        from unittest.mock import patch

        with patch("src.actionability.now_utc", return_value=NOW), \
             patch("src.actionability.settings", return_value=CONFIG):
            target = select_job_open_target(job)

        self.assertEqual((target.label, target.url), ("Open official job", OFFICIAL))
        self.assertEqual(target.note, "Verified official employer/ATS posting.")

    def test_verified_official_link_without_a_current_check_is_actionable_but_unconfirmed(self):
        for job in (verified(), checked(verified(), "UNKNOWN"), checked(verified(), "ACTIVE", age=timedelta(days=3))):
            with self.subTest(status=job.get("actionability_status")):
                self.assertEqual(effective_status(job, CONFIG, NOW), "UNKNOWN")
                self.assertEqual(bucket(job), REVIEW_BUCKET_RECOMMENDED)
        target = select_job_open_target(verified())
        self.assertEqual(target.label, "Open official job")
        self.assertIn("unconfirmed", target.note)

    def test_matched_unverified_link_is_actionable_and_labelled_not_verified(self):
        job = apply_job(official_url_status="MATCHED_UNVERIFIED", resolved_candidate_url=MATCHED)
        self.assertEqual(bucket(job), REVIEW_BUCKET_RECOMMENDED)
        target = select_job_open_target(job)
        self.assertEqual((target.label, target.url), ("Open matched posting (not verified)", MATCHED))
        self.assertFalse(is_employer_verified(job))
        self.assertEqual(job_card_state(job), JOB_STATE_UNVERIFIED_SCORED)
        # A matched posting on an aggregator alert keeps the same honest label.
        lensa = apply_job(source="lensa", apply_url="https://lensa.com/job-v1/x", official_url_status="MATCHED_UNVERIFIED",
                          resolved_candidate_url=MATCHED)
        self.assertEqual(bucket(lensa), REVIEW_BUCKET_RECOMMENDED)
        self.assertEqual(select_job_open_target(lensa).label, "Open matched posting (not verified)")

    def test_safe_source_link_is_actionable(self):
        direct = apply_job()
        self.assertEqual(bucket(direct), REVIEW_BUCKET_RECOMMENDED)
        self.assertEqual(select_job_open_target(direct).url, SOURCE)
        self.assertNotIn("verified official", select_job_open_target(direct).label.casefold())
        aggregator = apply_job(source="bebee", apply_url="https://us.bebee.com/job/abc")
        self.assertEqual(bucket(aggregator), REVIEW_BUCKET_RECOMMENDED)
        target = select_job_open_target(aggregator)
        self.assertEqual((target.label, target.url),
                         ("Open original source listing — unverified", "https://us.bebee.com/job/abc"))

    def test_no_usable_link_keeps_the_fit_and_requires_manual_lookup(self):
        cases = {
            "no source link": apply_job(apply_url=""),
            "aggregator without a usable link": apply_job(source="bebee", apply_url="javascript:alert(1)"),
            "credentials in source link": apply_job(source="bebee", apply_url="https://user:pw@us.bebee.com/job/abc"),
            "protected ZipRecruiter tracker": apply_job(source="ziprecruiter",
                                                        apply_url="https://www.ziprecruiter.com/km/abc"),
        }
        for name, job in cases.items():
            with self.subTest(name):
                self.assertEqual(bucket(job), REVIEW_BUCKET_RECOMMENDED)
                self.assertEqual(effective_recommendation(job), "apply")
                target = select_job_open_target(job)
                self.assertIsNone(target.url)
                # R-01: unfinished automatic recovery is not a request for manual work.
                self.assertEqual(target.label, LINK_PENDING)
                self.assertNotIn("manual", target.note)
                self.assertNotIn("verified", target.label.casefold().replace("unverified", ""))

    def test_links_that_exist_do_not_carry_the_manual_lookup_note(self):
        for job in (checked(verified(), "ACTIVE"), apply_job(),
                    apply_job(official_url_status="MATCHED_UNVERIFIED", resolved_candidate_url=MATCHED)):
            self.assertNotIn("manually", select_job_open_target(job).note or "")


class DescriptionIntegrityTests(unittest.TestCase):
    def test_rejected_description_identity_is_not_actionable(self):
        for job in (apply_job(enrichment_status="resolution_rejected"),
                    apply_job(enrichment_status="resolution_rejected", description_state=None),
                    apply_job(conflicting_posting_identity=True)):
            with self.subTest(job.get("enrichment_status"), conflict=job.get("conflicting_posting_identity")):
                self.assertFalse(has_accepted_full_description(job))
                self.assertEqual(bucket(job), REVIEW_BUCKET_NEEDS_REVIEW)

    def test_active_user_paste_overrides_a_historical_rejection_as_before(self):
        job = apply_job(enrichment_status="resolution_rejected", manual_description_active=True)
        self.assertTrue(has_accepted_full_description(job))
        self.assertEqual(bucket(job), REVIEW_BUCKET_RECOMMENDED)

    def test_insufficient_description_is_not_actionable(self):
        cases = (
            apply_job(description_state="PARTIAL_JD", raw_description_word_count=60, description_word_count=60),
            apply_job(description_state="NEEDS_ENRICHMENT", raw_description_word_count=0, description_word_count=0),
            apply_job(has_incomplete_description=True),
            apply_job(description_complete=False),
            apply_job(description_state=None, raw_description_word_count=40, description_word_count=40),
            apply_job(description_state=None, description_quality_signals=False),
        )
        for job in cases:
            with self.subTest(state=job["description_state"], words=job["raw_description_word_count"]):
                self.assertFalse(has_accepted_full_description(job))
                self.assertEqual(bucket(job), REVIEW_BUCKET_NEEDS_REVIEW)
        # Insufficient descriptions with a verified ACTIVE posting keep today's behaviour.
        self.assertEqual(bucket(checked(verified(description_state="PARTIAL_JD"), "ACTIVE")),
                         REVIEW_BUCKET_RECOMMENDED)


class FitRecommendationUnchangedTests(unittest.TestCase):
    def test_review_is_not_promoted(self):
        review = apply_job(recommendation="review", ai_score=78, confidence="medium")
        self.assertEqual(bucket(review), REVIEW_BUCKET_NEEDS_REVIEW)
        self.assertEqual(bucket(checked(verified(recommendation="review", ai_score=78), "ACTIVE")),
                         REVIEW_BUCKET_RECOMMENDED)
        self.assertEqual(effective_recommendation(review), "review")
        self.assertEqual(review["recommendation"], "review")

    def test_skip_is_not_promoted(self):
        self.assertEqual(bucket(apply_job(recommendation="skip", ai_score=30)), REVIEW_BUCKET_LOW_FIT)
        self.assertEqual(bucket(apply_job(recommendation="skip", ai_score=55, confidence="high")), REVIEW_BUCKET_LOW_FIT)
        # At any score and confidence (December 24, 2026), also with an ACTIVE check.
        high = apply_job(recommendation="skip", ai_score=65, confidence="medium")
        self.assertEqual(bucket(high), REVIEW_BUCKET_LOW_FIT)
        self.assertEqual(bucket(checked(verified(recommendation="skip", ai_score=65, confidence="medium"), "ACTIVE")),
                         REVIEW_BUCKET_LOW_FIT)
        self.assertEqual(effective_recommendation(high), "skip")

    def test_unscored_job_with_full_description_still_needs_review(self):
        job = apply_job(ai_score=None, recommendation=None, has_current_complete_ai_assessment=False,
                        candidate_assessment_id=None)
        self.assertEqual(bucket(job), REVIEW_BUCKET_NEEDS_REVIEW)


class ExclusionTests(unittest.TestCase):
    def test_closed_or_geographically_mismatched_postings_stay_excluded(self):
        for status in ("INACTIVE", "LOCATION_MISMATCH"):
            with self.subTest(status):
                self.assertEqual(bucket(checked(verified(), status)), REVIEW_BUCKET_NEEDS_REVIEW)

    def test_expired_ttl_does_not_turn_recorded_closure_into_a_recommendation(self):
        for status in ("INACTIVE", "LOCATION_MISMATCH"):
            with self.subTest(status):
                job = checked(verified(), status, age=timedelta(days=10))
                self.assertEqual(effective_status(job, CONFIG, NOW), "UNKNOWN")
                self.assertEqual(recorded_exclusion(job, CONFIG), status)
                self.assertEqual(bucket(job), REVIEW_BUCKET_NEEDS_REVIEW)

    def test_recorded_result_for_another_url_or_candidate_context_does_not_exclude(self):
        moved = dict(checked(verified(), "INACTIVE"), official_job_url=OFFICIAL.replace("123", "456"),
                     verified_posting_key="greenhouse:456")
        self.assertEqual(recorded_exclusion(moved, CONFIG), "")
        other_context = checked(verified(), "LOCATION_MISMATCH", context=json.dumps({"country": "Canada"}))
        self.assertEqual(recorded_exclusion(other_context, CONFIG), "")
        self.assertEqual(bucket(other_context), REVIEW_BUCKET_RECOMMENDED)

    def test_residency_ineligible_new_job_stays_in_needs_review(self):
        job = apply_job(residency_status=INELIGIBLE, residency_evidence="Must reside in Texas")
        self.assertEqual(bucket(job), REVIEW_BUCKET_NEEDS_REVIEW)

    def test_applied_and_removed_history_is_unchanged_and_never_a_new_recommendation(self):
        for status in ("applied", "removed"):
            for job in (apply_job(application_status=status), checked(verified(application_status=status), "ACTIVE"),
                        apply_job(application_status=status, description_state="PARTIAL_JD")):
                with self.subTest(status):
                    self.assertEqual(bucket(job), classify_job_fit_bucket(job))
                    self.assertFalse(is_fit_recommended(job))

    def test_disputed_application_status_waits_for_the_user(self):
        self.assertEqual(bucket(apply_job(application_status_conflict=True)), REVIEW_BUCKET_NEEDS_REVIEW)


class LinkSafetyTests(unittest.TestCase):
    def test_protected_or_third_party_urls_never_become_verified(self):
        cases = {
            "lensa tracker": "https://email.mg2.lensa.com/c/abc",
            "lensa click": "https://sg1email.lensa.com/ls/click?upn=abc",
            "bebee listing": "https://us.bebee.com/job/abc",
            "dice listing": "https://www.dice.com/job-detail/abc",
        }
        for name, url in cases.items():
            with self.subTest(name):
                job = apply_job(official_job_url=url, official_url_status="FOUND_VERIFIED",
                                verified_posting_key="official-url:" + url,
                                verified_posting_key_source="official_found_verified",
                                verified_posting_key_trust="trusted")
                self.assertEqual(trusted_key(job), "")
                self.assertFalse(is_employer_verified(job))
                target = select_job_open_target(job)
                if "lensa" in name:   # R-01: an opaque tracker is never offered; the source page is
                    self.assertEqual((target.label, target.url), ("Open job", SOURCE))
                    continue
                self.assertEqual(target.label, "Inspect third-party listing")
                self.assertIn("not verified", target.note)

    def test_protected_alert_links_keep_retrieval_and_navigation_restrictions(self):
        zip_job = apply_job(source="ziprecruiter", apply_url="https://www.ziprecruiter.com/ekm/abc",
                            official_job_url="https://www.ziprecruiter.com/km/abc",
                            official_url_status="MATCHED_UNVERIFIED",
                            resolved_candidate_url="https://www.ziprecruiter.com/jobs/v2/abc")
        target = select_job_open_target(zip_job)
        self.assertEqual((target.label, target.url), (LINK_PENDING, None))
        self.assertIn("reserved for identifying the email card", target.note)
        for url in ("https://www.ziprecruiter.com/km/abc", "https://cts.indeed.com/v3/abc",
                    "https://email.lensa.com/f/a/abc"):
            with self.subTest(url):
                with self.assertRaises(RetrievalPolicySkip):
                    check_retrieval_url(url)

    def test_unverified_link_is_never_labelled_verified(self):
        jobs = (apply_job(official_url_status="MATCHED_UNVERIFIED", resolved_candidate_url=MATCHED),
                apply_job(resolved_candidate_url=MATCHED), apply_job(), apply_job(source="bebee"),
                apply_job(official_url_status="MATCHED_UNVERIFIED", resolved_candidate_url=MATCHED,
                          identity_confidence=0.5))
        for job in jobs:
            label = select_job_open_target(job).label
            self.assertNotIn("Open official job", label)
            self.assertNotIn("Open verified job", label)


class CountsAndFiltersTests(unittest.TestCase):
    def cohort(self):
        return [
            dict(checked(verified(), "ACTIVE"), record_key="verified-active"),
            dict(apply_job(official_url_status="MATCHED_UNVERIFIED", resolved_candidate_url=MATCHED),
                 record_key="matched"),
            dict(apply_job(), record_key="source"),
            dict(apply_job(apply_url=""), record_key="manual"),
            dict(apply_job(recommendation="review", ai_score=78), record_key="review"),
            dict(apply_job(enrichment_status="resolution_rejected"), record_key="rejected"),
            dict(checked(verified(), "INACTIVE"), record_key="closed"),
            dict(apply_job(recommendation="skip", ai_score=30), record_key="skip"),
        ]

    def test_counts_and_filters_follow_the_separated_rule(self):
        jobs = self.cohort()
        self.assertEqual(count_job_review_buckets(jobs, evaluation=EVALUATION),
                         {REVIEW_BUCKET_RECOMMENDED: 4, REVIEW_BUCKET_NEEDS_REVIEW: 3, REVIEW_BUCKET_LOW_FIT: 1})
        keys = lambda f: {j["record_key"] for j in filter_jobs_by_review_filter(jobs, f, evaluation=EVALUATION)}
        self.assertEqual(keys(REVIEW_FILTER_RECOMMENDED), {"verified-active", "matched", "source", "manual"})
        self.assertEqual(keys(REVIEW_FILTER_NEEDS_REVIEW), {"review", "rejected", "closed"})
        self.assertEqual(len(keys(REVIEW_FILTER_ALL_RELEVANT)), 7)

    def test_workflow_cohort_metrics_use_the_same_rule(self):
        from src.workflow_diagnostics import observe_cohort

        class Run:
            scored_keys = {j["record_key"] for j in self.cohort()}
            events = []
            def event(self, name, **data):
                self.events.append((name, data))

        run = Run()
        observe_cohort(run, self.cohort(), EVALUATION)
        metrics = run.events[-1][1]["metrics"]
        self.assertEqual((metrics["cohort_recommended"], metrics["cohort_needs_review"], metrics["cohort_low_fit"]),
                         (4, 3, 1))
        self.assertEqual((metrics["cohort_verified"], metrics["cohort_unverified"]), (2, 6))


class RefreshMetricTests(unittest.TestCase):
    def test_inconclusive_check_counts_as_needs_review_only_when_it_is(self):
        class Offline:
            def get(self, url):
                raise httpx.ConnectError("offline test client", request=httpx.Request("GET", url))

        jobs = [dict(verified(), record_key="apply"),
                dict(verified(recommendation="review", ai_score=78, official_job_url=OFFICIAL.replace("123", "456"),
                              verified_posting_key="greenhouse:456"), record_key="review")]
        with duckdb.connect(":memory:") as connection:
            metrics = refresh(jobs, connection, Offline(), CONFIG, NOW)
            stored = connection.execute("SELECT count(*) FROM job_actionability").fetchone()[0]
        self.assertEqual((metrics["checks"], metrics["UNKNOWN"], metrics["moved_to_needs_review"]), (2, 2, 1))
        self.assertEqual(stored, 2)
        self.assertEqual([bucket(job) for job in jobs], [REVIEW_BUCKET_RECOMMENDED, REVIEW_BUCKET_NEEDS_REVIEW])


def posting_page(*, apply=True) -> str:
    """The exact verified posting, open, US-remote, with an application control."""
    node = {"@type": "JobPosting", "title": "Senior Data Engineer", "hiringOrganization": {"name": "Example Co"},
            "identifier": {"value": "123"}, "jobLocation": {"name": "Remote - US"},
            "description": "Responsibilities: build data pipelines. Requirements: Python and SQL. " * 30}
    return ('<script type="application/ld+json">' + json.dumps(node) + "</script><h1>Senior Data Engineer</h1><main>"
            + node["description"] + "</main>"
            + ('<form id="application"><button>Apply now</button></form>' if apply else ""))


def mock_client(*, html="", code=200, error=None) -> httpx.Client:
    def handler(request):
        if error:
            raise error("offline test error", request=request)
        return httpx.Response(code, text=html, headers={"content-type": "text/html"}, request=request)
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


# Inconclusive outcomes: network failure, rate limiting, and a fetched page
# that neither confirms nor denies the posting is open.
INCONCLUSIVE = {
    "network": dict(error=httpx.ConnectError),
    "http_429": dict(html="Too many requests", code=429),
    "inconclusive_page": dict(html=posting_page(apply=False)),
}

COLUMNS = ("record_key", "actionability_status", "actionability_checked_at", "actionability_reason",
           "actionability_posting_key", "actionability_official_url", "actionability_candidate_context",
           "actionability_evidence")


def seed_check(connection, job, status, *, age=timedelta(days=10), context=None, url=None):
    connection.execute(SCHEMA)
    connection.execute("INSERT OR REPLACE INTO job_actionability VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (
        job["record_key"], status, (NOW - age).isoformat(), "seeded " + status, job["verified_posting_key"],
        url or job["official_job_url"], context or CONFIG.context, "{}"))


def stored_check(connection, record_key) -> dict:
    row = connection.execute("SELECT * FROM job_actionability WHERE record_key = ?", [record_key]).fetchone()
    return dict(zip(COLUMNS, row))


def run_refresh(connection, job, at=NOW, **client_options):
    with mock_client(**client_options) as client:
        return refresh([job], connection, client, CONFIG, at)


class ExclusionPreservationTests(unittest.TestCase):
    """An inconclusive check never replaces confirmed closure or geography evidence."""

    def assert_preserved(self, connection, job, status, metrics):
        stored = stored_check(connection, job["record_key"])
        evidence = json.loads(stored["actionability_evidence"])
        self.assertEqual(stored["actionability_status"], "UNKNOWN")
        self.assertEqual(stored["actionability_checked_at"], NOW.isoformat())
        self.assertEqual(evidence[PRESERVED_EXCLUSION]["status"], status)
        self.assertIn(f"earlier {status} result still applies", stored["actionability_reason"])
        self.assertEqual(effective_status(job, CONFIG, NOW), "UNKNOWN")
        self.assertEqual(recorded_exclusion(job, CONFIG), status)
        self.assertEqual(bucket(job), REVIEW_BUCKET_NEEDS_REVIEW)
        self.assertEqual((metrics["checks"], metrics["UNKNOWN"], metrics["exclusion_preserved"],
                          metrics["removed_from_recommended"], metrics["moved_to_needs_review"]), (1, 1, 1, 0, 1))

    def test_expired_inactive_followed_by_unknown_remains_excluded(self):
        for name, options in INCONCLUSIVE.items():
            with self.subTest(name), duckdb.connect(":memory:") as connection:
                job = verified()
                seed_check(connection, job, "INACTIVE")
                self.assertTrue(activity_check_due(job, CONFIG, NOW))
                metrics = run_refresh(connection, job, **options)
                self.assert_preserved(connection, job, "INACTIVE", metrics)
                self.assertEqual((metrics["network"], metrics["blocked"]),
                                 {"network": (1, 0), "http_429": (0, 1)}.get(name, (0, 0)))

    def test_expired_location_mismatch_followed_by_unknown_remains_excluded_for_the_same_context(self):
        for name, options in INCONCLUSIVE.items():
            with self.subTest(name), duckdb.connect(":memory:") as connection:
                job = verified()
                seed_check(connection, job, "LOCATION_MISMATCH")
                metrics = run_refresh(connection, job, **options)
                self.assert_preserved(connection, job, "LOCATION_MISMATCH", metrics)

    def test_exclusions_that_do_not_apply_are_not_carried_forward(self):
        cases = {
            "other_candidate_context": dict(status="LOCATION_MISMATCH", context=json.dumps({"country": "Canada"})),
            "other_official_url": dict(status="INACTIVE", url=OFFICIAL.replace("123", "999")),
        }
        for name, case in cases.items():
            with self.subTest(name), duckdb.connect(":memory:") as connection:
                job = verified()
                seed_check(connection, job, case.pop("status"), **case)
                metrics = run_refresh(connection, job, error=httpx.ConnectError)
                evidence = json.loads(stored_check(connection, "p5")["actionability_evidence"])
                self.assertNotIn(PRESERVED_EXCLUSION, evidence)
                self.assertEqual(metrics["exclusion_preserved"], 0)
                self.assertEqual(bucket(job), REVIEW_BUCKET_RECOMMENDED)

    def test_preserved_exclusion_applies_only_to_the_same_official_url(self):
        with duckdb.connect(":memory:") as connection:
            job = verified()
            seed_check(connection, job, "INACTIVE")
            run_refresh(connection, job, error=httpx.ConnectError)
        moved = dict(job, official_job_url=OFFICIAL.replace("123", "456"), verified_posting_key="greenhouse:456")
        self.assertEqual(recorded_exclusion(moved, CONFIG), "")
        other_context = Settings(country="Canada")
        self.assertEqual(recorded_exclusion(job, other_context), "INACTIVE")

    def test_repeated_unknown_checks_keep_the_original_exclusion_and_retry_normally(self):
        with duckdb.connect(":memory:") as connection:
            job = verified()
            seed_check(connection, job, "INACTIVE")
            original = stored_check(connection, "p5")
            run_refresh(connection, job, error=httpx.ConnectError)
            # The inconclusive check is cached for the ordinary TTL, then retried.
            self.assertFalse(activity_check_due(job, CONFIG, NOW + timedelta(hours=23)))
            later = NOW + timedelta(hours=25)
            self.assertTrue(activity_check_due(job, CONFIG, later))
            metrics = run_refresh(connection, job, at=later, html="Too many requests", code=429)
            stored = stored_check(connection, "p5")
            preserved = json.loads(stored["actionability_evidence"])[PRESERVED_EXCLUSION]
        self.assertEqual((metrics["checks"], metrics["exclusion_preserved"]), (1, 1))
        self.assertEqual(stored["actionability_checked_at"], later.isoformat())
        self.assertEqual((preserved["status"], preserved["checked_at"], preserved["reason"]),
                         ("INACTIVE", original["actionability_checked_at"], original["actionability_reason"]))
        self.assertNotIn(PRESERVED_EXCLUSION, preserved)
        self.assertEqual(recorded_exclusion(job, CONFIG), "INACTIVE")

    def test_valid_active_result_clears_the_exclusion(self):
        for status in ("INACTIVE", "LOCATION_MISMATCH"):
            for preserved_first in (False, True):
                with self.subTest(status=status, after_unknown=preserved_first), duckdb.connect(":memory:") as connection:
                    job = verified()
                    seed_check(connection, job, status)
                    at = NOW
                    if preserved_first:
                        run_refresh(connection, job, error=httpx.ConnectError)
                        self.assertEqual(recorded_exclusion(job, CONFIG), status)
                        at = NOW + timedelta(hours=25)
                    metrics = run_refresh(connection, job, at=at, html=posting_page())
                    stored = stored_check(connection, "p5")
                    self.assertEqual((metrics["ACTIVE"], metrics["exclusion_preserved"]), (1, 0))
                    self.assertEqual(stored["actionability_status"], "ACTIVE")
                    self.assertNotIn(PRESERVED_EXCLUSION, json.loads(stored["actionability_evidence"]))
                    self.assertEqual(recorded_exclusion(job, CONFIG), "")
                    self.assertEqual(classify_job_review_bucket(job, CONFIG, at), REVIEW_BUCKET_RECOMMENDED)
                    # Once the ACTIVE result expires, the job keeps its link-independent recommendation.
                    self.assertEqual(classify_job_review_bucket(job, CONFIG, at + timedelta(days=3)),
                                     REVIEW_BUCKET_RECOMMENDED)

    def test_conclusive_exclusions_still_replace_each_other(self):
        with duckdb.connect(":memory:") as connection:
            job = verified()
            seed_check(connection, job, "LOCATION_MISMATCH")
            run_refresh(connection, job, error=httpx.ConnectError)
            metrics = run_refresh(connection, job, at=NOW + timedelta(hours=25), html="<h1>This job has been removed</h1>")
            stored = stored_check(connection, "p5")
        self.assertEqual((stored["actionability_status"], metrics["removed_from_recommended"]), ("INACTIVE", 1))
        self.assertNotIn(PRESERVED_EXCLUSION, json.loads(stored["actionability_evidence"]))

    def test_unknown_without_previous_exclusion_still_allows_an_apply_recommendation(self):
        for name, options in INCONCLUSIVE.items():
            with self.subTest(name), duckdb.connect(":memory:") as connection:
                job = verified()
                metrics = run_refresh(connection, job, **options)
                stored = stored_check(connection, "p5")
                self.assertEqual(stored["actionability_status"], "UNKNOWN")
                self.assertNotIn(PRESERVED_EXCLUSION, json.loads(stored["actionability_evidence"]))
                self.assertEqual((metrics["exclusion_preserved"], metrics["moved_to_needs_review"]), (0, 0))
                self.assertEqual(recorded_exclusion(job, CONFIG), "")
                self.assertEqual(bucket(job), REVIEW_BUCKET_RECOMMENDED)

    def test_preservation_survives_database_persistence_and_reload(self):
        def cohort():
            # Distinct postings, so each is checked rather than deferred as a duplicate.
            return [verified(record_key=key, official_job_url=OFFICIAL.replace("123", posting),
                             verified_posting_key="greenhouse:" + posting)
                    for key, posting in (("closed", "123"), ("geo", "789"), ("clean", "456"))]

        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "p5_preservation.duckdb")
            with duckdb.connect(path) as connection:
                closed, geo, _ = jobs = cohort()
                seed_check(connection, closed, "INACTIVE")
                seed_check(connection, geo, "LOCATION_MISMATCH")
                with mock_client(error=httpx.ConnectError) as client:
                    metrics = refresh(jobs, connection, client, CONFIG, NOW)
            self.assertEqual((metrics["checks"], metrics["UNKNOWN"], metrics["exclusion_preserved"]), (3, 3, 2))
            # A new connection and fresh job rows: the stored checks are read back from disk.
            with duckdb.connect(path, read_only=True) as connection:
                reloaded = attach_cached(cohort(), connection)
        self.assertEqual([job["actionability_status"] for job in reloaded], ["UNKNOWN"] * 3)
        self.assertEqual([recorded_exclusion(job, CONFIG) for job in reloaded], ["INACTIVE", "LOCATION_MISMATCH", ""])
        self.assertEqual([bucket(job) for job in reloaded],
                         [REVIEW_BUCKET_NEEDS_REVIEW, REVIEW_BUCKET_NEEDS_REVIEW, REVIEW_BUCKET_RECOMMENDED])
        self.assertEqual(count_job_review_buckets(reloaded, evaluation=EVALUATION),
                         {REVIEW_BUCKET_RECOMMENDED: 1, REVIEW_BUCKET_NEEDS_REVIEW: 2, REVIEW_BUCKET_LOW_FIT: 0})

if __name__ == "__main__":
    unittest.main()
