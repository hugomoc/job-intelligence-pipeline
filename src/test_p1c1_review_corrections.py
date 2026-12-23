"""P1c-1 independent-review corrections (offline, synthetic fixtures).

Each class covers one review finding. Real entry points only: resolver,
discovery, reuse, process/batch and save boundaries over temporary databases
and mocked HTTP. No live employer, ATS, search or AI requests.
"""
from __future__ import annotations

import pytest
import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from unittest.mock import patch

import httpx

from src import database, enrich_jobs
from src.enrichment import employer_careers as careers
from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats import ATS_DISCOVERY_CACHE
from src.enrichment.ats.base import OfficialJobCandidate
from src.enrichment.job_description import extract_job_description_from_html
from src.enrichment.job_identity import normalize_company_name, validate_job_identity
from src.test_enrich_jobs_official_retry import (
    DESCRIPTION, insert_attempt, insert_raw_job, mark_ownership_verified, selected_jobs, with_temp_database,
)
from src.verified_posting_identity import (
    OwnershipEvidenceError, VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP, VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED,
    ats_company_agrees,
)

VERIFIED = resolver.OFFICIAL_FOUND_VERIFIED
MATCHED = resolver.OFFICIAL_MATCHED_UNVERIFIED
COMPANY = "Acme Analytics"
TITLE = "Senior Data Engineer"
GH = "https://job-boards.greenhouse.io/acmeanalytics/jobs/101"
GH_OTHER_TENANT = "https://job-boards.greenhouse.io/othertenant/jobs/101"
GH_ALIAS = "https://boards.greenhouse.io/acmeanalytics/jobs/101"
ICIMS_ENDEAVOR = "https://careers-endeavorair.icims.com/jobs/5774/analytics-engineer/job"
ICIMS_OTHER = "https://careers-otheremployer.icims.com/jobs/5774/analytics-engineer/job"
LONG_JD = " ".join([DESCRIPTION] * 4)


def jsonld(title=TITLE, company=COMPANY, url=None, extra_nodes=()):
    node = {"@context": "https://schema.org", "@type": "JobPosting", "title": title,
            "jobLocation": {"@type": "Place", "address": {"addressLocality": "Remote", "addressCountry": "US"}},
            "description": LONG_JD}
    if company is not None:
        node["hiringOrganization"] = {"@type": "Organization", "name": company}
    if url:
        node["url"] = url
    scripts = "".join(f"<script type='application/ld+json'>{json.dumps(n)}</script>"
                      for n in (*extra_nodes, node))
    return f"<html><head><title>{title} - {COMPANY}</title>{scripts}</head></html>"


def chain_proof(company=COMPANY, tenant_board="https://job-boards.greenhouse.io/acmeanalytics", posting=GH):
    """An A -> B chain from the generated root of ``company`` to ``tenant_board``."""
    key = normalize_company_name(company)
    root = careers.corporate_roots(company)[0]
    return {"company": key, "basis": "fetched_corporate_brand_and_published_careers_link",
            "root_source": "generated", "corporate_root": root, "corporate_url": root,
            "careers_url": tenant_board, "inventory_url": tenant_board, "posting_url": posting}


def fetched(url=GH, company=COMPANY):
    return extract_job_description_from_html(url, url, 200, jsonld(company=company))


def found(url=GH, *, source="employer", provenance=None, attestation=None, company=COMPANY):
    result = fetched(url, company)
    identity = validate_job_identity(original_title=TITLE, original_company=COMPANY,
                                     resolved_title=result.resolved_title, resolved_company=result.resolved_company,
                                     original_location="Remote", resolved_location=result.resolved_location)
    return result, identity, resolver.OfficialJobResolutionResult(
        status=VERIFIED, official_job_url=url, official_url_source=source,
        official_url_resolved_at=datetime.now(timezone.utc), official_url_confidence=identity.confidence,
        official_url_validation_reason=identity.reason, resolved_title=result.resolved_title,
        resolved_company=result.resolved_company, resolved_location=result.resolved_location,
        description_result=result, identity_validation=identity, employer_provenance=provenance,
        ownership_attestation=attestation)


def row(record_key):
    with database.get_connection() as connection:
        cursor = connection.execute("SELECT * FROM job_enrichment_attempts WHERE record_key = ?", [record_key])
        names = [c[0] for c in cursor.description]
        values = cursor.fetchone()
    return dict(zip(names, values)) if values else {}


def description(record_key):
    with database.get_connection() as connection:
        return connection.execute("SELECT description FROM raw_jobs WHERE record_key = ?",
                                  [record_key]).fetchone()[0] or ""


def loaded(record_key, **seed):
    insert_raw_job(record_key, **({"source": "glassdoor", "title": TITLE, "company_name": COMPANY,
                                   "apply_url": f"https://www.glassdoor.com/job-listing/index.htm?jl={record_key}"}
                                  | seed))
    matches = [j for j in selected_jobs() if j["record_key"] == record_key]
    return matches[0] if matches else None


def save(job, result, resolution, update=True):
    return enrich_jobs.save_enrichment_attempt(job=job, result=result, status="enriched",
                                               identity_validation=resolution.identity_validation,
                                               official_resolution=resolution,
                                               description_update=result if update else None)


# --------------------------------------------------------------------------- finding 2
class SaveTimeAttestationTests(unittest.TestCase):
    """A caller-supplied attestation string, candidate dict or label is not ownership."""

    def assert_refused(self, job, result, resolution):
        with self.assertRaises(OwnershipEvidenceError):
            save(job, result, resolution)
        self.assertNotEqual(row(job["record_key"]).get("official_url_status"), VERIFIED)

    def test_persisted_record_attestation_without_any_supporting_record(self):
        def scenario():
            job = loaded("j")
            result, _, resolution = found(attestation="persisted_record")
            self.assert_refused(job, result, resolution)
        with_temp_database(scenario)

    def test_persisted_record_reuse_with_a_forged_candidate_dictionary(self):
        def scenario():
            job = loaded("j", apply_url="https://www.glassdoor.com/partner/jobListing.htm?dest=" + quote(GH, safe=""))
            forged = {"record_key": "ghost", "source": "linkedin", "verified_posting_key": "greenhouse:101",
                      "verified_posting_key_source": VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP,
                      "verified_posting_key_trust": "trusted", "official_url_status": VERIFIED,
                      "official_job_url": GH, "official_url_source": "employer", "description": LONG_JD,
                      "official_resolved_title": TITLE, "official_resolved_company": COMPANY}
            validation = validate_job_identity(original_title=TITLE, original_company=COMPANY,
                                               resolved_title=TITLE, resolved_company=COMPANY)
            with self.assertRaises(OwnershipEvidenceError):
                enrich_jobs.reuse_verified_description(job=job, candidate=forged, validation=validation)
            self.assertNotEqual(row("j").get("official_url_status"), VERIFIED)
        with_temp_database(scenario)

    def reuse_from(self, candidate_key, **candidate_seed):
        insert_raw_job(candidate_key, source="linkedin", title=TITLE, company_name=candidate_seed.pop(
            "company_name", COMPANY), description=LONG_JD, apply_url="https://www.linkedin.com/jobs/view/9/")
        insert_attempt(candidate_key, source="linkedin", status="enriched", official_status=candidate_seed.pop(
            "official_status", VERIFIED), official_url=candidate_seed.pop("official_url", GH),
            verified_posting_key="greenhouse:101", official_resolved_title=TITLE,
            official_resolved_company=candidate_seed.pop("resolved_company", COMPANY))
        job = loaded("j", apply_url="https://www.glassdoor.com/partner/jobListing.htm?dest=" + quote(GH, safe=""))
        stored = row(candidate_key)
        # The caller presents the candidate as ownership-grade; the DB row is not.
        candidate = dict(stored, record_key=candidate_key, source="linkedin", description=LONG_JD,
                         verified_posting_key_source=VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP,
                         **candidate_seed)
        validation = validate_job_identity(original_title=TITLE, original_company=COMPANY,
                                           resolved_title=TITLE, resolved_company=COMPANY)
        with self.assertRaises(OwnershipEvidenceError):
            enrich_jobs.reuse_verified_description(job=job, candidate=candidate, validation=validation)
        self.assertNotEqual(row("j").get("official_url_status"), VERIFIED)

    @pytest.mark.grouping_off
    def test_persisted_record_referencing_a_legacy_record(self):
        with_temp_database(lambda: self.reuse_from("legacy"))

    @pytest.mark.grouping_off
    def test_persisted_record_referencing_a_matched_record(self):
        with_temp_database(lambda: self.reuse_from("matched", official_status=MATCHED))

    def test_persisted_record_referencing_a_different_employer(self):
        def scenario():
            self.reuse_from("other-employer", company_name="Other Employer", resolved_company="Other Employer")
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_persisted_record_referencing_a_different_tenant(self):
        def scenario():
            insert_raw_job("other-tenant", source="linkedin", title=TITLE, company_name=COMPANY,
                           description=LONG_JD, apply_url="https://www.linkedin.com/jobs/view/8/")
            insert_attempt("other-tenant", source="linkedin", status="enriched", official_status=VERIFIED,
                           official_url=GH_OTHER_TENANT, verified_posting_key="greenhouse:101",
                           official_resolved_title=TITLE, official_resolved_company=COMPANY)
            mark_ownership_verified("other-tenant")   # genuinely ownership-grade, but another tenant
            job = loaded("j", apply_url="https://www.glassdoor.com/partner/jobListing.htm?dest=" + quote(GH, safe=""))
            candidate = dict(row("other-tenant"), source="linkedin", description=LONG_JD)
            validation = validate_job_identity(original_title=TITLE, original_company=COMPANY,
                                               resolved_title=TITLE, resolved_company=COMPANY)
            with self.assertRaises((OwnershipEvidenceError, ValueError)):
                enrich_jobs.reuse_verified_description(job=job, candidate=candidate, validation=validation)
            self.assertNotEqual(row("j").get("official_url_status"), VERIFIED)
        with_temp_database(scenario)

    def test_chain_evidence_for_the_wrong_employer(self):
        def scenario():
            job = loaded("j")
            wrong = chain_proof(company="Other Employer")      # a real chain, but another employer's
            wrong["careers_url"] = wrong["inventory_url"] = "https://job-boards.greenhouse.io/acmeanalytics"
            result, _, resolution = found(provenance=wrong, attestation="chain")
            self.assert_refused(job, result, resolution)
        with_temp_database(scenario)

    def test_chain_evidence_for_a_different_posting(self):
        def scenario():
            job = loaded("j")
            proof = chain_proof(posting="https://job-boards.greenhouse.io/acmeanalytics/jobs/999")
            result, _, resolution = found(provenance=proof, attestation="chain")
            self.assert_refused(job, result, resolution)
        with_temp_database(scenario)

    def test_legacy_same_posting_preservation_cannot_upgrade_its_label(self):
        def scenario():
            insert_raw_job("legacy", source="linkedin", title=TITLE, company_name=COMPANY,
                           apply_url="https://www.linkedin.com/jobs/view/7/")
            insert_attempt("legacy", source="linkedin", status="enriched", official_status=VERIFIED,
                           official_url=GH, verified_posting_key="greenhouse:101", official_resolved_company=COMPANY)
            before = row("legacy")
            job = dict(before, source="linkedin", title=TITLE, company_name=COMPANY, location="Remote",
                       apply_url="https://www.linkedin.com/jobs/view/7/")
            bogus = dict(chain_proof(), root_source="search_lead")      # unqualified proof + chain label
            result, _, resolution = found(provenance=bogus, attestation="chain")
            save(job, result, resolution, update=False)
            after = row("legacy")
            self.assertEqual(after["official_url_status"], VERIFIED)          # history preserved
            self.assertEqual(after["verified_posting_key_source"], VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED)
            self.assertEqual(after["verified_posting_key_verified_at"], before["verified_posting_key_verified_at"])
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_genuine_chain_and_legitimate_persisted_reuse_still_succeed(self):
        def scenario():
            job = loaded("owner")
            from src.test_enrich_jobs_official_retry import admit_chain_to_registry
            admit_chain_to_registry(chain_proof(), COMPANY)   # P1c-2 4C: as discovery admits it
            result, _, resolution = found(provenance=chain_proof(), attestation="chain")
            save(job, result, resolution)
            self.assertEqual(row("owner")["verified_posting_key_source"], VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP)
            # A different alert for the same posting (supported URL alias) reuses it.
            insert_raw_job("alias", source="glassdoor", title=TITLE, company_name=COMPANY,
                           apply_url="https://www.glassdoor.com/partner/jobListing.htm?dest=" + quote(GH_ALIAS, safe=""))
            selected_jobs()   # real queue loader: authoritative offline reuse runs first
            reused = row("alias")
            self.assertEqual((reused["official_url_status"], reused["verified_posting_key_source"]),
                             (VERIFIED, VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP))
            self.assertEqual(reused["matched_prior_record_key"], "owner")
        with_temp_database(scenario)


# --------------------------------------------------------------------------- finding 3
class CrossTenantCollisionTests(unittest.TestCase):
    def owned(self, key, url, company=COMPANY):
        insert_raw_job(key, source="linkedin", title=TITLE, company_name=company, description=LONG_JD,
                       apply_url=f"https://www.linkedin.com/jobs/view/{key}/")
        insert_attempt(key, source="linkedin", status="enriched", official_status=VERIFIED, official_url=url,
                       verified_posting_key=enrich_jobs.verified_posting_key_from_url(url),
                       official_resolved_title=TITLE, official_resolved_company=company)
        # P1c-2 (approved policy 4): transferable only with a current registry link.
        from src.test_enrich_jobs_official_retry import link_owner_to_registry
        link_owner_to_registry(key, company, url, url)

    def assert_no_reuse(self, owned_url, alert_url):
        def scenario():
            self.owned("owner", owned_url)
            self.assertEqual(enrich_jobs.verified_posting_key_from_url(owned_url),
                             enrich_jobs.verified_posting_key_from_url(alert_url))   # same stored key format
            insert_raw_job("collision", source="glassdoor", title=TITLE, company_name=COMPANY,
                           apply_url="https://www.glassdoor.com/partner/jobListing.htm?dest=" + quote(alert_url, safe=""))
            try:
                selected_jobs()
            except ValueError:
                pass
            self.assertNotEqual(row("collision").get("official_url_status"), VERIFIED)
            self.assertEqual(description("collision"), "")
        with_temp_database(scenario)

    def test_identical_icims_ids_on_different_hosts_do_not_share_reuse(self):
        self.assert_no_reuse(ICIMS_ENDEAVOR, ICIMS_OTHER)

    def test_identical_greenhouse_ids_on_different_tenants_do_not_share_reuse(self):
        self.assert_no_reuse(GH, GH_OTHER_TENANT)

    @pytest.mark.grouping_off
    def test_same_posting_alias_still_reuses(self):
        def scenario():
            self.owned("owner", GH)
            insert_raw_job("alias", source="glassdoor", title=TITLE, company_name=COMPANY,
                           apply_url="https://www.glassdoor.com/partner/jobListing.htm?dest=" + quote(GH_ALIAS, safe=""))
            selected_jobs()
            self.assertEqual(row("alias")["official_url_status"], VERIFIED)
        with_temp_database(scenario)

    def test_preserved_verification_cannot_accept_a_fetched_posting_on_another_tenant(self):
        def scenario():
            insert_raw_job("legacy", source="linkedin", title=TITLE, company_name=COMPANY,
                           apply_url="https://www.linkedin.com/jobs/view/7/")
            insert_attempt("legacy", source="linkedin", status="enriched", official_status=VERIFIED,
                           official_url=ICIMS_ENDEAVOR, verified_posting_key="icims:5774",
                           official_resolved_company=COMPANY)
            job = dict(row("legacy"), source="linkedin", title=TITLE, company_name=COMPANY, location="Remote",
                       apply_url="https://www.linkedin.com/jobs/view/7/")
            result, _, resolution = found(ICIMS_ENDEAVOR, source="icims")
            other = replace(result, final_url=ICIMS_OTHER, requested_url=ICIMS_OTHER)
            with self.assertRaises(ValueError):
                save(job, other, replace(resolution, description_result=other), update=False)
        with_temp_database(scenario)

    def test_exact_original_key_on_another_tenant_is_not_same_posting_proof(self):
        job = {"source": "greenhouse", "apply_url": ICIMS_ENDEAVOR}
        result = replace(fetched(ICIMS_OTHER), final_url=ICIMS_OTHER)
        proof = enrich_jobs.trusted_identity_proof(job, result)
        self.assertFalse(proof["trusted_original_posting_key"]
                         and proof["trusted_original_posting_key"] == proof["resolved_posting_key"])
        same = enrich_jobs.trusted_identity_proof({"source": "greenhouse", "apply_url": GH_ALIAS},
                                                  replace(fetched(GH), final_url=GH))
        self.assertEqual(same["trusted_original_posting_key"], same["resolved_posting_key"])   # alias kept


# --------------------------------------------------------------------------- finding 4
# A public Lensa posting path: protected campaign and tracker paths are never retrieved.
LENSA = "https://lensa.com/job-v1/acme-analytics/remote/senior-data-engineer/p1c1-redirect"
EMBED = "https://www.linkedin.com/jobs/view/externalApply/77?url=" + quote(GH, safe="")


def no_company_page():
    # The page names the employer only in <title> (not qualified evidence).
    return jsonld(company=None)


class SourcePathCompanyRuleTests(unittest.TestCase):
    def run_source(self, source, apply_url, page, *, company=COMPANY, redirects=None):
        def handler(request):
            url = str(request.url)
            if redirects and url in redirects:
                return httpx.Response(302, headers={"location": redirects[url]}, request=request)
            if url == GH:
                return httpx.Response(200, text=page, headers={"content-type": "text/html"}, request=request)
            return httpx.Response(404, request=request)
        insert_raw_job("src", source=source, title=TITLE, company_name=company, apply_url=apply_url)
        jobs = [j for j in selected_jobs() if j["record_key"] == "src"]
        careers.CAREERS_CACHE.clear()
        ATS_DISCOVERY_CACHE.clear()
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client, \
                patch.object(resolver, "search_candidates", return_value=[]), \
                patch.object(resolver, "discover_ats_candidates", return_value=[]), \
                patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
            return enrich_jobs.process_enrichment_batch(jobs, client)

    CASES = {
        "direct ATS source": ("greenhouse", GH, None),
        "embedded ATS destination": ("linkedin", EMBED, {EMBED: GH}),
        "aggregator redirect": ("lensa", LENSA, {LENSA: GH}),
    }

    def assert_rejected(self, page, company=COMPANY):
        for label, (source, url, redirects) in self.CASES.items():
            def scenario():
                self.run_source(source, url, page, company=company, redirects=redirects)
                self.assertEqual(description("src"), "", label)
                self.assertNotIn(row("src").get("official_url_status"), {VERIFIED, MATCHED}, label)
            with_temp_database(scenario)

    def test_missing_ats_company_rejects_source_descriptions(self):
        self.assert_rejected(no_company_page())

    def test_alert_company_copied_nowhere_cannot_substitute(self):
        # Only the alert supplies "Acme Analytics"; the posting's title text is not evidence.
        self.assert_rejected(jsonld(company=None))

    def test_vatica_vs_vida_rejected_on_source_paths(self):
        self.assert_rejected(jsonld(company="Vida Health"), company="Vatica Health")

    def test_exact_ats_company_keeps_source_descriptions_unverified(self):
        for label, (source, url, redirects) in self.CASES.items():
            def scenario():
                self.run_source(source, url, jsonld(), redirects=redirects)
                self.assertGreaterEqual(len(description("src").split()), 80, label)
                self.assertNotEqual(row("src").get("official_url_status"), VERIFIED, label)
            with_temp_database(scenario)

    def known_candidate(self, page):
        insert_raw_job("src", source="lensa", title=TITLE, company_name=COMPANY, apply_url=LENSA)
        job = [j for j in selected_jobs() if j["record_key"] == "src"][0]
        job.update(known_official_candidate_status="single_candidate_needs_verification",
                   known_official_candidate_key="greenhouse:101", known_official_candidate_record_key="x",
                   known_official_candidate_source="linkedin")
        def handler(request):
            if str(request.url) == LENSA:
                return httpx.Response(302, headers={"location": GH}, request=request)
            if str(request.url) == GH:
                return httpx.Response(200, text=page, headers={"content-type": "text/html"}, request=request)
            return httpx.Response(404, request=request)
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client, \
                patch.object(resolver, "search_candidates", return_value=[]), \
                patch.object(resolver, "discover_ats_candidates", return_value=[]):
            enrich_jobs.process_enrichment_batch([job], client)

    def test_known_candidate_source_redirect_with_exact_company_is_matched_only(self):
        def scenario():
            self.known_candidate(jsonld())
            self.assertGreaterEqual(len(description("src").split()), 80)   # path exercised end to end
            self.assertEqual(row("src")["official_url_status"], MATCHED)
        with_temp_database(scenario)

    def test_known_candidate_source_redirect_without_company_is_not_staged(self):
        def scenario():
            self.known_candidate(no_company_page())
            self.assertEqual(description("src"), "")
            self.assertNotIn(row("src").get("official_url_status"), {VERIFIED, MATCHED})
        with_temp_database(scenario)

    def test_guessed_tenant_without_company_saves_no_description(self):
        def scenario():
            insert_raw_job("src", source="linkedin", title=TITLE, company_name=COMPANY,
                           apply_url="https://www.linkedin.com/jobs/view/5/")
            jobs = [j for j in selected_jobs() if j["record_key"] == "src"]
            api = "https://boards-api.greenhouse.io/v1/boards/acmeanalytics/jobs?content=true"
            routes = {api: {"jobs": [{"id": 101, "title": TITLE, "absolute_url": GH}]}, GH: no_company_page()}
            def handler(request):
                body = routes.get(str(request.url))
                if body is None:
                    return httpx.Response(404, request=request)
                return (httpx.Response(200, json=body, request=request) if isinstance(body, dict)
                        else httpx.Response(200, text=body, headers={"content-type": "text/html"}, request=request))
            careers.CAREERS_CACHE.clear(); ATS_DISCOVERY_CACHE.clear()
            with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client, \
                    patch.object(resolver, "search_candidates", return_value=[]), \
                    patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
                enrich_jobs.process_enrichment_batch(jobs, client)
            self.assertEqual(description("src"), "")
        with_temp_database(scenario)

    def test_save_boundary_refuses_an_unverified_ats_description_without_company(self):
        def scenario():
            job = loaded("j")
            result = extract_job_description_from_html(GH, GH, 200, no_company_page())
            with self.assertRaises(ValueError):
                enrich_jobs.save_enrichment_attempt(job=job, result=result, status="enriched",
                                                    description_update=result)
            self.assertEqual(description("j"), "")
        with_temp_database(scenario)


# --------------------------------------------------------------------------- finding 5
def remix(company, path="/acmeanalytics/jobs/101"):
    context = {"state": {"loaderData": {"routes/$url_token_.jobs_.$job_post_id": {"jobPost": {
        "public_url": "https://job-boards.greenhouse.io" + path, "title": TITLE, "company_name": company}}}}}
    return f"<script>window.__remixContext = {json.dumps(context)};</script>"


class CompanyEvidenceConsistencyTests(unittest.TestCase):
    def test_conflicting_jsonld_and_greenhouse_posting_data(self):
        html = jsonld().replace("</head>", remix("Other Employer") + "</head>")
        result = extract_job_description_from_html(GH, GH, 200, html)
        self.assertFalse(ats_company_agrees(COMPANY, result))

    def test_consistent_jsonld_and_greenhouse_posting_data(self):
        html = jsonld().replace("</head>", remix(COMPANY) + "</head>")
        self.assertTrue(ats_company_agrees(COMPANY, extract_job_description_from_html(GH, GH, 200, html)))

    def test_unrelated_jobposting_node_cannot_supply_the_company(self):
        unrelated = {"@context": "https://schema.org", "@type": "JobPosting", "title": TITLE,
                     "url": "https://job-boards.greenhouse.io/acmeanalytics/jobs/555",
                     "hiringOrganization": {"@type": "Organization", "name": "Other Employer"},
                     "description": LONG_JD}
        # Unbound ambiguity: two JobPosting nodes disagree and neither is bound to this URL.
        ambiguous = jsonld(extra_nodes=[unrelated])
        self.assertFalse(ats_company_agrees(COMPANY, extract_job_description_from_html(GH, GH, 200, ambiguous)))
        # The node bound to the fetched posting is the evidence, not the related-job node.
        bound = jsonld(url=GH, extra_nodes=[unrelated])
        self.assertTrue(ats_company_agrees(COMPANY, extract_job_description_from_html(GH, GH, 200, bound)))

    def test_greenhouse_api_company_conflicting_with_page_company_is_rejected(self):
        api = "https://boards-api.greenhouse.io/v1/boards/acmeanalytics/jobs/101"
        page = jsonld(company="Other Employer").replace(LONG_JD, "Short")   # incomplete page -> API fallback
        detail = {"id": 101, "title": TITLE, "content": "&lt;p&gt;" + LONG_JD + "&lt;/p&gt;",
                  "location": {"name": "Remote"}, "company_name": COMPANY}
        def handler(request):
            if str(request.url) == GH:
                return httpx.Response(200, text=page, headers={"content-type": "text/html"}, request=request)
            if str(request.url) == api:
                return httpx.Response(200, json=detail, request=request)
            return httpx.Response(404, request=request)
        job = {"record_key": "j", "source": "linkedin", "title": TITLE, "company_name": COMPANY,
               "location": "Remote", "apply_url": "https://www.linkedin.com/jobs/view/1/"}
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client, \
                patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
            out = resolver.resolve_from_candidates(job, client, [OfficialJobCandidate(GH, TITLE, "greenhouse")],
                                                   "search")
        self.assertNotIn(out.status, {VERIFIED, MATCHED})


# --------------------------------------------------------------------------- finding 6
HZ_LEAD = "https://interviewos.ai/companies/horizon-hobby"
HZ_LINK = HZ_LEAD + "/r/67783208-7165-485c-8c36-5331c0ae40ac"
HZ_BOARD = "https://recruiting.ultipro.com/HOR1005/JobBoard/1e0e1ed9-90e0-3f93-f7ee-8b0a223db196"
# A tenant-path posting form that the generic employer-host rules would accept.
HZ_POST = HZ_BOARD + "/jobs/12345"
HZ_OTHER_TENANT_POST = "https://recruiting.ultipro.com/OTH2000/JobBoard/aaaaaaaa-90e0-3f93-f7ee-8b0a223db196/jobs/12345"
HZ_ROOT = "https://horizonhobby.com/"


def resolver_attested(proof, url):
    from src.verified_posting_identity import employer_ownership_attested
    return employer_ownership_attested(proof, url)


class SharedPlatformAndTenantExpansionTests(unittest.TestCase):
    def setUp(self):
        careers.CAREERS_CACHE.clear()
        ATS_DISCOVERY_CACHE.clear()

    def resolve(self, pages, job, *, redirects=None, organic=(), search_urls=()):
        def handler(request):
            url = str(request.url)
            if redirects and url in redirects:
                return httpx.Response(302, headers={"location": redirects[url]}, request=request)
            body = pages.get(url)
            if body is None:
                return httpx.Response(404, request=request)
            return (httpx.Response(200, json=body, request=request) if isinstance(body, dict)
                    else httpx.Response(200, text=body, headers={"content-type": "text/html"}, request=request))

        def fake_search(current, _client, provider=None):
            current["public_search_trace"] = {"organic_results": [{"url": u} for u in organic]}
            return [OfficialJobCandidate(u, current["title"], resolver.ats_type_for_url(u) or "search")
                    for u in search_urls]
        with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client, \
                patch.object(resolver, "search_candidates", side_effect=fake_search), \
                patch.object(resolver, "discover_ats_candidates", return_value=[]), \
                patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
            return resolver.resolve_official_job(job, client)

    def horizon(self, lead, posting, *, organic=()):
        """Horizon-shaped chain: lead -> published careers redirect -> branded UltiPro board."""
        careers.CAREERS_CACHE.clear()
        org = {"@type": "Organization", "name": "Horizon Hobby", "url": lead}
        pages = {lead: f"<script type='application/ld+json'>{json.dumps(org)}</script><a href='{HZ_LINK}'>Careers</a>",
                 # Branded inventory: the existing relationship check passes on the title.
                 HZ_BOARD: f"<title>Horizon Hobby Careers</title><a href='{posting}'>Data Engineer</a>",
                 posting: jsonld(title="Data Engineer", company="Horizon Hobby")}
        job = {"record_key": "hz", "source": "linkedin", "title": "Data Engineer", "company_name": "Horizon Hobby",
               "location": "Remote", "apply_url": "https://www.linkedin.com/jobs/view/4494684293/"}
        result = self.resolve(pages, job, redirects={HZ_LINK: HZ_BOARD}, organic=organic)
        events = [e.get("reason") for e in job["employer_discovery_trace"]]
        self.assertIn("corporate_brand_confirmed", events)
        self.assertNotIn("careers_employer_relationship_unconfirmed", events)   # branding was sufficient
        # The posting was reached (rejected at discovery or at validation): the path was exercised.
        reached = [t.get("url") for t in job.get("candidate_validation_trace", [])] + [
            e.get("url") for e in job["employer_discovery_trace"] if e.get("reason") == "ats_tenant_ownership_not_attested"]
        self.assertIn(posting, reached)
        return result, job

    def test_branded_shared_platform_reached_from_search_profile_is_not_ownership(self):
        result, job = self.horizon(HZ_LEAD, HZ_POST, organic=[HZ_LEAD])
        self.assertNotEqual(result.status, VERIFIED)
        self.assertIsNone(result.official_job_url)
        self.assertIsNone(result.ownership_attestation)

    def test_shared_platform_scope_is_unvalidatable_even_from_an_independent_root(self):
        result, _ = self.horizon(HZ_ROOT, HZ_POST)
        self.assertNotEqual(result.status, VERIFIED)
        self.assertIsNone(result.official_job_url)
        self.assertIsNone(result.ownership_attestation)

    def test_shared_platform_chain_cannot_cover_another_tenant_on_the_same_host(self):
        result, _ = self.horizon(HZ_ROOT, HZ_OTHER_TENANT_POST)
        self.assertNotEqual(result.status, VERIFIED)
        self.assertIsNone(result.official_job_url)

    def test_shared_platform_classification_uses_hostname_boundaries(self):
        from src.verified_posting_identity import is_ats_hosted_posting, recruitment_scope
        self.assertTrue(is_ats_hosted_posting(HZ_POST))
        for lookalike in ("https://ultipro.com.example.org/HOR1005/jobs/1",
                          "https://notultipro.com/HOR1005/jobs/1"):
            self.assertFalse(is_ats_hosted_posting(lookalike), lookalike)
            self.assertEqual(recruitment_scope(lookalike)[0], "host")

    def test_cached_tenant_proof_cannot_expand_through_an_inventory_link_to_another_tenant(self):
        root = careers.corporate_roots(COMPANY)[0]
        board_a, board_b = "https://job-boards.greenhouse.io/acmeanalytics", "https://job-boards.greenhouse.io/acmeother"
        org = {"@type": "Organization", "name": COMPANY, "url": root}
        pages = {root: f"<script type='application/ld+json'>{json.dumps(org)}</script><a href='{board_a}'>Careers</a>",
                 board_a: f"<title>Jobs</title><a href='{board_b}'>View all jobs</a>",
                 "https://boards-api.greenhouse.io/v1/boards/acmeanalytics/jobs?content=true": {"jobs": []},
                 # Board B is branded, so the relationship check alone would admit it.
                 board_b: f"<title>{COMPANY} Careers</title>",
                 "https://boards-api.greenhouse.io/v1/boards/acmeother/jobs?content=true":
                     {"jobs": [{"id": 9, "title": TITLE, "absolute_url": board_b + "/jobs/9"}]},
                 board_b + "/jobs/9": jsonld()}
        job = {"record_key": "x", "source": "linkedin", "title": TITLE, "company_name": COMPANY,
               "location": "Remote", "apply_url": "https://www.linkedin.com/jobs/view/1/"}
        result = self.resolve(pages, job)
        visited = [e.get("url") for e in job["employer_discovery_trace"]]
        self.assertIn(board_b, visited)                       # the expansion path was exercised
        self.assertNotEqual(result.status, VERIFIED)
        self.assertIsNone(result.official_job_url)
        self.assertFalse(any(t.get("official_url_source") == "employer"
                             for t in job.get("candidate_validation_trace", [])))
        for proof in (p for _, p in careers.CAREERS_CACHE.values()):
            self.assertFalse(resolver_attested(proof, board_b + "/jobs/9"))

    def test_published_careers_redirect_to_the_tenant_still_verifies(self):
        root = careers.corporate_roots(COMPANY)[0]
        published = root + "careers"
        board = "https://job-boards.greenhouse.io/acmeanalytics"
        org = {"@type": "Organization", "name": COMPANY, "url": root}
        pages = {root: f"<script type='application/ld+json'>{json.dumps(org)}</script><a href='{published}'>Careers</a>",
                 board: f"<title>{COMPANY} Jobs</title>",
                 "https://boards-api.greenhouse.io/v1/boards/acmeanalytics/jobs?content=true":
                     {"jobs": [{"id": 101, "title": TITLE, "absolute_url": GH}]},
                 GH: jsonld()}
        job = {"record_key": "y", "source": "linkedin", "title": TITLE, "company_name": COMPANY,
               "location": "Remote", "apply_url": "https://www.linkedin.com/jobs/view/1/"}
        result = self.resolve(pages, job, redirects={published: board})
        self.assertEqual(result.status, VERIFIED, result.official_url_validation_reason)
        self.assertEqual(result.ownership_attestation, "chain")
        self.assertEqual(result.official_job_url, GH)


# --------------------------------------------------------------------------- finding 7 (continuity)
class MatchedContinuityTests(unittest.TestCase):
    def seed_matched(self):
        old = datetime.now(timezone.utc) - timedelta(days=30)
        insert_raw_job("m", source="glassdoor", title=TITLE, company_name=COMPANY, description=LONG_JD,
                       apply_url="https://www.glassdoor.com/job-listing/index.htm?jl=m")
        insert_attempt("m", source="glassdoor", status="enriched", official_status=MATCHED,
                       official_resolved_at=old, attempted_at=old)
        with database.get_connection() as connection:
            connection.execute("UPDATE job_enrichment_attempts SET final_url = ?, identity_confidence = 1.0, "
                               "official_url_source = 'greenhouse', description_source = ? WHERE record_key = 'm'",
                               [GH, enrich_jobs.DESCRIPTION_SOURCE_MATCHED_UNVERIFIED])
        return [j for j in selected_jobs() if j["record_key"] == "m"][0]

    def test_transient_unsuccessful_ownership_retry_keeps_the_matched_posting(self):
        def scenario():
            job = self.seed_matched()
            deferred = resolver.OfficialJobResolutionResult(
                status=resolver.OFFICIAL_SEARCH_DEFERRED, official_job_url=None, official_url_source="search",
                official_url_resolved_at=datetime.now(timezone.utc), official_url_confidence=None,
                official_url_validation_reason="search circuit open", resolved_title=None,
                resolved_company=None, resolved_location=None)
            blocked = extract_job_description_from_html(job["apply_url"], job["apply_url"], 403, "blocked")
            enrich_jobs.save_enrichment_attempt(job=job, result=replace(blocked, status="blocked"),
                                                status="blocked", official_resolution=deferred)
            after = row("m")
            self.assertEqual(after["official_url_status"], MATCHED)
            self.assertEqual(description("m"), LONG_JD)
            self.assertTrue(enrich_jobs.is_complete_matched_job(dict(after, description=LONG_JD,
                                                                     raw_description_word_count=len(LONG_JD.split()),
                                                                     description_quality_signals=True)))
            from src.ui.job_links import select_job_open_target
            view = dict(after, resolved_candidate_url=after["final_url"], enrichment_status=after["status"],
                        source="glassdoor", apply_url=job["apply_url"])
            self.assertEqual(select_job_open_target(view).label, "Open matched posting (not verified)")
            # Cooldown restarts from this attempt: no immediate ownership retry loop.
            resolved = enrich_jobs.as_utc_datetime(after["official_url_resolved_at"])
            self.assertGreater(resolved, datetime.now(timezone.utc) - timedelta(minutes=5))
        with_temp_database(scenario)

    def test_credible_invalidation_of_the_same_posting_is_not_preserved(self):
        def scenario():
            job = self.seed_matched()
            fetched_again = extract_job_description_from_html(GH, GH, 200, jsonld(company="Other Employer"))
            not_found = resolver.OfficialJobResolutionResult(
                status=resolver.OFFICIAL_NOT_FOUND, official_job_url=None, official_url_source="search",
                official_url_resolved_at=datetime.now(timezone.utc), official_url_confidence=None,
                official_url_validation_reason="company mismatch", resolved_title=None,
                resolved_company=None, resolved_location=None)
            enrich_jobs.save_enrichment_attempt(job=job, result=fetched_again, status="resolution_rejected",
                                                official_resolution=not_found)
            self.assertNotEqual(row("m")["official_url_status"], MATCHED)
        with_temp_database(scenario)

    def test_matched_posting_activity_is_not_promoted_policy_stop(self):
        # Policy stop (review item 7): actionability's trusted_key is at once the
        # employer-verification predicate, the activity-check gate, the cache key
        # and the fetch target. A matched row therefore gets no activity check and
        # no ACTIVE status until a policy decision; it is not ownership-promoted.
        def scenario():
            from src import actionability
            job = self.seed_matched()
            job.update(fit_score=95, recommendation_bucket="strong", actionability_status="ACTIVE",
                       actionability_checked_at=datetime.now(timezone.utc),
                       actionability_posting_key="greenhouse:101", resolved_candidate_url=GH)
            self.assertFalse(actionability.trusted_key(job))
            self.assertFalse(actionability.activity_check_due(job))
            self.assertNotEqual(actionability.effective_status(job), "ACTIVE")
        with_temp_database(scenario)


if __name__ == "__main__":
    unittest.main()
