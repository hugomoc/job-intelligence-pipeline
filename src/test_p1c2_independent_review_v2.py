"""Independent P1c-2 revised registry boundary tests; disposable DB only."""
import pytest
from datetime import timedelta
import unittest

from src import database, employer_ownership_registry as registry, enrich_jobs
from src.enrichment import employer_careers as careers
from src.enrichment.job_identity import normalize_company_name
from src.test_enrich_jobs_official_retry import with_temp_database
from src.test_p1c1_review_corrections import found
from src.test_p1c2_ownership_registry import (
    BOARD, COMPANY, ROOT, T0, VERIFIED, RegistryCase, loaded, org_html, row, site,
)
from src.verified_posting_identity import (
    OWNERSHIP_CHAIN_BASIS, is_ats_hosted_posting,
)


class RegistryObservationOrderingTests(RegistryCase):
    """Exercise real registry admission and invalidation, not a fake clock at save."""

    def observe_confirmation(self, day, board=BOARD):
        self.clock.now = T0 + timedelta(days=day)
        key = normalize_company_name(COMPANY)
        obs = registry.open_observation(key, COMPANY)
        base = dict(company=key, company_name=COMPANY, corporate_root=ROOT,
                    corporate_url=ROOT, root_source="generated",
                    corporate_basis="A_jsonld", organization_name=COMPANY,
                    organization_aliases=[dict(key="acmedata", display="AcmeData",
                                               property="alternateName")])
        registry.record_admission(obs, dict(base, kind=registry.KIND_CORPORATE_ROOT))
        registry.record_admission(obs, dict(base, kind=registry.KIND_RECRUITMENT,
                                            basis=OWNERSHIP_CHAIN_BASIS,
                                            careers_url=board, published_destination=board))
        return obs

    def observe_contradiction(self, day):
        self.clock.now = T0 + timedelta(days=day)
        key = normalize_company_name(COMPANY)
        snapshot = registry.employer_snapshot(key)
        obs = registry.open_observation(key, COMPANY, snapshot)
        for entry in snapshot["entries"]:
            registry.record_revalidation(obs, dict(entry_id=entry["entry_id"],
                                                  employer_key=key,
                                                  outcome=registry.OUTCOME_CONTRADICTION,
                                                  reason="organization_name_mismatch"))
        return obs

    def test_delayed_positive_cannot_revive_newer_contradiction(self):
        def scenario():
            registry.persist_observations([self.observe_confirmation(0)])
            old = self.observe_confirmation(31)
            registry.persist_observations([self.observe_contradiction(32)])
            self.assertEqual({e["validity_state"] for e in self.entries()}, {"contradicted"})
            self.clock.now = T0 + timedelta(days=33)
            registry.persist_observations([old])
            self.assertEqual({e["validity_state"] for e in self.entries()}, {"contradicted"})
            self.assertIsNone(registry.authoritative_entry(self.recruitment()[0]["entry_id"]))
            self.assertEqual(registry.authoritative_aliases(normalize_company_name(COMPANY)), set())
            # A genuinely newer confirmation may restore an ordinary (not quarantined) contradiction.
            registry.persist_observations([self.observe_confirmation(34)])
            self.assertIsNotNone(registry.authoritative_entry(self.recruitment()[0]["entry_id"]))
        with_temp_database(scenario)

    def test_delayed_contradiction_cannot_overwrite_newer_confirmation(self):
        def scenario():
            registry.persist_observations([self.observe_confirmation(0)])
            old = self.observe_contradiction(31)
            registry.persist_observations([self.observe_confirmation(32)])
            self.clock.now = T0 + timedelta(days=33)
            registry.persist_observations([old])
            self.assertEqual({e["validity_state"] for e in self.entries()}, {"valid"})
            self.assertIsNotNone(registry.authoritative_entry(self.recruitment()[0]["entry_id"]))
            self.assertIn("acmedata", registry.authoritative_aliases(normalize_company_name(COMPANY)))
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_observed_root_contradiction_blocks_unexpired_root_alias(self):
        def scenario():
            self.run_batch("seed", site(**{ROOT: org_html(alternateName=["AcmeData"])}))
            key = normalize_company_name(COMPANY)
            self.assertIn("acmedata", registry.authoritative_aliases(key))
            # Force only the recruitment entry due for refresh. The root is still
            # within its TTL, but discovery actually fetches it and sees a contradiction.
            with database.get_connection() as connection:
                connection.execute(f"UPDATE {registry.TABLE} SET expires_at = ? "
                                   "WHERE relationship_kind = ?",
                                   [T0 + timedelta(days=1), registry.KIND_RECRUITMENT])
            self.clock.now = T0 + timedelta(days=2)
            requests = self.run_batch("contradiction", site(**{ROOT: org_html(name="Other Employer")}))
            self.assertIn(ROOT, requests)
            root_entry = next(e for e in self.entries() if e["relationship_kind"] == registry.KIND_CORPORATE_ROOT)
            self.assertEqual(root_entry["validity_state"], "contradicted")
            self.assertEqual(registry.authoritative_aliases(key), set())
            self.assertIsNone(registry.authoritative_entry(self.recruitment()[0]["entry_id"]))
        with_temp_database(scenario)

    @pytest.mark.grouping_off
    def test_registry_backed_non_ats_posting_cannot_verify_after_expiry(self):
        def scenario():
            board = "https://careers.acmeanalytics.com/en_US/careers/SearchJobs"
            url = "https://careers.acmeanalytics.com/en_US/careers/JobDetail/Analytics-Engineer/67112"
            self.assertFalse(is_ats_hosted_posting(url))
            registry.persist_observations([self.observe_confirmation(0, board)])
            entry = self.recruitment()[0]
            self.assertEqual(entry["scope_provider"], "host")
            claim = dict(registry.registry_proof(entry), posting_url=url, inventory_url=board)
            result, validation, resolution = found(url, provenance=claim, attestation="registry")
            self.assertTrue(validation.accepted)

            # Positive control: actual, current recruitment-host authority.
            enrich_jobs.save_enrichment_attempt(loaded("valid"), result, status="enriched",
                                                identity_validation=validation, official_resolution=resolution,
                                                description_update=result)
            self.assertEqual(row("valid")["official_url_status"], VERIFIED)

            # New record, same previously observed registry claim, but it is expired.
            self.clock.now = T0 + timedelta(days=31)
            self.assertIsNone(registry.authoritative_entry(entry["entry_id"]))
            job = loaded("expired")
            try:
                enrich_jobs.save_enrichment_attempt(job, result, status="enriched",
                                                    identity_validation=validation, official_resolution=resolution,
                                                    description_update=result)
            except ValueError:
                pass  # refusal is acceptable; an ordinary verified label is not
            self.assertNotEqual(row("expired").get("official_url_status"), VERIFIED)
            self.assertEqual(row("valid")["official_url_status"], VERIFIED)
        with_temp_database(scenario)


if __name__ == "__main__":
    unittest.main()
