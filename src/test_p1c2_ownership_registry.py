"""P1c-2: persistent employer ownership registry and evidence recovery.

Covers deferred behaviors D2 (admission), D3 (authority without refetch),
D4 (expiry, revalidation, invalidation), D5 (independently established
aliases), save-time re-reads, alternative organization evidence negatives,
history preservation and request counts. Synthetic fixtures, disposable
databases, mocked HTTP and an injected clock only.
"""
from __future__ import annotations

import pytest
import json
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx

from src import database, employer_ownership_registry as registry, enrich_jobs
from src.enrichment import employer_careers as careers
from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats import ATS_DISCOVERY_CACHE
from src.enrichment.ats.base import OfficialJobCandidate
from src.enrichment.job_description import extract_job_description_from_html
from src.test_enrich_jobs_official_retry import insert_attempt, insert_raw_job, with_temp_database
from src.test_p1c1_review_corrections import (
    COMPANY, GH, GH_OTHER_TENANT, LONG_JD, MATCHED, TITLE, VERIFIED, description, jsonld, loaded, row,
)
from src.verified_posting_identity import (
    OwnershipEvidenceError, REGISTRY_BASIS, VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP,
)

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
ROOT = careers.corporate_roots(COMPANY)[0]                     # https://acmeanalytics.com/
BOARD = "https://job-boards.greenhouse.io/acmeanalytics"
OTHER_BOARD = "https://job-boards.greenhouse.io/othertenant"
API = "https://boards-api.greenhouse.io/v1/boards/acmeanalytics/jobs?content=true"
OTHER_API = "https://boards-api.greenhouse.io/v1/boards/othertenant/jobs?content=true"


def org_html(name=COMPANY, url=ROOT, careers_link=BOARD, **extra):
    org = {"@type": "Organization", "name": name, "url": url, **extra}
    link = f"<a href='{careers_link}'>Careers</a>" if careers_link else ""
    return f"<script type='application/ld+json'>{json.dumps(org)}</script>{link}"


def site(**overrides):
    pages = {ROOT: org_html(), BOARD: f"<title>{COMPANY} Jobs</title>",
             API: {"jobs": [{"id": 101, "title": TITLE, "absolute_url": GH}]}, GH: jsonld()}
    pages.update(overrides)
    return pages


class Clock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


class RegistryCase(unittest.TestCase):
    def setUp(self):
        careers.CAREERS_CACHE.clear()
        ATS_DISCOVERY_CACHE.clear()
        self.clock = Clock()
        patcher = patch.object(registry, "now_utc", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_batch(self, key, pages, *, company=COMPANY, title=TITLE, search=(), guessed=(), redirects=None,
                  clear_cache=True):
        """End to end: batch -> process -> resolver -> discovery -> save. Returns requested URLs."""
        requests = []

        def handle(request):
            url = str(request.url)
            requests.append(url)
            if redirects and url in redirects:
                return httpx.Response(302, headers={"location": redirects[url]}, request=request)
            body = pages.get(url)
            if isinstance(body, httpx.Response):
                return body
            if body is None:
                return httpx.Response(404, request=request)
            return (httpx.Response(200, json=body, request=request) if isinstance(body, dict)
                    else httpx.Response(200, text=body, headers={"content-type": "text/html"}, request=request))
        job = loaded(key, source="linkedin", company_name=company, title=title,
                     apply_url=f"https://www.linkedin.com/jobs/view/{key}/")
        if clear_cache:
            careers.CAREERS_CACHE.clear()
        def fake_search(current, _client, provider=None):
            current["public_search_trace"] = {"organic_results": []}
            return [OfficialJobCandidate(u, title, resolver.ats_type_for_url(u) or "search") for u in search]
        with httpx.Client(transport=httpx.MockTransport(handle), follow_redirects=True) as client, \
                patch.object(resolver, "search_candidates", side_effect=fake_search), \
                patch.object(resolver, "discover_ats_candidates",
                             return_value=[OfficialJobCandidate(u, title, "greenhouse") for u in guessed]), \
                patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
            enrich_jobs.process_enrichment_batch([job], client)
        self.last_job = job
        return requests

    def entries(self):
        with database.get_connection() as connection:
            if not registry._tables_present(connection):
                return []
            return registry._rows(connection, f"SELECT * FROM {registry.TABLE} ORDER BY relationship_kind", [])

    def aliases(self):
        with database.get_connection() as connection:
            if not registry._tables_present(connection):
                return []
            return registry._rows(connection, f"SELECT * FROM {registry.ALIAS_TABLE}", [])

    def recruitment(self):
        return [e for e in self.entries() if e["relationship_kind"] == registry.KIND_RECRUITMENT]

    def admit_genuine(self, key="seed"):
        requests = self.run_batch(key, site())
        self.assertEqual(row(key)["official_url_status"], VERIFIED)
        self.assertEqual(len(self.recruitment()), 1)
        return requests


# --------------------------------------------------------------------- D2 admission
class AdmissionTests(RegistryCase):
    def test_valid_independent_chain_creates_corporate_and_recruitment_entries(self):
        def scenario():
            self.admit_genuine()
            root_entry, recruitment = self.entries()[0], self.recruitment()[0]
            self.assertEqual((root_entry["relationship_kind"], root_entry["corporate_basis"],
                              root_entry["root_source"]), ("corporate_root", "A_jsonld", "generated"))
            self.assertEqual((recruitment["scope_provider"], recruitment["scope_id"]), ("greenhouse", "acmeanalytics"))
            self.assertEqual((recruitment["careers_url"], recruitment["published_destination"]), (BOARD, BOARD))
            self.assertEqual(recruitment["employer_key"], "acme analytics")
            self.assertEqual(registry._utc(recruitment["confirmed_at"]), T0)
            self.assertEqual(registry._utc(recruitment["expires_at"]), T0 + timedelta(days=30))
            self.assertEqual(recruitment["policy_version"], registry.POLICY_VERSION)
            self.assertEqual(recruitment["validity_state"], "valid")
            hops = [h["kind"] for h in json.loads(recruitment["evidence_chain_json"])]
            self.assertEqual(hops, ["root", "root_final", "published_link", "published_destination"])
        with_temp_database(scenario)

    def test_published_redirect_chain_records_the_exact_destination(self):
        def scenario():
            link = ROOT + "careers"
            self.run_batch("redir", site(**{ROOT: org_html(careers_link=link)}), redirects={link: BOARD})
            entry = self.recruitment()[0]
            self.assertEqual((entry["careers_url"], entry["published_destination"]), (link, BOARD))
            self.assertEqual((entry["scope_provider"], entry["scope_id"]), ("greenhouse", "acmeanalytics"))
        with_temp_database(scenario)

    def test_guessed_tenant_cannot_seed_the_registry(self):
        def scenario():
            # No corporate root: the tenant is only guessed. Positive control: the
            # same posting IS recovered (matched), so the path ran.
            self.run_batch("guess", site(**{ROOT: None}), guessed=[GH])
            self.assertEqual(row("guess")["official_url_status"], MATCHED)
            self.assertEqual(self.entries(), [])
        with_temp_database(scenario)

    def test_search_found_tenant_cannot_seed_the_registry(self):
        def scenario():
            self.run_batch("search", site(**{ROOT: None}), search=[GH])
            self.assertEqual(row("search")["official_url_status"], MATCHED)
            self.assertEqual(self.entries(), [])
        with_temp_database(scenario)

    def test_search_dependent_root_keeps_r2_but_gains_no_registry_authority(self):
        lead = "https://acme-analytics-group.com/"
        org = {"@type": "Organization", "name": COMPANY, "url": lead}
        pages = site(**{ROOT: None, lead: f"<script type='application/ld+json'>{json.dumps(org)}</script>"
                                          f"<a href='{BOARD}'>Careers</a>"})
        job = {"record_key": "lead", "source": "linkedin", "title": TITLE, "company_name": COMPANY,
               "location": "Remote", "apply_url": "https://www.linkedin.com/jobs/view/1/"}
        def respond(request):
            body = pages.get(str(request.url))
            if body is None:
                return httpx.Response(404)
            return httpx.Response(200, json=body) if isinstance(body, dict) else httpx.Response(200, text=body)
        with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
            careers.discover_employer_candidates(job, client, corporate_leads=[lead])
        events = [e.get("reason") for e in job["employer_discovery_trace"]]
        self.assertIn("corporate_brand_confirmed", events)                # brand confirmed (R2 still usable)
        # Nothing admissible was observed (review correction 6: admissions live in
        # the single-use discovery observation, not in the job dictionary).
        observed = registry.observation(job["employer_registry_observations"][0])
        self.assertEqual(observed["admissions"], [])
        reasons = [registry.corporate_admission_reason(dict(e, fresh_chain=True, company_name=COMPANY,
                                                            corporate_basis="A_jsonld"))
                   for e in job["employer_discovery_trace"] if e.get("reason") == "corporate_brand_confirmed"]
        self.assertEqual(reasons, ["root_not_independent"])

    @pytest.mark.grouping_off
    def test_matched_and_legacy_records_cannot_seed_the_registry(self):
        def scenario():
            insert_raw_job("legacy", source="linkedin", title=TITLE, company_name=COMPANY, description=LONG_JD,
                           apply_url="https://www.linkedin.com/jobs/view/7/")
            insert_attempt("legacy", source="linkedin", status="enriched", official_status=VERIFIED,
                           official_url=GH, verified_posting_key="greenhouse:101", official_resolved_company=COMPANY)
            insert_raw_job("matched", source="linkedin", title=TITLE, company_name=COMPANY, description=LONG_JD,
                           apply_url="https://www.linkedin.com/jobs/view/8/")
            insert_attempt("matched", source="linkedin", status="enriched", official_status=MATCHED)
            self.run_batch("later", site(**{ROOT: None}), guessed=[GH])
            self.assertEqual(self.entries(), [])
            self.assertNotEqual(row("later")["official_url_status"], VERIFIED)
        with_temp_database(scenario)

    def test_posting_declared_website_cannot_seed_the_registry(self):
        # The posting declares the employer website; nothing fetches it as an
        # independent root, so no admission. Positive control: matched recovery.
        def scenario():
            declared = "https://acme-careers-portal.com/"
            pages = site(**{ROOT: None, GH: jsonld().replace("</head>", f"<a href='{declared}'>Website</a></head>"),
                            declared: org_html(url=declared)})
            self.run_batch("declared", pages, guessed=[GH])
            self.assertEqual(row("declared")["official_url_status"], MATCHED)
            self.assertEqual(self.entries(), [])
        with_temp_database(scenario)

    def test_title_branding_alone_cannot_create_corporate_identity(self):
        def scenario():
            pages = site(**{ROOT: f"<title>{COMPANY}</title><a href='{BOARD}'>Careers</a>"})
            self.run_batch("title", pages, guessed=[GH])
            self.assertEqual(self.entries(), [])
        with_temp_database(scenario)


# --------------------------------------------------------------------- D3 authority
class AuthorityTests(RegistryCase):
    @pytest.mark.grouping_off
    def test_unexpired_entry_authorizes_without_refetching_the_chain(self):
        def scenario():
            first = self.admit_genuine()
            self.clock.now = T0 + timedelta(days=10)
            second = self.run_batch("reuse", site())
            self.assertIn(ROOT, first)
            self.assertNotIn(ROOT, second)                                   # corporate chain not refetched
            saved = row("reuse")
            self.assertEqual((saved["official_url_status"], saved["verified_posting_key_source"]),
                             (VERIFIED, VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP))
            self.assertIn("registry_ownership_reused",
                          [e.get("reason") for e in self.last_job["employer_discovery_trace"]])
            self.assertNotIn("acme analytics", careers.CAREERS_CACHE)         # registry proofs are never cached
        with_temp_database(scenario)

    def test_posting_identity_is_still_required(self):
        def scenario():
            self.admit_genuine()
            self.run_batch("wrong", site(), title="Head of Facilities Operations")
            self.assertNotEqual(row("wrong").get("official_url_status"), VERIFIED)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_another_tenant_with_the_same_posting_id_gets_no_authority(self):
        def scenario():
            self.admit_genuine()
            # The registered tenant has no matching posting; the only candidate is the
            # same ID on another tenant, with matching title AND company (scope isolated).
            pages = site(**{API: {"jobs": []}, GH_OTHER_TENANT: jsonld()})
            self.run_batch("other", pages, search=[GH_OTHER_TENANT])
            saved = row("other")
            self.assertNotEqual(saved.get("official_url_status"), VERIFIED)
            self.assertEqual(saved.get("official_url_status"), MATCHED)          # path ran: same job, other tenant
            self.assertIsNone(saved.get("official_job_url"))
            entry = self.recruitment()[0]
            self.assertFalse(enrich_jobs.registry_entry_supports(
                entry, {"posting_url": GH_OTHER_TENANT}, GH_OTHER_TENANT, COMPANY))
            self.assertTrue(enrich_jobs.registry_entry_supports(entry, {"posting_url": GH}, GH, COMPANY))
        with_temp_database(scenario)

    def test_another_employer_cannot_use_the_entry(self):
        def scenario():
            self.admit_genuine()
            entry = self.recruitment()[0]
            self.assertFalse(enrich_jobs.registry_entry_supports(entry, {"posting_url": GH}, GH, "Other Employer"))
        with_temp_database(scenario)


# --------------------------------------------------------------------- D4 lifecycle
class LifecycleTests(RegistryCase):
    def test_expiry_is_exactly_thirty_days_after_actual_confirmation(self):
        def scenario():
            self.admit_genuine()
            entry = self.recruitment()[0]
            self.assertTrue(registry.is_authoritative(entry, T0 + timedelta(days=30) - timedelta(seconds=1)))
            self.assertFalse(registry.is_authoritative(entry, T0 + timedelta(days=30)))
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_reading_and_reuse_never_extend_validity(self):
        def scenario():
            self.admit_genuine()
            before = self.recruitment()[0]
            for day in (1, 5, 20, 29):
                self.clock.now = T0 + timedelta(days=day)
                registry.employer_snapshot("acme analytics")
                registry.load_entry(before["entry_id"])
                registry.authoritative_aliases("acme analytics")
                self.run_batch(f"reuse{day}", site())
                self.assertEqual(row(f"reuse{day}")["official_url_status"], VERIFIED)
            after = self.recruitment()[0]
            for field in ("confirmed_at", "expires_at", "last_validated_at", "validity_state"):
                self.assertEqual(after[field], before[field], field)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_successful_revalidation_records_the_new_confirmation(self):
        def scenario():
            self.admit_genuine()
            first = self.recruitment()[0]
            self.clock.now = T0 + timedelta(days=31)
            requests = self.run_batch("revalidate", site())
            self.assertIn(ROOT, requests)                                     # fresh chain fetched
            entry = self.recruitment()[0]
            self.assertEqual(registry._utc(entry["confirmed_at"]), T0 + timedelta(days=31))
            self.assertEqual(registry._utc(entry["expires_at"]), T0 + timedelta(days=61))
            self.assertEqual(entry["first_confirmed_at"], first["first_confirmed_at"])
            self.assertEqual(row("revalidate")["official_url_status"], VERIFIED)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_contradiction_invalidates_the_entry(self):
        def scenario():
            self.admit_genuine()
            self.clock.now = T0 + timedelta(days=31)
            self.run_batch("contra", site(**{ROOT: org_html(name="Other Employer")}), guessed=[GH])
            for entry in self.entries():
                self.assertEqual((entry["validity_state"], entry["last_revalidation_outcome"]),
                                 ("contradicted", "contradiction"), entry["relationship_kind"])
            self.assertNotEqual(row("contra")["official_url_status"], VERIFIED)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_published_destination_change_is_a_contradiction(self):
        def scenario():
            self.admit_genuine()
            self.clock.now = T0 + timedelta(days=31)
            pages = site(**{ROOT: org_html(careers_link=OTHER_BOARD), OTHER_BOARD: f"<title>{COMPANY} Jobs</title>",
                            OTHER_API: {"jobs": []}})
            self.run_batch("moved", pages)
            old = [e for e in self.recruitment() if e["scope_id"] == "acmeanalytics"][0]
            self.assertEqual((old["validity_state"], old["status_reason"]),
                             ("contradicted", "published_destination_changed"))
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_failed_revalidation_does_not_revive_or_extend(self):
        def scenario():
            self.admit_genuine()
            before = self.recruitment()[0]
            self.clock.now = T0 + timedelta(days=31)
            self.run_batch("down", site(**{ROOT: httpx.Response(503)}), guessed=[GH])
            entry = self.recruitment()[0]
            self.assertEqual(entry["expires_at"], before["expires_at"])
            self.assertEqual(entry["validity_state"], "valid")                # not contradicted...
            self.assertEqual(entry["last_revalidation_outcome"], "transient_failure")
            self.assertFalse(registry.is_authoritative(entry, self.clock.now))  # ...and not authoritative
            self.assertNotEqual(row("down")["official_url_status"], VERIFIED)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_policy_version_mismatch_grants_no_authority(self):
        def scenario():
            self.admit_genuine()
            with database.get_connection() as connection:
                connection.execute(f"UPDATE {registry.TABLE} SET policy_version = 'employer-ownership-v0'")
            requests = self.run_batch("policy", site(**{ROOT: None}), guessed=[GH])
            self.assertNotIn("registry_ownership_reused",
                             [e.get("reason") for e in self.last_job["employer_discovery_trace"]])
            self.assertNotEqual(row("policy")["official_url_status"], VERIFIED)
            self.assertIn(ROOT, requests)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_cache_cannot_outlive_registry_authority(self):
        def scenario():
            self.admit_genuine()                     # fresh chain: in-process cache holds this proof
            self.assertIn("acme analytics", careers.CAREERS_CACHE)
            self.clock.now = T0 + timedelta(days=31)
            # Contradiction observed elsewhere (persisted): the cached proof must be dropped.
            entry_ids = [e["entry_id"] for e in self.entries()]
            with database.get_connection() as connection:
                connection.execute(f"UPDATE {registry.TABLE} SET validity_state = 'contradicted'")
            self.run_batch("cached", site(**{ROOT: None}), guessed=[GH], clear_cache=False)
            self.assertIn("cached_proof_dropped_registry_contradiction",
                          [e.get("reason") for e in self.last_job["employer_discovery_trace"]])
            self.assertNotEqual(row("cached")["official_url_status"], VERIFIED)
            self.assertTrue(entry_ids)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_registry_proof_expires_mid_process_without_cache_extension(self):
        def scenario():
            self.admit_genuine()
            careers.CAREERS_CACHE.clear()
            self.clock.now = T0 + timedelta(days=29)
            self.run_batch("valid", site())
            self.assertEqual(row("valid")["official_url_status"], VERIFIED)
            self.clock.now = T0 + timedelta(days=30)                      # same process, minutes later
            self.run_batch("expired", site(**{ROOT: None}), guessed=[GH], clear_cache=False)
            self.assertNotEqual(row("expired")["official_url_status"], VERIFIED)
        with_temp_database(scenario)


# --------------------------------------------------------------------- save-time re-read
class SaveTimeRegistryTests(RegistryCase):
    def resolution(self, provenance, url=GH, company=COMPANY):
        result = extract_job_description_from_html(url, url, 200, jsonld(company=company))
        validation = enrich_jobs.validate_job_identity(
            original_title=TITLE, original_company=COMPANY, resolved_title=result.resolved_title,
            resolved_company=result.resolved_company, original_location="Remote",
            resolved_location=result.resolved_location)
        return result, validation, resolver.OfficialJobResolutionResult(
            status=VERIFIED, official_job_url=url, official_url_source="employer",
            official_url_resolved_at=self.clock.now, official_url_confidence=validation.confidence,
            official_url_validation_reason=validation.reason, resolved_title=result.resolved_title,
            resolved_company=result.resolved_company, resolved_location=result.resolved_location,
            description_result=result, identity_validation=validation, employer_provenance=provenance,
            ownership_attestation="registry")

    def claim(self, entry, posting=GH):
        return dict(registry.registry_proof(entry), posting_url=posting, inventory_url=BOARD)

    def save(self, key, result, validation, resolution, update=None, trusted=False):
        job = loaded(key)
        return enrich_jobs.save_enrichment_attempt(job, result, status="enriched", identity_validation=validation,
                                                   official_resolution=resolution,
                                                   description_update=update if update is not None else result,
                                                   description_update_trusted=trusted)

    @pytest.mark.grouping_off
    def test_genuine_registry_claim_saves_with_the_ownership_label(self):
        def scenario():
            self.admit_genuine()
            result, validation, resolution = self.resolution(self.claim(self.recruitment()[0]))
            self.save("ok", result, validation, resolution, trusted=True)
            self.assertEqual((row("ok")["official_url_status"], row("ok")["verified_posting_key_source"]),
                             (VERIFIED, VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP))
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_entry_expired_or_contradicted_before_save_is_refused(self):
        def scenario():
            self.admit_genuine()
            claim = self.claim(self.recruitment()[0])
            result, validation, resolution = self.resolution(claim)
            self.clock.now = T0 + timedelta(days=30)                      # expired between selection and save
            with self.assertRaises(OwnershipEvidenceError):
                self.save("late", result, validation, resolution)
            self.clock.now = T0 + timedelta(days=1)
            with database.get_connection() as connection:
                connection.execute(f"UPDATE {registry.TABLE} SET validity_state = 'contradicted'")
            with self.assertRaises(OwnershipEvidenceError):
                self.save("contra", result, validation, resolution)
            self.assertEqual(description("late") + description("contra"), "")
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_fabricated_caller_metadata_cannot_authorize(self):
        def scenario():
            self.admit_genuine()
            genuine = self.claim(self.recruitment()[0])
            forged_claims = {
                "unknown entry id": dict(genuine, registry_entry_id="f" * 64),
                "another employer's entry": dict(genuine, registry_entry_id=registry.entry_id_for(
                    "recruitment", "other employer", "otheremployer.com", ("greenhouse", "acmeanalytics"))),
                "extended expiry and scope in the claim": dict(genuine, registry_expires_at="2099-01-01T00:00:00+00:00",
                                                               registry_scope=["greenhouse", "othertenant"]),
                "basis label without an entry": {"company": "acme analytics", "basis": REGISTRY_BASIS,
                                                 "root_source": "generated", "posting_url": GH},
            }
            for label, claim in forged_claims.items():
                result, validation, resolution = self.resolution(claim)
                if label == "extended expiry and scope in the claim":
                    self.clock.now = T0 + timedelta(days=45)
                with self.assertRaises(OwnershipEvidenceError, msg=label):
                    self.save("forged-" + str(len(label)), result, validation, resolution)
                self.clock.now = T0
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_registry_cannot_authorize_another_postings_description(self):
        def scenario():
            self.admit_genuine()
            result, validation, resolution = self.resolution(self.claim(self.recruitment()[0]))
            other = extract_job_description_from_html(GH_OTHER_TENANT, GH_OTHER_TENANT, 200,
                                                      jsonld(company="Different Employer"))
            other = replace(other, description=other.description + " P1C2-OTHER-TENANT")
            try:
                self.save("victim", result, validation, resolution, update=other, trusted=True)
            except ValueError:
                pass
            self.assertNotIn("P1C2-OTHER-TENANT", description("victim"))
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_registry_claim_for_another_posting_of_the_tenant_is_refused(self):
        def scenario():
            self.admit_genuine()
            other_post = BOARD + "/jobs/202"
            result, validation, resolution = self.resolution(self.claim(self.recruitment()[0], posting=GH),
                                                             url=other_post)
            with self.assertRaises(ValueError):
                self.save("other-post", result, validation, resolution)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_registry_verified_text_cannot_supersede_a_paste_unless_covered(self):
        from src import description_attachment as attach
        def scenario():
            self.admit_genuine()
            job = loaded("paste")
            with database.get_connection() as connection:
                attach.ensure_attachment_table(connection)
                connection.execute(
                    f"INSERT INTO {attach.ATTACHMENT_TABLE} (record_key, provenance, status, pasted_description, "
                    "description_hash, word_count, attached_at, has_previous, previous_was_user_pasted) "
                    "VALUES ('paste', 'user_pasted', 'active', 'pasted', 'h', 1, now(), false, false)")
                connection.execute("UPDATE raw_jobs SET description = 'pasted' WHERE record_key = 'paste'")
            result, validation, resolution = self.resolution(self.claim(self.recruitment()[0]))
            uncovered = replace(result, description=LONG_JD + " different text")   # not the resolution's own text
            enrich_jobs.save_enrichment_attempt(job, result, status="enriched", identity_validation=validation,
                                                official_resolution=resolution, description_update=uncovered,
                                                description_update_trusted=True)
            self.assertEqual(description("paste"), "pasted")
        with_temp_database(scenario)


# --------------------------------------------------------------------- alternative evidence
class AlternativeEvidenceTests(RegistryCase):
    def microdata(self, inner, outer_type="Organization"):
        return (f'<div itemscope itemtype="https://schema.org/{outer_type}">{inner}</div>')

    def test_microdata_and_rdfa_and_linked_page_record_their_basis(self):
        def scenario():
            md = self.microdata(f'<span itemprop="name">{COMPANY}</span><link itemprop="url" href="{ROOT}">')
            self.run_batch("md", site(**{ROOT: md + f"<a href='{BOARD}'>Careers</a>"}))
            self.assertEqual({e["corporate_basis"] for e in self.entries()}, {"A_microdata"})
        with_temp_database(scenario)
        def scenario_linked():
            about = ROOT + "about"
            pages = site(**{ROOT: f"<a href='{about}'>About us</a><a href='{BOARD}'>Careers</a>", about: org_html(careers_link=None)})
            self.run_batch("linked", pages)
            self.assertEqual({(e["corporate_basis"], e["organization_page_url"]) for e in self.entries()},
                             {("A_linked_page_jsonld", about)})
            self.assertEqual(row("linked")["official_url_status"], VERIFIED)
        with_temp_database(scenario_linked)

    def test_rdfa_records_its_basis(self):
        def scenario():
            rdfa = (f'<div vocab="https://schema.org/" typeof="Organization"><span property="name">{COMPANY}</span>'
                    f'<a property="url" href="{ROOT}">Home</a></div><a href="{BOARD}">Careers</a>')
            self.run_batch("rdfa", site(**{ROOT: rdfa}))
            self.assertEqual({e["corporate_basis"] for e in self.entries()}, {"A_rdfa"})
        with_temp_database(scenario)

    def test_unrelated_and_posting_owned_organization_nodes_are_rejected(self):
        nested = (f'<div itemscope itemtype="https://schema.org/JobPosting"><div itemprop="hiringOrganization" '
                  f'itemscope itemtype="https://schema.org/Organization"><span itemprop="name">{COMPANY}</span>'
                  f'<link itemprop="url" href="{ROOT}"></div></div>')
        partner = (f'<div itemscope itemtype="https://schema.org/WebPage"><div itemprop="sponsor" itemscope '
                   f'itemtype="https://schema.org/Organization"><span itemprop="name">{COMPANY}</span>'
                   f'<link itemprop="url" href="{ROOT}"></div></div>')
        rdfa_nested = (f'<div vocab="https://schema.org/" typeof="JobPosting"><div property="hiringOrganization" '
                       f'typeof="Organization"><span property="name">{COMPANY}</span><a property="url" href="{ROOT}">x</a>'
                       f'</div></div>')
        for html in (nested, partner, rdfa_nested):
            self.assertIsNotNone(careers.corporate_brand_failure_reason(html, COMPANY, ROOT), html[:60])
        # Positive control: the same organization as a top-level item is accepted.
        top = self.microdata(f'<span itemprop="name">{COMPANY}</span><link itemprop="url" href="{ROOT}">')
        self.assertIsNone(careers.corporate_brand_failure_reason(top, COMPANY, ROOT))

    def test_conflicting_bound_organizations_are_rejected(self):
        both = (self.microdata(f'<span itemprop="name">{COMPANY}</span><link itemprop="url" href="{ROOT}">')
                + self.microdata(f'<span itemprop="name">Other Employer</span><link itemprop="url" href="{ROOT}">'))
        self.assertEqual(careers.corporate_brand_failure_reason(both, COMPANY, ROOT), "organization_conflict")

    def test_unbound_names_and_unrelated_host_urls_are_rejected(self):
        unbound = self.microdata(f'<span itemprop="name">{COMPANY}</span>')
        elsewhere = self.microdata(f'<span itemprop="name">{COMPANY}</span><link itemprop="url" '
                                   f'href="https://unrelated.example/">')
        self.assertEqual(careers.corporate_brand_failure_reason(unbound, COMPANY, ROOT), "organization_host_mismatch")
        self.assertEqual(careers.corporate_brand_failure_reason(elsewhere, COMPANY, ROOT), "organization_host_mismatch")

    def test_linked_page_cross_host_redirect_is_rejected(self):
        def scenario():
            about = ROOT + "about"
            pages = site(**{ROOT: f"<a href='{about}'>About us</a><a href='{BOARD}'>Careers</a>",
                            "https://elsewhere.example/about": org_html(careers_link=None)})
            requests = self.run_batch("cross", pages, redirects={about: "https://elsewhere.example/about"},
                                      guessed=[GH])
            self.assertIn(about, requests)
            self.assertEqual(self.entries(), [])
            self.assertNotEqual(row("cross")["official_url_status"], VERIFIED)
        with_temp_database(scenario)

    def test_linked_page_selection_is_one_same_host_about_company_or_legal_link(self):
        html = (f"<a href='https://other.example/about'>About</a><a href='{ROOT}blog/post-1'>About this post</a>"
                f"<a href='{ROOT}company'>Company</a><a href='{ROOT}about'>About</a>")
        self.assertEqual(careers.organization_page_link(html, ROOT), ROOT + "company")
        self.assertIsNone(careers.organization_page_link("<a href='/products'>Products</a>", ROOT))


# --------------------------------------------------------------------- D5 aliases
class AliasTests(RegistryCase):
    # Synthetic names. Each passes P1c-1 posting-identity similarity, so the
    # exact-company rule (and only it) decides acceptance.
    LEGAL = "Acme Analytics US, LLC"                   # legal name
    TRADING = "Acme Analytics (CA)"                    # regional trading name

    def admit_with_names(self, **names):
        self.run_batch("seed", site(**{ROOT: org_html(**names)}))
        self.assertEqual(row("seed")["official_url_status"], VERIFIED)

    def matched_on_other_tenant(self, key, reported):
        # Registered tenant has no matching posting; the job is found on an
        # unregistered tenant whose ATS reports ``reported`` as the company.
        pages = site(**{API: {"jobs": []}, GH_OTHER_TENANT: jsonld(company=reported)})
        self.run_batch(key, pages, search=[GH_OTHER_TENANT])
        return row(key)

    @pytest.mark.grouping_off
    def test_independently_evidenced_alias_is_accepted(self):
        def scenario():
            self.admit_with_names(legalName=self.LEGAL, alternateName=[self.TRADING])
            self.assertEqual({a["alias_key"] for a in self.aliases()},
                             {"acme analytics us", "acme analytics ca"})
            for key, reported in (("legal", self.LEGAL), ("trading", self.TRADING)):
                saved = self.matched_on_other_tenant(key, reported)
                self.assertEqual(saved["official_url_status"], MATCHED, reported)   # recovered, not verified
                self.assertGreaterEqual(len(description(key).split()), 80)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_unsupported_and_fuzzy_aliases_are_rejected(self):
        def scenario():
            self.admit_with_names(legalName=self.LEGAL)
            for key, reported in (("fuzzy", "Acme Analytic"), ("suffix", "Acme Analytics Labs"),
                                  ("unasserted", self.TRADING)):
                saved = self.matched_on_other_tenant(key, reported)
                self.assertNotIn(saved.get("official_url_status"), {VERIFIED, MATCHED}, reported)
                self.assertEqual(description(key), "", reported)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_dissimilar_independent_alias_satisfies_identity_company_component(self):
        # Approved policy 7A (review correction): an exact, independently
        # established alias satisfies the company component of identity
        # validation even below the similarity threshold. Before this policy
        # the same name was rejected (it was an intended limitation).
        def scenario():
            self.admit_with_names(alternateName=["AcmeData"])
            self.assertIn("acmedata", {a["alias_key"] for a in self.aliases()})
            saved = self.matched_on_other_tenant("dissimilar", "AcmeData")
            self.assertEqual(saved.get("official_url_status"), MATCHED)          # recovered, never verified
            self.assertIsNone(saved.get("official_job_url"))
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_alias_without_authoritative_source_entry_is_rejected(self):
        def scenario():
            self.admit_with_names(alternateName=[self.TRADING])
            self.clock.now = T0 + timedelta(days=30)                         # source entry expired
            saved = self.matched_on_other_tenant("expired", self.TRADING)
            self.assertNotIn(saved.get("official_url_status"), {VERIFIED, MATCHED})
        with_temp_database(scenario)

    def test_search_dependent_root_records_no_alias(self):
        lead = "https://acme-analytics-group.com/"
        job = {"record_key": "lead", "source": "linkedin", "title": TITLE, "company_name": COMPANY,
               "location": "Remote", "apply_url": "https://www.linkedin.com/jobs/view/1/"}
        html = org_html(url=lead, alternateName=[self.TRADING])
        with httpx.Client(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, text=html) if str(r.url) == lead else httpx.Response(404)),
                follow_redirects=True) as client:
            careers.discover_employer_candidates(job, client, corporate_leads=[lead])
        observed = registry.observation(job["employer_registry_observations"][0])
        self.assertEqual(observed["admissions"], [])

    def test_legal_name_on_the_organization_confirms_the_employer(self):
        # The controlling organization asserts both name and legalName; the alert
        # may name either (exact normalized equality, no fuzzy matching).
        html = org_html(name="AcmeData", legalName=COMPANY, careers_link=None)
        self.assertIsNone(careers.corporate_brand_failure_reason(html, COMPANY, ROOT))
        self.assertIsNone(careers.corporate_brand_failure_reason(html, "AcmeData", ROOT))
        self.assertIsNotNone(careers.corporate_brand_failure_reason(html, "Acme Data Systems", ROOT))


# --------------------------------------------------------------------- history and schema
class HistoryAndSchemaTests(RegistryCase):
    @pytest.mark.grouping_off
    def test_historical_records_remain_unchanged(self):
        def scenario():
            insert_raw_job("legacy", source="linkedin", title=TITLE, company_name=COMPANY, description=LONG_JD,
                           apply_url="https://www.linkedin.com/jobs/view/7/")
            insert_attempt("legacy", source="linkedin", status="enriched", official_status=VERIFIED,
                           official_url=GH, verified_posting_key="greenhouse:101", official_resolved_company=COMPANY)
            before = row("legacy")
            self.admit_genuine()
            self.clock.now = T0 + timedelta(days=31)
            self.run_batch("contra", site(**{ROOT: org_html(name="Other Employer")}), guessed=[GH])
            self.assertEqual(row("legacy"), before)
        with_temp_database(scenario)

    def test_schema_initialization_is_idempotent_and_existing_databases_keep_working(self):
        def scenario():
            with database.get_connection() as connection:
                for table in (registry.TABLE, registry.ALIAS_TABLE):
                    connection.execute(f"DROP TABLE IF EXISTS {table}")
            # Existing database without registry tables: reads are empty, P1c-1 applies.
            empty = registry.employer_snapshot("acme analytics")
            self.assertEqual((empty["entries"], empty["aliases"]), ([], []))
            self.assertIsNone(registry.load_entry("x"))
            for _ in range(3):
                enrich_jobs.initialize_enrichment_tables()
                registry.initialize_registry_tables()
            self.admit_genuine()
            enrich_jobs.initialize_enrichment_tables()
            self.assertEqual(len(self.recruitment()), 1)                      # data preserved
        with_temp_database(scenario)


# --------------------------------------------------------------------- request counts
class RequestCountTests(RegistryCase):
    @pytest.mark.grouping_off
    def test_request_counts(self):
        counts = {}
        def scenario():
            counts["fresh_chain"] = len(self.admit_genuine())
            self.clock.now = T0 + timedelta(days=1)
            counts["registry_reuse"] = len(self.run_batch("reuse", site()))
            link = ROOT + "careers"
            careers.CAREERS_CACHE.clear()
        with_temp_database(scenario)
        def redirect_scenario():
            link = ROOT + "careers"
            counts["fresh_with_redirect"] = len(self.run_batch(
                "r1", site(**{ROOT: org_html(careers_link=link)}), redirects={link: BOARD}))
            self.clock.now = T0 + timedelta(days=1)
            counts["reuse_with_redirect"] = len(self.run_batch("r2", site(**{ROOT: org_html(careers_link=link)}),
                                                               redirects={link: BOARD}))
        with_temp_database(redirect_scenario)
        def linked_scenario():
            about = ROOT + "about"
            counts["linked_page_fresh"] = len(self.run_batch("l1", site(**{
                ROOT: f"<a href='{about}'>About us</a><a href='{BOARD}'>Careers</a>",
                about: org_html(careers_link=None)})))
        with_temp_database(linked_scenario)
        # Fresh chain: source + root + board + API + posting. Reuse skips the root
        # (and the published-link redirect hop). Linked page adds exactly one GET.
        self.assertEqual(counts["fresh_chain"] - counts["registry_reuse"], 1)
        self.assertEqual(counts["fresh_with_redirect"] - counts["reuse_with_redirect"], 2)
        self.assertEqual(counts["linked_page_fresh"] - counts["fresh_chain"], 1)
        self.assertEqual(careers.PublicPages.__init__.__kwdefaults__["limit"], 12)   # budget unchanged
        self.__class__.measured = counts


if __name__ == "__main__":
    unittest.main()
