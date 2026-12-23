"""P1c-1 trust-boundary inventory regressions (second review).

Each test covers a defect found while inventorying description writes,
bare-key comparisons and caller-supplied trust metadata, beyond the three
independently demonstrated blockers. Synthetic fixtures, disposable
databases and mocked HTTP only.
"""
from __future__ import annotations

import pytest
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

from src import enrich_jobs
from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats.base import OfficialJobCandidate
from src.enrichment.job_description import extract_job_description_from_html
from src.test_enrich_jobs_official_retry import insert_attempt, insert_raw_job, mark_ownership_verified, \
    with_temp_database, link_owner_to_registry
from src.test_p1c1_review_corrections import (
    COMPANY, GH, ICIMS_ENDEAVOR, ICIMS_OTHER, LONG_JD, TITLE, VERIFIED, description, found, jsonld, loaded, row,
)
from src.verified_posting_identity import OwnershipEvidenceError, VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP

LENSA = "https://lensa.com/cgw/p1c1-trust-boundary"


def page(url):
    return httpx.Response(200, text=jsonld(url=url), headers={"content-type": "text/html"})


class ImmediateWriteTests(unittest.TestCase):
    """process_enrichment_job's immediate mode (used by the backlog drain)."""

    def test_immediate_mode_validates_an_official_description_before_writing(self):
        # A FOUND_VERIFIED resolution on an ATS tenant without ownership evidence
        # is refused by the save boundary; the immediate path must not have
        # already written (with trusted-official privileges) before that check.
        def scenario():
            job = loaded("j")
            result, validation, resolution = found(source="greenhouse")          # no attestation
            blocked = replace(extract_job_description_from_html(job["apply_url"], job["apply_url"], 403, "x"),
                              status="blocked")
            with patch.object(enrich_jobs, "fetch_job_description", return_value=blocked), \
                    patch.object(enrich_jobs, "resolve_official_job", return_value=resolution):
                processed = enrich_jobs.process_enrichment_job(job, client=None)   # immediate mode
            self.assertFalse(processed.updated)
            self.assertEqual(description("j"), "")
            with self.assertRaises(OwnershipEvidenceError):
                enrich_jobs.save_enrichment_attempt(job=job, result=processed.result,
                                                    status=processed.stored_status,
                                                    identity_validation=processed.identity_validation,
                                                    official_resolution=processed.official_resolution)
            self.assertNotEqual(row("j").get("official_url_status"), VERIFIED)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_immediate_mode_still_writes_an_owned_verified_description(self):
        # Positive control: genuine persisted ownership of the same posting.
        def scenario():
            insert_raw_job("owner", source="linkedin", company_name=COMPANY, title=TITLE,
                           description=LONG_JD, apply_url="https://www.linkedin.com/jobs/view/123/")
            insert_attempt("owner", source="linkedin", status="enriched", official_status=VERIFIED,
                           official_url=GH, verified_posting_key="greenhouse:101",
                           official_resolved_title=TITLE, official_resolved_company=COMPANY)
            link_owner_to_registry("owner", COMPANY, GH.rsplit("/jobs/", 1)[0], GH)
            job = loaded("j")
            result, validation, resolution = found(source="greenhouse", attestation="persisted_record")
            resolution = replace(resolution, ownership_record_key="owner")
            blocked = replace(extract_job_description_from_html(job["apply_url"], job["apply_url"], 403, "x"),
                              status="blocked")
            with patch.object(enrich_jobs, "fetch_job_description", return_value=blocked), \
                    patch.object(enrich_jobs, "resolve_official_job", return_value=resolution):
                processed = enrich_jobs.process_enrichment_job(job, client=None)
            self.assertTrue(processed.updated)
            self.assertEqual(description("j"), result.description)
            enrich_jobs.save_enrichment_attempt(job=job, result=processed.result, status=processed.stored_status,
                                                identity_validation=processed.identity_validation,
                                                official_resolution=processed.official_resolution)
            self.assertEqual((row("j")["official_url_status"], row("j")["verified_posting_key_source"]),
                             (VERIFIED, VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP))
        with_temp_database(scenario)


class TrustedFlagTests(unittest.TestCase):
    def test_trusted_flag_alone_cannot_supersede_a_paste(self):
        # description_update_trusted was an independent grant: with no
        # verification at all it replaced an active user-pasted description.
        from src import description_attachment as attach
        from src.test_description_attachment import (
            OFFICIAL, PASTE, candidate, description as stored, enrichment_view, result, row as table_row, save,
            seed_attempt, seed_glassdoor,
        )
        from src.test_recommendation_repository import with_temp_review_database
        def run():
            candidate(); seed_glassdoor("target"); seed_attempt("target")
            save("target", PASTE)
            pasted = stored("target")
            official = result(OFFICIAL)
            try:
                enrich_jobs.save_enrichment_attempt(job=enrichment_view("target"), result=official, status="enriched",
                                                    description_update=official, description_update_trusted=True)
            except ValueError:
                pass
            self.assertEqual(stored("target"), pasted)
            self.assertEqual(table_row(attach.ATTACHMENT_TABLE, "target")[0]["status"], "active")
        with_temp_review_database(run)


class CallerMetadataTests(unittest.TestCase):
    def test_direct_refresh_requires_the_persisted_verification_not_the_callers_dict(self):
        # trusted_known_official_description_url read status/trust from the job
        # dictionary: a fabricated dict authorized a trusted immediate write.
        def scenario():
            insert_raw_job("forged", source="linkedin", title=TITLE, company_name=COMPANY,
                           apply_url="https://www.linkedin.com/jobs/view/222/")
            job = dict(row("forged") or {}, record_key="forged", source="linkedin", title=TITLE,
                       company_name=COMPANY, location="Remote", apply_url="https://www.linkedin.com/jobs/view/222/",
                       description="", current_word_count=0, official_url_status=VERIFIED, official_job_url=GH,
                       verified_posting_key="greenhouse:101", verified_posting_key_trust="trusted",
                       verified_posting_key_source=VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP,
                       official_url_source="employer")
            def handle(request):
                return page(GH) if str(request.url) == GH else httpx.Response(404)
            with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client, \
                    patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
                report = enrich_jobs.fetch_verified_official_description(job, client, persist=True)
            self.assertFalse(report.updated)
            self.assertEqual(description("forged"), "")
        with_temp_database(scenario)

    def test_preservation_is_rechecked_inside_the_save_transaction(self):
        # The pre-transaction read saw a verification that is no longer persisted
        # (concurrent change): the in-transaction recheck refuses preservation.
        def scenario():
            job = loaded("j")
            result, validation, resolution = found(source="greenhouse")
            stale = dict(official_url_status=VERIFIED, official_job_url=GH, verified_posting_key="greenhouse:101",
                         verified_posting_key_source="official_found_verified", verified_posting_key_trust="trusted",
                         verified_posting_key_verified_at=datetime.now(timezone.utc))
            with patch.object(enrich_jobs, "prior_persisted_verification", return_value=stale):
                with self.assertRaises(OwnershipEvidenceError):
                    enrich_jobs.save_enrichment_attempt(job, result, status="enriched",
                                                        identity_validation=validation,
                                                        official_resolution=resolution)
            self.assertNotEqual(row("j").get("official_url_status"), VERIFIED)
        with_temp_database(scenario)


class BareKeyComparisonTests(unittest.TestCase):
    def test_known_candidate_on_another_tenant_is_not_the_known_posting(self):
        # verify_known_official_candidate compared bare keys: icims:5774 on
        # another iCIMS host was labelled as the historical candidate's posting.
        job = {"record_key": "new", "source": "lensa", "title": TITLE, "company_name": COMPANY,
               "location": "Remote", "apply_url": LENSA,
               "known_official_candidate_status": "single_candidate_needs_verification",
               "known_official_candidate_key": "icims:5774", "known_official_candidate_url": ICIMS_ENDEAVOR,
               "known_official_candidate_record_key": "historical", "known_official_candidate_source": "linkedin"}
        fetched = extract_job_description_from_html(LENSA, ICIMS_OTHER, 200, jsonld(url=ICIMS_OTHER))
        validation = enrich_jobs.validate_enrichment_identity(job, fetched)
        self.assertTrue(validation.accepted)
        verification = enrich_jobs.verify_known_official_candidate(job, fetched, validation)
        self.assertNotEqual(verification.state, enrich_jobs.KNOWN_CANDIDATE_MATCH_VERIFIED)
        self.assertNotEqual(job.get("matched_prior_record_key"), "historical")

    def test_known_candidate_same_tenant_still_matches(self):
        job = {"record_key": "new", "source": "lensa", "title": TITLE, "company_name": COMPANY,
               "location": "Remote", "apply_url": LENSA,
               "known_official_candidate_status": "single_candidate_needs_verification",
               "known_official_candidate_key": "icims:5774", "known_official_candidate_url": ICIMS_ENDEAVOR,
               "known_official_candidate_record_key": "historical", "known_official_candidate_source": "linkedin"}
        fetched = extract_job_description_from_html(LENSA, ICIMS_ENDEAVOR, 200, jsonld(url=ICIMS_ENDEAVOR))
        validation = enrich_jobs.validate_enrichment_identity(job, fetched)
        verification = enrich_jobs.verify_known_official_candidate(job, fetched, validation)
        self.assertEqual(verification.state, enrich_jobs.KNOWN_CANDIDATE_MATCH_VERIFIED)
        self.assertEqual(job.get("matched_prior_record_key"), "historical")

    def icims_fallback(self, framed_target):
        candidate = OfficialJobCandidate(ICIMS_ENDEAVOR, TITLE, "icims")
        iframe = resolver._icims_iframe_url(ICIMS_ENDEAVOR)
        def handle(request):
            url = str(request.url)
            if url == iframe and framed_target != iframe:
                return httpx.Response(302, headers={"location": framed_target}, request=request)
            if url == framed_target:
                return httpx.Response(200, text=jsonld(url=framed_target), headers={"content-type": "text/html"},
                                      request=request)
            return httpx.Response(404, request=request)
        empty = extract_job_description_from_html(ICIMS_ENDEAVOR, ICIMS_ENDEAVOR, 200, "<html></html>")
        with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client:
            return resolver._ats_posting_detail_fallback(candidate, client, empty, False)

    def test_icims_iframe_fallback_ignores_another_tenant(self):
        other_iframe = resolver._icims_iframe_url(ICIMS_OTHER)
        out = self.icims_fallback(other_iframe)
        self.assertNotEqual(out.status, "enriched")
        self.assertIn("different posting, ignored", out.posting_detail or "")

    def test_icims_iframe_fallback_keeps_the_same_posting(self):
        out = self.icims_fallback(resolver._icims_iframe_url(ICIMS_ENDEAVOR))
        self.assertEqual(out.status, "enriched")
        self.assertTrue((out.posting_detail or "").startswith("used:"))


class UltiProHostnameBoundaryTests(unittest.TestCase):
    def test_shared_platform_covers_ultipro_and_subdomains_only_on_label_boundaries(self):
        from src.verified_posting_identity import (
            is_ats_hosted_posting, is_shared_recruiting_platform, recruitment_scope,
        )
        path = "/HOR1005/JobBoard/1e0e1ed9-90e0-3f93-f7ee-8b0a223db196/jobs/12345"
        for host in ("ultipro.com", "recruiting.ultipro.com", "eu.recruiting2.ultipro.com"):
            url = f"https://{host}{path}"
            self.assertTrue(is_shared_recruiting_platform(url), host)
            self.assertTrue(is_ats_hosted_posting(url), host)
            self.assertEqual(recruitment_scope(url), ("shared_platform", ""), host)   # unvalidatable
        for host in ("fakeultipro.com", "ultipro.com.example.org"):
            url = f"https://{host}{path}"
            self.assertFalse(is_shared_recruiting_platform(url), host)
            self.assertEqual(recruitment_scope(url), ("host", host), host)


if __name__ == "__main__":
    unittest.main()
