"""Independent review probes. Synthetic fixtures and disposable DBs only."""
import pytest
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import patch
import httpx
from src import enrich_jobs
from src.enrichment import official_job_resolver as resolver
from src.enrichment.job_description import extract_job_description_from_html
from src.test_enrich_jobs_official_retry import (
    insert_raw_job, insert_attempt, with_temp_database, mark_ownership_verified, link_owner_to_registry)
from src.test_p1c1_review_corrections import (
    COMPANY, TITLE, GH, GH_OTHER_TENANT, GH_ALIAS, ICIMS_ENDEAVOR, ICIMS_OTHER,
    LONG_JD, VERIFIED, found, jsonld, row, description, loaded)
from src.verified_posting_identity import (
    VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED,
    VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP,
    verified_posting_key_from_url, same_specific_posting)

def assert_no_verified(key):
    assert row(key).get("official_url_status") != VERIFIED
    assert row(key).get("verified_posting_key_source") != VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP

def test_same_record_preservation_requires_actual_stored_verification():
    # A stale or fabricated job dict must not create a first verification
    # through the exception reserved for preserving a persisted legacy row.
    def scenario():
        job = loaded("unverified")
        assert_no_verified("unverified")
        job.update(official_url_status=VERIFIED, official_job_url=GH,
                   official_url_source="greenhouse", verified_posting_key="greenhouse:101",
                   verified_posting_key_trust="trusted",
                   verified_posting_key_source=VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED,
                   official_resolved_company=COMPANY,
                   verified_posting_key_verified_at=datetime.now(timezone.utc))
        result, validation, resolution = found(source="greenhouse")
        try:
            enrich_jobs.save_enrichment_attempt(job, result, status="enriched",
                identity_validation=validation, official_resolution=resolution, description_update=result)
        except ValueError:
            pass
        assert_no_verified("unverified")
        assert description("unverified") == ""
    with_temp_database(scenario)

@pytest.mark.grouping_off
def test_valid_verification_cannot_authorize_different_staged_ats_description():
    # An actual previously owned row can authorize that posting only. The
    # separate pending description must not inherit that proof by batch status.
    def scenario():
        insert_raw_job("owner", source="linkedin", company_name=COMPANY, title=TITLE,
                       description=LONG_JD, apply_url="https://www.linkedin.com/jobs/view/123/")
        insert_attempt("owner", source="linkedin", status="enriched", official_status=VERIFIED,
                       official_url=GH, verified_posting_key="greenhouse:101",
                       official_resolved_title=TITLE, official_resolved_company=COMPANY)
        mark_ownership_verified("owner")
        job = loaded("victim")
        result, validation, resolution = found(source="greenhouse",
                                              attestation="persisted_record")
        resolution = replace(resolution, ownership_record_key="owner")
        bad = extract_job_description_from_html(GH_OTHER_TENANT, GH_OTHER_TENANT, 200,
                                                jsonld(company="Different Employer"))
        bad = replace(bad, description=bad.description + " INDEPENDENT-REVIEW-OTHER-TENANT")
        try:
            enrich_jobs.save_enrichment_attempt(job, result, status="enriched",
                identity_validation=validation, official_resolution=resolution,
                description_update=bad, description_update_trusted=True)
        except ValueError:
            pass
        assert "INDEPENDENT-REVIEW-OTHER-TENANT" not in description("victim")
    with_temp_database(scenario)

def refresh_case(target, same):
    def scenario():
        insert_raw_job("refresh", source="linkedin", title=TITLE, company_name=COMPANY,
                       apply_url="https://www.linkedin.com/jobs/view/111/")
        insert_attempt("refresh", source="linkedin", status="enriched", official_status=VERIFIED,
                       official_url=ICIMS_ENDEAVOR, verified_posting_key="icims:5774",
                       official_resolved_title=TITLE, official_resolved_company=COMPANY)
        mark_ownership_verified("refresh")
        job = dict(row("refresh"), source="linkedin", title=TITLE, company_name=COMPANY,
                   location="Remote", apply_url="https://www.linkedin.com/jobs/view/111/",
                   description="", current_word_count=0)
        requests = []
        def handle(request):
            requests.append(str(request.url))
            if str(request.url) == ICIMS_ENDEAVOR and target != ICIMS_ENDEAVOR:
                return httpx.Response(302, headers={"location": target}, request=request)
            if str(request.url) == target:
                return httpx.Response(200, text=jsonld(url=target),
                    headers={"content-type":"text/html"}, request=request)
            return httpx.Response(404, request=request)
        with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client, \
                patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
            report = enrich_jobs.fetch_verified_official_description(job, client, persist=True)
        assert target in requests
        if same:
            assert report.updated
            assert len(description("refresh").split()) >= 80
        else:
            assert not report.updated
            assert description("refresh") == ""
    with_temp_database(scenario)

def test_immediate_verified_refresh_does_not_write_cross_tenant_redirect():
    assert verified_posting_key_from_url(ICIMS_ENDEAVOR) == verified_posting_key_from_url(ICIMS_OTHER)
    assert not same_specific_posting(ICIMS_ENDEAVOR, ICIMS_OTHER)
    refresh_case(ICIMS_OTHER, False)

def test_immediate_verified_refresh_accepts_same_posting():
    refresh_case(ICIMS_ENDEAVOR, True)

def test_scope_alias_and_collision():
    assert same_specific_posting(GH, GH_ALIAS)
    assert not same_specific_posting(GH, GH_OTHER_TENANT)

def test_missing_company_cannot_be_supplied_by_a_different_posting_node():
    # No company on the target JobPosting; exact alert name on another posting.
    # Unlike a conflicting-name fixture, both names won't be present to disagree.
    def scenario():
        target = GH
        other = {"@context":"https://schema.org","@type":"JobPosting",
                 "url":GH_OTHER_TENANT, "title":TITLE, "description":LONG_JD,
                 "hiringOrganization":{"@type":"Organization","name":COMPANY}}
        page = jsonld(company=None, url=target, extra_nodes=[other])
        job = loaded("node", source="greenhouse", apply_url=target)
        def handle(request):
            if str(request.url) == target:
                return httpx.Response(200, text=page, headers={"content-type":"text/html"}, request=request)
            return httpx.Response(404, request=request)
        with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client, \
                patch.object(resolver, "search_candidates", return_value=[]), \
                patch.object(resolver, "discover_ats_candidates", return_value=[]), \
                patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
            enrich_jobs.process_enrichment_batch([job], client)
        assert description("node") == ""
        assert_no_verified("node")
    with_temp_database(scenario)

def test_real_legacy_same_posting_can_be_preserved_without_upgrading():
    def scenario():
        insert_raw_job("legacy", source="linkedin", title=TITLE, company_name=COMPANY,
                       apply_url="https://www.linkedin.com/jobs/view/456/")
        insert_attempt("legacy", source="linkedin", status="enriched", official_status=VERIFIED,
                       official_url=GH, verified_posting_key="greenhouse:101",
                       official_resolved_title=TITLE, official_resolved_company=COMPANY)
        before = row("legacy")
        job = dict(before, source="linkedin", title=TITLE, company_name=COMPANY,
                   location="Remote", apply_url="https://www.linkedin.com/jobs/view/456/")
        result, validation, resolution = found(source="greenhouse")
        enrich_jobs.save_enrichment_attempt(job, result, status="enriched",
             identity_validation=validation, official_resolution=resolution,
             description_update=result)
        after = row("legacy")
        assert after["official_url_status"] == VERIFIED
        assert after["verified_posting_key_source"] == before["verified_posting_key_source"]
        assert after["verified_posting_key_verified_at"] == before["verified_posting_key_verified_at"]
    with_temp_database(scenario)

@pytest.mark.grouping_off
def test_owned_same_posting_staged_description_can_be_saved():
    def scenario():
        insert_raw_job("owner", source="linkedin", company_name=COMPANY, title=TITLE,
                       description=LONG_JD, apply_url="https://www.linkedin.com/jobs/view/123/")
        insert_attempt("owner", source="linkedin", status="enriched", official_status=VERIFIED,
                       official_url=GH, verified_posting_key="greenhouse:101",
                       official_resolved_title=TITLE, official_resolved_company=COMPANY)
        link_owner_to_registry("owner", COMPANY, GH.rsplit("/jobs/", 1)[0], GH)
        job = loaded("victim")
        result, validation, resolution = found(source="greenhouse", attestation="persisted_record")
        resolution = replace(resolution, ownership_record_key="owner")
        enrich_jobs.save_enrichment_attempt(job, result, status="enriched",
             identity_validation=validation, official_resolution=resolution,
             description_update=result, description_update_trusted=True)
        assert description("victim") == result.description
        assert row("victim")["official_url_status"] == VERIFIED
    with_temp_database(scenario)
