"""Independent P1c-2 review probes; use synthetic data and disposable DB only.

These are written against the submitted test interfaces. They must be executed
in the pinned full repository; compilation alone is not integration validation.
"""
import pytest
from dataclasses import replace
from datetime import timedelta
import unittest

from src import database, enrich_jobs
from src import employer_ownership_registry as registry
from src.test_p1c2_ownership_registry import (
    RegistryCase, SaveTimeRegistryTests as _SaveHelpers, T0, ROOT, BOARD, GH,
    COMPANY, VERIFIED, org_html, site, row, description, loaded, with_temp_database,
)
from src.verified_posting_identity import OwnershipEvidenceError


class IndependentRegistryReview(RegistryCase):
    def test_conflict_quarantine_covers_third_claimant(self):
        def scenario():
            with database.get_connection() as conn:
                registry.ensure_tables(conn)
                for i, name in enumerate(("alpha", "beta", "gamma")):
                    now = T0 + timedelta(seconds=i)
                    root = f"https://{name}.example/"
                    evidence = dict(company=name, corporate_root=root, corporate_url=root,
                                    root_source="generated", corporate_basis="A_jsonld",
                                    careers_url=BOARD, published_destination=BOARD)
                    entry = registry._base_entry(evidence, registry.KIND_RECRUITMENT,
                                                 ("greenhouse", "acmeanalytics"), now)
                    written = registry._upsert(conn, entry, now)
                    if i == 0:
                        self.assertIsNotNone(written)  # uncontested positive control
                entries = registry._rows(conn, f"SELECT * FROM {registry.TABLE}", [])
                self.assertEqual(len(entries), 3)
                self.assertFalse(any(registry.is_authoritative(e, T0 + timedelta(seconds=3))
                                     for e in entries))
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_registry_claim_cannot_use_chain_attestation_to_bypass_db(self):
        def scenario():
            self.admit_genuine()
            proof = dict(registry.registry_proof(self.recruitment()[0]), posting_url=GH,
                         inventory_url=BOARD, registry_entry_id="not-a-real-entry")
            result, validation, resolution = _SaveHelpers.resolution(self, proof)
            resolution = replace(resolution, ownership_attestation="chain")
            job = loaded("forged-chain")
            # A rejection or a safe ordinary outcome is acceptable; no new verification.
            try:
                enrich_jobs.save_enrichment_attempt(job, result, status="enriched",
                    identity_validation=validation, official_resolution=resolution,
                    description_update=result, description_update_trusted=True)
            except OwnershipEvidenceError:
                pass
            self.assertNotEqual((row("forged-chain") or {}).get("official_url_status"), VERIFIED)
            self.assertFalse(enrich_jobs.ownership_validated_for_save(job, resolution))
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_removed_alias_loses_authority_on_fresh_reconfirmation(self):
        def scenario():
            alias = "Acme Analytics (CA)"
            self.run_batch("alias-seed", site(**{ROOT: org_html(alternateName=[alias])}))
            self.assertIn("acme analytics ca", registry.authoritative_aliases("acme analytics"))
            # Expire recruitment only so a fresh chain is fetched while the old alias
            # would otherwise still have 28 days of validity.
            with database.get_connection() as conn:
                conn.execute(f"UPDATE {registry.TABLE} SET expires_at = ? WHERE relationship_kind = ?",
                             [T0 + timedelta(days=1), registry.KIND_RECRUITMENT])
            self.clock.now = T0 + timedelta(days=2)
            requests = self.run_batch("alias-refresh", site())
            self.assertIn(ROOT, requests)
            self.assertEqual(row("alias-refresh")["official_url_status"], VERIFIED)
            self.assertNotIn("acme analytics ca", registry.authoritative_aliases("acme analytics"))
        with_temp_database(scenario)

    def test_replaying_old_discovery_outcomes_cannot_renew_confirmation(self):
        def scenario():
            self.admit_genuine()
            previous = self.recruitment()[0]
            old_job = self.last_job
            self.clock.now = T0 + timedelta(days=31)
            registry.persist_discovery_outcomes(old_job)
            after = self.recruitment()[0]
            self.assertEqual(after["confirmed_at"], previous["confirmed_at"])
            self.assertEqual(after["expires_at"], previous["expires_at"])
            self.assertFalse(registry.is_authoritative(after))
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_expired_registry_record_cannot_transfer_new_ownership(self):
        def scenario():
            self.admit_genuine()
            self.run_batch("registry-backed", site())
            self.assertEqual(row("registry-backed")["official_url_status"], VERIFIED)
            job = loaded("new-copy")
            record = enrich_jobs.load_ownership_record("registry-backed")
            self.assertTrue(enrich_jobs.ownership_record_supports(record, job, GH))
            self.clock.now = T0 + timedelta(days=30)
            record = enrich_jobs.load_ownership_record("registry-backed")
            self.assertFalse(enrich_jobs.ownership_record_supports(record, job, GH))
            self.assertEqual(row("registry-backed")["official_url_status"], VERIFIED)
        with_temp_database(scenario)


if __name__ == "__main__":
    unittest.main()
