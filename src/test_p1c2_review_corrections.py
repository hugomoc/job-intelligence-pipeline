"""P1c-2 independent-review corrections (registry authority, quarantine,
transfer, aliases, replay, related organizations).

Synthetic fixtures, disposable databases, mocked HTTP, injected clock only.
Positive controls accompany negative cases.
"""
from __future__ import annotations

import pytest
import json
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote

from src import database, employer_ownership_registry as registry, enrich_jobs
from src.enrichment import employer_careers as careers
from src.test_enrich_jobs_official_retry import insert_attempt, insert_raw_job, mark_ownership_verified, \
    admit_chain_to_registry, ownership_proof, selected_jobs, with_temp_database
from src.test_p1c1_review_corrections import GH_ALIAS, GH_OTHER_TENANT, LONG_JD, found, jsonld
from src.test_p1c2_ownership_registry import (
    API, BOARD, COMPANY, GH, MATCHED, ROOT, T0, TITLE, VERIFIED, RegistryCase, description, loaded, org_html,
    row, site,
)
from src.verified_posting_identity import (
    OWNERSHIP_CHAIN_BASIS, REGISTRY_BASIS, VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP, OwnershipEvidenceError,
    ownership_chain_supports, ownership_claim_supports,
)

OTHER = "Northwind Logistics"
OTHER_ROOT = careers.corporate_roots(OTHER)[0]
GLASSDOOR = "https://www.glassdoor.com/partner/jobListing.htm?dest="


def other_site(**overrides):
    pages = site(**{OTHER_ROOT: org_html(name=OTHER, url=OTHER_ROOT), GH: jsonld(company=OTHER)})
    pages.update(overrides)
    return pages


def save_helpers():
    from src.test_p1c2_ownership_registry import SaveTimeRegistryTests
    return SaveTimeRegistryTests


# --------------------------------------------------------------------- 2. attestation boundary
class AttestationBoundaryTests(RegistryCase):
    def resolution(self, provenance, attestation):
        result, validation, resolution = save_helpers().resolution(self, provenance)
        return result, validation, replace(resolution, ownership_attestation=attestation)

    @pytest.mark.grouping_off
    def test_structural_selection_claim_is_never_save_authority(self):
        def scenario():
            self.admit_genuine()
            forged = dict(registry.registry_proof(self.recruitment()[0]), posting_url=GH,
                          registry_entry_id="0" * 64)
            self.assertTrue(ownership_claim_supports(forged, GH, COMPANY))      # selection-time shape only
            self.assertFalse(ownership_chain_supports(forged, GH, COMPANY))     # not a chain
            for label in ("chain", "registry", "anything"):
                _, _, resolution = self.resolution(forged, label)
                self.assertFalse(enrich_jobs.ownership_validated_for_save(loaded(f"x-{label}"), resolution), label)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_label_cannot_swap_evidence_requirements(self):
        def scenario():
            self.admit_genuine()
            entry = self.recruitment()[0]
            genuine_registry = dict(registry.registry_proof(entry), posting_url=GH)
            # Registry evidence validates against the stored entry whatever the label.
            for label in ("registry", "chain"):
                _, _, resolution = self.resolution(genuine_registry, label)
                self.assertTrue(enrich_jobs.ownership_validated_for_save(loaded(f"r-{label}"), resolution), label)
            # A chain whose relationship was never admitted is refused even labelled 'registry'.
            unadmitted = {"company": "acme analytics", "basis": OWNERSHIP_CHAIN_BASIS, "root_source": "generated",
                          "corporate_root": ROOT, "corporate_url": ROOT,
                          "careers_url": "https://job-boards.greenhouse.io/othertenant", "posting_url": GH_OTHER_TENANT}
            for label in ("registry", "chain"):
                result, validation, resolution = save_helpers().resolution(self, unadmitted, url=GH_OTHER_TENANT)
                resolution = replace(resolution, ownership_attestation=label)
                self.assertFalse(enrich_jobs.ownership_validated_for_save(loaded(f"u-{label}"), resolution), label)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_immediate_backlog_write_cannot_use_a_forged_registry_claim(self):
        def scenario():
            self.admit_genuine()
            forged = dict(registry.registry_proof(self.recruitment()[0]), posting_url=GH,
                          registry_entry_id="0" * 64)
            result, validation, resolution = self.resolution(forged, "chain")
            job = loaded("immediate")
            with patch.object(enrich_jobs, "fetch_job_description",
                              return_value=replace(result, status="blocked", description="", word_count=0)), \
                    patch.object(enrich_jobs, "resolve_official_job", return_value=resolution):
                processed = enrich_jobs.process_enrichment_job(job, client=None)   # immediate (drain) mode
            self.assertEqual(processed.official_resolution.status, MATCHED)        # safe downgrade
            self.assertIsNone(processed.official_resolution.official_job_url)
            enrich_jobs.save_enrichment_attempt(job=job, result=processed.result, status=processed.stored_status,
                                                identity_validation=processed.identity_validation,
                                                official_resolution=processed.official_resolution)
            self.assertEqual(row("immediate")["official_url_status"], MATCHED)
            self.assertNotEqual(row("immediate")["verified_posting_key_source"], VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_genuine_registry_claim_still_verifies_end_to_end(self):
        def scenario():
            self.admit_genuine()
            self.clock.now = T0 + timedelta(days=3)
            self.run_batch("genuine", site())
            saved = row("genuine")
            self.assertEqual((saved["official_url_status"], saved["verified_posting_key_source"]),
                             (VERIFIED, VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP))
            self.assertEqual(saved["ownership_registry_entry_id"], self.recruitment()[0]["entry_id"])
        with_temp_database(scenario)

    def test_non_ats_registry_claim_cannot_bypass_authority_by_relabelling(self):
        def scenario():
            board = "https://careers.acmeanalytics.com/en_US/careers/SearchJobs"
            url = "https://careers.acmeanalytics.com/en_US/careers/JobDetail/Analytics-Engineer/67112"
            proof = ownership_proof(COMPANY, board, url)
            admit_chain_to_registry(proof, COMPANY)
            entry = self.recruitment()[0]
            claim = dict(registry.registry_proof(entry), posting_url=url, inventory_url=board)
            blocked, validation, resolution = found(url, provenance=claim, attestation="registry")
            blocked = replace(blocked, status="blocked", description="", word_count=0)
            self.clock.now = T0 + timedelta(days=31)
            # The old claim is still identifiable after changing its basis or
            # clearing its label. It cannot fall through to ordinary R2.
            for deferred in (False, True):
                job = loaded(f"stale-host-{deferred}")
                relabelled = replace(resolution, ownership_attestation=None,
                                     employer_provenance=dict(claim, basis=OWNERSHIP_CHAIN_BASIS))
                with patch.object(enrich_jobs, "fetch_job_description", return_value=blocked), \
                        patch.object(enrich_jobs, "resolve_official_job", return_value=relabelled):
                    processed = enrich_jobs.process_enrichment_job(
                        job, client=None, defer_description_write=deferred)
                self.assertNotEqual(processed.official_resolution.status, VERIFIED)
                self.assertIsNone(processed.pending_description)
                self.assertFalse(processed.updated)
                self.assertEqual(description(job["record_key"]), "")
                with self.assertRaises(OwnershipEvidenceError):
                    enrich_jobs.save_enrichment_attempt(
                        job, resolution.description_result, identity_validation=validation,
                        official_resolution=relabelled, description_update=resolution.description_result)

            # An independent R2 chain can still verify without transferring
            # ownership through the expired registry row.
            result, validation, independent = found(url, provenance=proof, attestation="chain")
            ordinary = loaded("independent-r2")
            enrich_jobs.save_enrichment_attempt(ordinary, result, identity_validation=validation,
                                                official_resolution=independent, description_update=result)
            saved = row("independent-r2")
            self.assertEqual(saved["official_url_status"], VERIFIED)
            self.assertIsNone(saved["ownership_registry_entry_id"])
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_entry_invalidated_inside_the_write_transaction_is_refused(self):
        def scenario():
            self.admit_genuine()
            claim = dict(registry.registry_proof(self.recruitment()[0]), posting_url=GH)
            result, validation, resolution = self.resolution(claim, "registry")
            real = registry.authoritative_entry

            def changes_in_transaction(entry_id, *, connection=None, now=None):
                return None if connection is not None else real(entry_id, connection=connection, now=now)
            with patch.object(registry, "authoritative_entry", side_effect=changes_in_transaction):
                with self.assertRaises(OwnershipEvidenceError):
                    enrich_jobs.save_enrichment_attempt(loaded("race"), result, status="enriched",
                                                        identity_validation=validation, official_resolution=resolution,
                                                        description_update=result)
            self.assertEqual(description("race"), "")
            self.assertNotEqual(row("race").get("official_url_status"), VERIFIED)
        with_temp_database(scenario)


# --------------------------------------------------------------------- 3. conflict quarantine
class QuarantineTests(RegistryCase):
    def quarantine_board(self):
        self.admit_genuine()                                             # Acme owns BOARD (valid)
        careers.CAREERS_CACHE.clear()
        self.run_batch("other1", other_site(), company=OTHER)            # another employer publishes BOARD
        return [e for e in self.recruitment()]

    def test_second_claimant_quarantines_and_its_fresh_chain_cannot_verify(self):
        def scenario():
            entries = self.quarantine_board()
            self.assertEqual({(e["employer_key"], e["validity_state"], e["status_reason"]) for e in entries},
                             {("acme analytics", "contradicted", "conflicting_employer"),
                              ("northwind logistics", "contradicted", "conflicting_employer")})
            saved = row("other1")
            self.assertEqual(saved["official_url_status"], MATCHED)              # safe matched recovery
            self.assertIsNone(saved["official_job_url"])
            self.assertIn("ownership_registry_authority_unavailable",
                          [e.get("reason") for e in self.last_job["employer_discovery_trace"]])
            self.assertNotIn("acme analytics", careers.CAREERS_CACHE)            # cached proof evicted
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_third_claimant_and_readmitted_original_get_no_authority(self):
        def scenario():
            self.quarantine_board()
            third = "Contoso Payments"
            third_root = careers.corporate_roots(third)[0]
            self.run_batch("third", site(**{third_root: org_html(name=third, url=third_root), GH: jsonld(company=third)}),
                           company=third)
            self.assertNotEqual(row("third")["official_url_status"], VERIFIED)
            # The original employer, fresh again after expiry, stays quarantined.
            self.clock.now = T0 + timedelta(days=40)
            self.run_batch("original-again", site())
            self.assertNotEqual(row("original-again")["official_url_status"], VERIFIED)
            self.assertEqual(row("original-again")["official_url_status"], MATCHED)
            self.assertFalse(any(registry.authoritative_entry(e["entry_id"]) for e in self.recruitment()))
            self.assertEqual({e["validity_state"] for e in self.recruitment()}, {"contradicted"})
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_uncontested_scopes_and_unrelated_employers_keep_working(self):
        def scenario():
            self.quarantine_board()
            other_board = "https://job-boards.greenhouse.io/northwindjobs"
            other_post = other_board + "/jobs/7"
            pages = other_site(**{OTHER_ROOT: org_html(name=OTHER, url=OTHER_ROOT, careers_link=other_board),
                                  other_board: f"<title>{OTHER} Jobs</title>",
                                  "https://boards-api.greenhouse.io/v1/boards/northwindjobs/jobs?content=true":
                                      {"jobs": [{"id": 7, "title": TITLE, "absolute_url": other_post}]},
                                  other_post: jsonld(company=OTHER)})
            self.clock.now = T0 + timedelta(days=1)
            self.run_batch("other2", pages, company=OTHER)
            self.assertEqual(row("other2")["official_url_status"], VERIFIED)     # positive control
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_quarantined_corporate_root_blocks_dependent_recruitment_and_aliases(self):
        def scenario():
            self.run_batch("seed", site(**{ROOT: org_html(alternateName=["AcmeData"])}))
            self.assertTrue(registry.authoritative_aliases("acme analytics"))
            # Another employer is independently confirmed on the same corporate host.
            obs = registry.open_observation("acme analytics group", "Acme Analytics Group")
            registry.record_admission(obs, {
                "kind": registry.KIND_CORPORATE_ROOT, "company": "acme analytics group",
                "company_name": "Acme Analytics Group", "corporate_root": "https://acmeanalytics.com/",
                "corporate_url": ROOT, "root_source": "generated", "corporate_basis": "A_jsonld"})
            with patch("src.enrichment.employer_careers.corporate_roots", return_value=[ROOT]):
                summary = registry.persist_observations([obs])
            self.assertTrue(summary["quarantined"])
            recruitment = self.recruitment()[0]
            self.assertEqual(recruitment["validity_state"], "valid")             # row itself untouched...
            self.assertIsNone(registry.authoritative_entry(recruitment["entry_id"]))   # ...but no authority
            self.assertEqual(registry.authoritative_aliases("acme analytics"), set())
            self.run_batch("after", site())
            self.assertNotEqual(row("after")["official_url_status"], VERIFIED)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_historical_status_is_not_rewritten_by_quarantine(self):
        def scenario():
            self.admit_genuine("historic")
            before = row("historic")
            self.quarantine_board()
            self.assertEqual(row("historic"), before)
        with_temp_database(scenario)


# --------------------------------------------------------------------- 4. ownership transfer
class TransferTests(RegistryCase):
    def alias_alert(self, key, url=GH_ALIAS):
        insert_raw_job(key, source="glassdoor", title=TITLE, company_name=COMPANY,
                       apply_url=GLASSDOOR + quote(url, safe=""))
        selected_jobs()          # real queue loader: offline reuse runs first
        return row(key)

    @pytest.mark.grouping_off
    def test_registry_backed_record_with_current_evidence_transfers(self):
        def scenario():
            self.admit_genuine("owner")
            self.assertTrue(row("owner")["ownership_registry_entry_id"])
            self.clock.now = T0 + timedelta(days=5)
            copy = self.alias_alert("copy")
            self.assertEqual((copy["official_url_status"], copy["verified_posting_key_source"],
                              copy["matched_prior_record_key"]), (VERIFIED, VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP, "owner"))
            self.assertEqual(copy["ownership_registry_entry_id"], row("owner")["ownership_registry_entry_id"])
        with_temp_database(scenario)

    def test_expired_or_contradicted_evidence_refuses_transfer(self):
        def scenario():
            self.admit_genuine("owner")
            self.clock.now = T0 + timedelta(days=30)
            self.assertNotEqual(self.alias_alert("expired").get("official_url_status"), VERIFIED)
            self.clock.now = T0 + timedelta(days=1)
            with database.get_connection() as connection:
                connection.execute(f"UPDATE {registry.TABLE} SET validity_state = 'contradicted' "
                                   f"WHERE relationship_kind = 'recruitment'")
            self.assertNotEqual(self.alias_alert("contra").get("official_url_status"), VERIFIED)
            self.assertEqual(row("owner")["official_url_status"], VERIFIED)          # history kept
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_unlinked_p1c1_record_keeps_its_verification_but_cannot_transfer(self):
        def scenario():
            insert_raw_job("p1c1", source="linkedin", title=TITLE, company_name=COMPANY, description=LONG_JD,
                           apply_url="https://www.linkedin.com/jobs/view/123/")
            insert_attempt("p1c1", source="linkedin", status="enriched", official_status=VERIFIED, official_url=GH,
                           verified_posting_key="greenhouse:101", official_resolved_title=TITLE,
                           official_resolved_company=COMPANY)
            mark_ownership_verified("p1c1")                        # P1c-1 label, no registry linkage
            before = row("p1c1")
            self.assertFalse(enrich_jobs.ownership_record_supports(enrich_jobs.load_ownership_record("p1c1"),
                                                                   loaded("probe"), GH))
            self.assertNotEqual(self.alias_alert("copy").get("official_url_status"), VERIFIED)
            self.assertEqual(row("p1c1"), before)                  # own verification and provenance unchanged
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_fresh_revalidation_restores_legitimate_reuse(self):
        def scenario():
            self.admit_genuine("owner")
            self.clock.now = T0 + timedelta(days=31)
            self.assertNotEqual(self.alias_alert("before").get("official_url_status"), VERIFIED)
            self.run_batch("fresh", site())                        # fresh qualifying chain re-admits
            self.assertEqual(row("fresh")["official_url_status"], VERIFIED)
            self.assertEqual(self.alias_alert("after")["official_url_status"], VERIFIED)
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_different_scopes_cannot_share_ownership_authority(self):
        def scenario():
            self.admit_genuine("owner")
            record = enrich_jobs.load_ownership_record("owner")
            self.assertFalse(enrich_jobs.ownership_record_supports(record, loaded("probe"), GH_OTHER_TENANT))
            self.assertTrue(enrich_jobs.ownership_record_supports(record, loaded("probe2"), GH))
        with_temp_database(scenario)

    def test_same_record_preservation_does_not_renew_evidence(self):
        def scenario():
            self.admit_genuine("owner")
            before = row("owner")
            self.clock.now = T0 + timedelta(days=31)               # evidence expired
            job = dict(before, source="linkedin", title=TITLE, company_name=COMPANY, location="Remote",
                       apply_url="https://www.linkedin.com/jobs/view/owner/")
            result, validation, resolution = save_helpers().resolution(self, None)
            resolution = replace(resolution, ownership_attestation=None)
            enrich_jobs.save_enrichment_attempt(job, result, status="enriched", identity_validation=validation,
                                                official_resolution=resolution)
            after = row("owner")
            for field in ("official_url_status", "verified_posting_key_source", "verified_posting_key_verified_at",
                          "ownership_registry_entry_id"):
                self.assertEqual(after[field], before[field], field)
            self.assertIsNone(registry.authoritative_entry(after["ownership_registry_entry_id"]))
        with_temp_database(scenario)


# --------------------------------------------------------------------- 5. alias reconciliation
class AliasReconciliationTests(RegistryCase):
    def expire_recruitment(self):
        with database.get_connection() as connection:
            connection.execute(f"UPDATE {registry.TABLE} SET expires_at = ? WHERE relationship_kind = ?",
                               [T0 + timedelta(days=1), registry.KIND_RECRUITMENT])
        self.clock.now = T0 + timedelta(days=2)

    @pytest.mark.grouping_off
    def test_fresh_confirmation_reconciles_and_retains_declared_aliases(self):
        def scenario():
            self.run_batch("seed", site(**{ROOT: org_html(alternateName=["AcmeData", "Acme Analytics (CA)"])}))
            self.assertEqual(registry.authoritative_aliases("acme analytics"), {"acmedata", "acme analytics ca"})
            self.expire_recruitment()
            self.run_batch("refresh", site(**{ROOT: org_html(alternateName=["Acme Analytics (CA)"])}))
            self.assertEqual(registry.authoritative_aliases("acme analytics"), {"acme analytics ca"})
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_transient_failure_is_not_alias_removal(self):
        def scenario():
            self.run_batch("seed", site(**{ROOT: org_html(alternateName=["AcmeData"])}))
            self.expire_recruitment()
            import httpx
            self.run_batch("down", site(**{ROOT: httpx.Response(503)}))
            self.assertEqual(registry.authoritative_aliases("acme analytics"), {"acmedata"})
        with_temp_database(scenario)


# --------------------------------------------------------------------- 6. replay and caller metadata
class ReplayTests(RegistryCase):
    def test_duplicate_persistence_is_idempotent_and_job_dict_admissions_are_ignored(self):
        def scenario():
            self.admit_genuine()
            before = self.entries()
            job = dict(self.last_job, employer_registry_admissions=[{"kind": "recruitment", "company": "acme analytics"}])
            self.clock.now = T0 + timedelta(days=31)
            self.assertEqual(registry.persist_discovery_outcomes(job)["admitted"], [])
            self.assertEqual(registry.persist_observations(job["employer_registry_observations"])["admitted"], [])
            self.assertEqual(self.entries(), before)
        with_temp_database(scenario)

    def test_stale_observation_cannot_renew_or_regress(self):
        def scenario():
            self.admit_genuine()
            obs = registry.open_observation("acme analytics", COMPANY)     # opened (and observed) at T0 - 1 day
            with patch.object(registry, "now_utc", return_value=T0 - timedelta(days=1)):
                registry.record_admission(obs, {"kind": registry.KIND_CORPORATE_ROOT, "company": "acme analytics",
                                                "company_name": COMPANY, "corporate_root": ROOT, "corporate_url": ROOT,
                                                "root_source": "generated", "corporate_basis": "A_jsonld"})
            before = {e["entry_id"]: e["confirmed_at"] for e in self.entries()}
            summary = registry.persist_observations([obs])
            self.assertEqual(summary["admitted"], [])
            self.assertEqual({e["entry_id"]: e["confirmed_at"] for e in self.entries()}, before)
        with_temp_database(scenario)

    def test_admission_cannot_establish_another_employer_or_unrelated_revalidation(self):
        def scenario():
            self.admit_genuine()
            acme = self.recruitment()[0]
            obs = registry.open_observation("northwind logistics", OTHER)
            registry.record_admission(obs, {"kind": registry.KIND_CORPORATE_ROOT, "company": "acme analytics",
                                            "company_name": COMPANY, "corporate_root": ROOT, "corporate_url": ROOT,
                                            "root_source": "generated", "corporate_basis": "A_jsonld"})
            registry.record_revalidation(obs, {"entry_id": acme["entry_id"], "outcome": "contradiction",
                                               "reason": "forged"})
            summary = registry.persist_observations([obs])
            self.assertIn("employer_identity_mismatch", summary["rejected"])
            self.assertIn("revalidation_target_not_observed", summary["rejected"])
            self.assertTrue(registry.authoritative_entry(acme["entry_id"]))
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_registry_derived_and_cached_evidence_is_never_readmitted(self):
        def scenario():
            self.admit_genuine()
            self.run_batch("cached", site(), clear_cache=False)             # in-process cache path
            self.run_batch("registry", site())                              # registry path
            for key in ("cached", "registry"):
                self.assertEqual(row(key)["official_url_status"], VERIFIED)
            self.assertEqual({registry._utc(e["confirmed_at"]) for e in self.entries()}, {T0})
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_linked_page_contradiction_is_recorded_not_discarded(self):
        def scenario():
            about = ROOT + "about"
            self.run_batch("seed", site(**{ROOT: f"<a href='{about}'>About us</a><a href='{BOARD}'>Careers</a>",
                                           about: org_html(careers_link=None)}))
            self.clock.now = T0 + timedelta(days=31)
            self.run_batch("contra", site(**{ROOT: f"<a href='{about}'>About us</a><a href='{BOARD}'>Careers</a>",
                                             about: org_html(name="Other Employer", careers_link=None)}))
            self.assertEqual({e["validity_state"] for e in self.entries()}, {"contradicted"})
            self.assertNotEqual(row("contra")["official_url_status"], VERIFIED)
        with_temp_database(scenario)


# --------------------------------------------------------------------- 7A. alias identity policy
class AliasIdentityPolicyTests(RegistryCase):
    def matched(self, key, reported):
        self.run_batch(key, site(**{API: {"jobs": []}, GH_OTHER_TENANT: jsonld(company=reported)}),
                       search=[GH_OTHER_TENANT])
        return row(key)

    @pytest.mark.grouping_off
    def test_substantially_different_legal_and_trading_names(self):
        def scenario():
            legal, trading = "Acme Analytics Labs Group, LLC", "AcmeData"
            self.run_batch("seed", site(**{ROOT: org_html(legalName=legal, alternateName=[trading])}))
            for key, reported in (("legal", legal), ("trading", trading)):
                self.assertEqual(self.matched(key, reported)["official_url_status"], MATCHED, reported)
            self.assertNotIn(self.matched("unsupported", "Acme Platforms").get("official_url_status"),
                             {VERIFIED, MATCHED})
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_expired_alias_does_not_satisfy_identity(self):
        def scenario():
            self.run_batch("seed", site(**{ROOT: org_html(alternateName=["AcmeData"])}))
            self.clock.now = T0 + timedelta(days=30)
            self.assertNotIn(self.matched("expired", "AcmeData").get("official_url_status"), {VERIFIED, MATCHED})
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_alias_never_relaxes_title(self):
        def scenario():
            self.run_batch("seed", site(**{ROOT: org_html(alternateName=["AcmeData"])}))
            pages = site(**{API: {"jobs": []},
                            GH_OTHER_TENANT: jsonld(title="Head of Facilities Operations", company="AcmeData")})
            self.run_batch("title", pages, search=[GH_OTHER_TENANT])
            self.assertNotIn(row("title").get("official_url_status"), {VERIFIED, MATCHED})
        with_temp_database(scenario)


# --------------------------------------------------------------------- 7D. related organizations
def ld(*nodes):
    return "".join(f"<script type='application/ld+json'>{json.dumps(n)}</script>" for n in nodes)


class RelatedOrganizationTests(RegistryCase):
    def test_parent_and_explicitly_linked_brand_on_the_same_host(self):
        parent = {"@type": "Organization", "name": COMPANY, "url": ROOT,
                  "brand": {"@type": "Organization", "name": "AcmeData", "url": ROOT}}
        self.assertIsNone(careers.corporate_brand_failure_reason(ld(parent), COMPANY, ROOT))
        evidence = careers.corporate_brand_evidence(ld(parent), COMPANY, ROOT)[1]
        self.assertEqual({a["key"] for a in evidence["organization_aliases"]}, {"acme analytics"})   # not an alias

    def test_parent_and_suborganization_by_reference(self):
        parent = {"@type": "Organization", "@id": ROOT + "#org", "name": COMPANY, "url": ROOT}
        sub = {"@type": "Organization", "name": "Acme Labs", "url": ROOT, "parentOrganization": {"@id": ROOT + "#org"}}
        sub_list = dict(parent, subOrganization=[{"@type": "Organization", "name": "Acme Labs", "url": ROOT}])
        for html in (ld(parent, sub), ld(sub_list)):
            self.assertIsNone(careers.corporate_brand_failure_reason(html, COMPANY, ROOT))

    def test_existing_json_ld_confirmation_with_related_organizations_still_verifies(self):
        def scenario():
            parent = {"@type": "Organization", "name": COMPANY, "url": ROOT,
                      "subOrganization": {"@type": "Organization", "name": "Acme Labs", "url": ROOT}}
            self.run_batch("related", site(**{ROOT: ld(parent) + f"<a href='{BOARD}'>Careers</a>"}))
            self.assertEqual(row("related")["official_url_status"], VERIFIED)
        with_temp_database(scenario)

    def test_microdata_items_related_by_itemid(self):
        html = (f'<div itemscope itemtype="https://schema.org/Organization" itemid="{ROOT}#org">'
                f'<span itemprop="name">{COMPANY}</span><link itemprop="url" href="{ROOT}"></div>'
                f'<div itemscope itemtype="https://schema.org/Organization"><span itemprop="name">AcmeData</span>'
                f'<link itemprop="url" href="{ROOT}"><link itemprop="parentOrganization" href="{ROOT}#org"></div>')
        self.assertIsNone(careers.corporate_brand_failure_reason(html, COMPANY, ROOT))
        unlinked = html.replace(f'<link itemprop="parentOrganization" href="{ROOT}#org">', "")
        self.assertEqual(careers.corporate_brand_failure_reason(unlinked, COMPANY, ROOT), "organization_conflict")

    def test_unrelated_organizations_sharing_a_host_conflict(self):
        parent = {"@type": "Organization", "name": COMPANY, "url": ROOT}
        unrelated = {"@type": "Organization", "name": "Other Employer", "url": ROOT}
        self.assertEqual(careers.corporate_brand_failure_reason(ld(parent, unrelated), COMPANY, ROOT),
                         "organization_conflict")
        # A reference to an UNKNOWN id (not a resolved node) does not relate them.
        dangling = dict(unrelated, parentOrganization={"@id": "https://elsewhere.example/#org"})
        self.assertEqual(careers.corporate_brand_failure_reason(ld(parent, dangling), COMPANY, ROOT),
                         "organization_conflict")

    def test_posting_owned_and_sponsor_organizations_do_not_establish_identity(self):
        posting = {"@type": "JobPosting", "title": TITLE,
                   "hiringOrganization": {"@type": "Organization", "name": COMPANY, "url": ROOT}}
        sponsor = (f'<div itemscope itemtype="https://schema.org/Event"><div itemprop="sponsor" itemscope '
                   f'itemtype="https://schema.org/Organization"><span itemprop="name">{COMPANY}</span>'
                   f'<link itemprop="url" href="{ROOT}"></div></div>')
        self.assertIsNotNone(careers.corporate_brand_failure_reason(ld(posting), COMPANY, ROOT))
        self.assertIsNotNone(careers.corporate_brand_failure_reason(sponsor, COMPANY, ROOT))

    def test_relationship_does_not_transfer_recruitment_authority(self):
        def scenario():
            parent = {"@type": "Organization", "name": COMPANY, "url": ROOT,
                      "brand": {"@type": "Organization", "name": "AcmeData", "url": ROOT}}
            self.run_batch("parent", site(**{ROOT: ld(parent) + f"<a href='{BOARD}'>Careers</a>"}))
            entry = self.recruitment()[0]
            self.assertEqual(entry["employer_key"], "acme analytics")
            self.assertFalse(enrich_jobs.registry_entry_supports(entry, {"posting_url": GH}, GH, "AcmeData"))
            self.assertEqual(registry.authoritative_aliases("acmedata"), set())
        with_temp_database(scenario)
