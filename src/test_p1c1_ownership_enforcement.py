"""P1c-1 ownership enforcement and trust containment (offline).

Real resolver, discovery, batch, save, queue and reporting entry points over
temporary databases and mocked HTTP. No live employer, ATS, search or AI
requests. Fixtures for the December 1 cases are SYNTHETIC: the run log records
the evidence shape (statuses, URLs, diagnostics) but no response bodies were
retained, so the fetched pages below are constructed to that shape and do not
claim to reproduce the live hiringOrganization fields.
"""
from __future__ import annotations

import pytest
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from src import database, enrich_jobs
from src.enrichment import employer_careers as careers
from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats import ATS_DISCOVERY_CACHE
from src.enrichment.ats.base import OfficialJobCandidate
from src.enrichment.job_description import extract_job_description_from_html
from src.enrichment.job_identity import validate_job_identity
from src.test_enrich_jobs_official_retry import (
    DESCRIPTION, insert_attempt, insert_raw_job, mark_ownership_verified, ownership_proof,
    selected_jobs, with_temp_database,
)
from src.verified_posting_identity import (
    VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP, VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED,
)

MATCHED = resolver.OFFICIAL_MATCHED_UNVERIFIED
VERIFIED = resolver.OFFICIAL_FOUND_VERIFIED
LONG_JD = " ".join([DESCRIPTION] * 4)


def jsonld_posting(title, company, description=LONG_JD, location="Minneapolis, MN"):
    node = {"@context": "https://schema.org", "@type": "JobPosting", "title": title,
            "jobLocation": {"@type": "Place", "address": {"addressLocality": location, "addressCountry": "US"}},
            "description": description}
    if company is not None:
        node["hiringOrganization"] = {"@type": "Organization", "name": company}
    return f"<html><head><script type='application/ld+json'>{json.dumps(node)}</script></head></html>"


def organization(name, url, extra=""):
    return ("<script type='application/ld+json'>"
            + json.dumps({"@type": "Organization", "name": name, "url": url}) + "</script>" + extra)


class Web:
    """Mocked transport with redirects; records every request URL."""

    def __init__(self, pages, redirects=None, status=None):
        self.pages, self.redirects, self.status, self.requests = pages, redirects or {}, status or {}, []

    def client(self):
        def handler(request):
            url = str(request.url)
            self.requests.append(url)
            if url in self.redirects:
                return httpx.Response(301, headers={"location": self.redirects[url]}, request=request)
            if url in self.status:
                return httpx.Response(self.status[url], request=request)
            body = self.pages.get(url)
            if body is None:
                return httpx.Response(404, request=request)
            if isinstance(body, str):
                return httpx.Response(200, text=body, headers={"content-type": "text/html"}, request=request)
            return httpx.Response(200, json=body, request=request)
        return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def search_returning(urls, organic=()):
    def fake(job, _client, provider=None):
        job["public_search_trace"] = {"organic_results": [{"url": u} for u in organic]}
        return [OfficialJobCandidate(u, job["title"], resolver.ats_type_for_url(u) or "search") for u in urls]
    return fake


def run_batch(record_key, web, search_urls=(), organic=()):
    careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    jobs = [j for j in selected_jobs() if j["record_key"] == record_key]
    assert len(jobs) == 1
    with web.client() as client, \
            patch.object(resolver, "search_candidates", side_effect=search_returning(search_urls, organic)), \
            patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
        return enrich_jobs.process_enrichment_batch(jobs, client)


def attempt(record_key):
    with database.get_connection() as connection:
        cursor = connection.execute("SELECT * FROM job_enrichment_attempts WHERE record_key = ?", [record_key])
        names = [c[0] for c in cursor.description]
        row = cursor.fetchone()
    return dict(zip(names, row)) if row else {}


def description(record_key):
    with database.get_connection() as connection:
        return connection.execute("SELECT description FROM raw_jobs WHERE record_key = ?",
                                  [record_key]).fetchone()[0] or ""


# --------------------------------------------------------------------------- Endeavor Air
# Observed Dec 1: LinkedIn 4494949646 -> HTTP 429; search found the iCIMS posting;
# generated root endeavorair.com -> 301 -> corporate home with no organization
# data; iCIMS in_iframe view returned a complete JSON-LD description; identity
# accepted; FOUND_VERIFIED + verified icims:5774 assigned and the JD scored 95%.
END_LINKEDIN = "https://www.linkedin.com/jobs/view/4494949646/"
END_POST = "https://careers-endeavorair.icims.com/jobs/5774/analytics-engineer/job"
END_IFRAME = END_POST + "?in_iframe=1"
END_ROOT = "https://endeavorair.com/"
END_HOME = "https://www.endeavorair.com/content/endeavor-air/en_us/home.html"
END_CAREERS = "https://careers-endeavorair.icims.com/jobs/search?ss=1"


def endeavor_web(company="Endeavor Air", *, owned=False):
    pages = {
        END_POST: "<html><head><title>Analytics Engineer</title></head><body>Apply</body></html>",  # incomplete
        END_IFRAME: jsonld_posting("Analytics Engineer", company),
        END_HOME: "<html><title>Endeavor Air</title></html>",  # organization_data_missing
    }
    if owned:
        # Synthetic independent chain: structured organization data on the
        # generated root's final host and a published link to the exact tenant.
        pages[END_HOME] = organization("Endeavor Air", "https://www.endeavorair.com/",
                                       f"<a href='{END_CAREERS}'>Careers</a>")
        pages[END_CAREERS] = f"<title>Jobs</title><a href='{END_POST}'>Analytics Engineer</a>"
    return Web(pages, redirects={END_ROOT: END_HOME}, status={END_LINKEDIN: 429})


def seed_endeavor():
    insert_raw_job("endeavor", source="linkedin", title="Analytics Engineer", company_name="Endeavor Air",
                   location="Minneapolis, MN", apply_url=END_LINKEDIN)


class EndeavorAirRegression(unittest.TestCase):
    def test_exact_ats_company_is_a_matched_posting_not_a_verification(self):
        def scenario():
            seed_endeavor()
            summary = run_batch("endeavor", endeavor_web(), search_urls=[END_POST])
            row, outcome = attempt("endeavor"), summary.source_outcomes["linkedin"]
            self.assertGreaterEqual(len(description("endeavor").split()), 300)        # complete JD retained
            self.assertEqual(row["official_url_status"], MATCHED)
            self.assertIsNone(row["official_job_url"])
            self.assertEqual(row["final_url"], END_IFRAME)
            self.assertEqual(row["description_source"], enrich_jobs.DESCRIPTION_SOURCE_MATCHED_UNVERIFIED)
            self.assertNotEqual(row["verified_posting_key_source"], VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP)
            self.assertNotEqual(row["verified_posting_key_trust"], "trusted")
            self.assertEqual(enrich_jobs.ownership_grade_verified_key(row), "")
            self.assertEqual((outcome["newly_recovered_complete"], outcome["newly_matched"],
                              outcome["newly_verified"]), (1, 1, 0))
            # Ordinary scoring eligibility is preserved (source is not an aggregator).
            from src.ui.job_visibility import is_assessment_eligible_job
            self.assertTrue(is_assessment_eligible_job(dict(row, source="linkedin",
                                                            description=description("endeavor"))))
        with_temp_database(scenario)

    def test_missing_or_conflicting_ats_company_rejects_the_description(self):
        for company in (None, "Delta Air Lines"):
            def scenario():
                seed_endeavor()
                summary = run_batch("endeavor", endeavor_web(company), search_urls=[END_POST])
                row = attempt("endeavor")
                self.assertEqual(description("endeavor"), "", company)
                self.assertNotIn(row.get("official_url_status"), {MATCHED, VERIFIED}, company)
                self.assertEqual(summary.source_outcomes["linkedin"]["newly_matched"], 0)
            with_temp_database(scenario)

    def test_independently_qualified_ownership_preserves_official_verification(self):
        def scenario():
            seed_endeavor()
            summary = run_batch("endeavor", endeavor_web(owned=True))
            row = attempt("endeavor")
            self.assertEqual(row["official_url_status"], VERIFIED, row["official_url_validation_reason"])
            self.assertEqual(row["official_url_source"], "employer")
            self.assertEqual(row["verified_posting_key_source"], VERIFIED_KEY_SOURCE_EMPLOYER_OWNERSHIP)
            self.assertEqual(summary.source_outcomes["linkedin"]["newly_verified"], 1)
            self.assertEqual(summary.source_outcomes["linkedin"]["newly_matched"], 0)
        with_temp_database(scenario)


# --------------------------------------------------------------------------- Horizon Hobby
# Observed Dec 1: corporate home organization_data_missing; the search-found
# third-party profile interviewos.ai/companies/horizon-hobby was brand-confirmed
# (root_source=search_lead); its careers link redirected (302) to UKG/UltiPro;
# the careers relationship was rejected.
HZ_ROOT, HZ_HOME = "https://horizonhobby.com/", "https://www.horizonhobby.com/"
HZ_PROFILE = "https://interviewos.ai/companies/horizon-hobby"
HZ_LINK = HZ_PROFILE + "/r/67783208-7165-485c-8c36-5331c0ae40ac"
HZ_ULTIPRO = ("https://recruiting.ultipro.com/HOR1005/JobBoard/"
              "1e0e1ed9-90e0-3f93-f7ee-8b0a223db196/OpportunityDetail")
HZ_BOARD = "https://job-boards.greenhouse.io/horizonhobby"
HZ_POST = HZ_BOARD + "/jobs/4242"


def horizon_web(link_target):
    pages = {
        HZ_HOME: "<title>Horizon Hobby</title>",
        HZ_PROFILE: organization("Horizon Hobby", HZ_PROFILE, f"<a href='{HZ_LINK}'>Careers</a>"),
        HZ_ULTIPRO: "<title>Opportunity</title><p>Data Engineer</p>",
        HZ_BOARD: "<title>Horizon Hobby Jobs</title>",  # branded: the relationship check passes
        "https://boards-api.greenhouse.io/v1/boards/horizonhobby/jobs?content=true":
            {"jobs": [{"id": 4242, "title": "Data Engineer", "absolute_url": HZ_POST}]},
        HZ_POST: jsonld_posting("Data Engineer", "Horizon Hobby", location="Champaign, IL"),
    }
    return Web(pages, redirects={HZ_ROOT: HZ_HOME, HZ_LINK: link_target})


def horizon_job():
    return {"record_key": "horizon", "source": "linkedin", "title": "Data Engineer",
            "company_name": "Horizon Hobby", "location": "Champaign, IL",
            "apply_url": "https://www.linkedin.com/jobs/view/4494684293/"}


class HorizonHobbyRegression(unittest.TestCase):
    def resolve(self, web, search_urls=()):
        careers.CAREERS_CACHE.clear()
        ATS_DISCOVERY_CACHE.clear()
        job = horizon_job()
        with web.client() as client, \
                patch.object(resolver, "search_candidates",
                             side_effect=search_returning(search_urls, organic=[HZ_PROFILE])), \
                patch.object(resolver, "discover_ats_candidates", return_value=[]), \
                patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
            return resolver.resolve_official_job(job, client), job

    def assert_no_trust_from_chain(self, result, job):
        events = [e.get("reason") for e in job.get("employer_discovery_trace", [])]
        self.assertIn("corporate_brand_confirmed", events)        # third-party profile passed the brand rule
        self.assertNotEqual(result.status, VERIFIED)
        self.assertIsNone(result.official_job_url)
        self.assertFalse(careers.CAREERS_CACHE, "employer proof cached from a search-dependent chain")
        self.assertNotEqual(getattr(result, "ownership_attestation", None), "chain")
        self.assertFalse(any(t.get("official_url_source") == "employer"
                             for t in job.get("candidate_validation_trace", [])))

    def test_observed_shape_profile_to_ultipro_confers_nothing(self):
        result, job = self.resolve(horizon_web(HZ_ULTIPRO))
        self.assert_no_trust_from_chain(result, job)

    def test_profile_linking_a_supported_ats_still_confers_no_ownership(self):
        # Stronger variant: matching structured data AND a link to a real tenant.
        result, job = self.resolve(horizon_web(HZ_BOARD))
        self.assert_no_trust_from_chain(result, job)
        self.assertTrue(any(e.get("reason") == "ats_tenant_ownership_not_attested"
                            for e in job["employer_discovery_trace"]))
        # The same posting found by search can still be a matched description.
        result, job = self.resolve(horizon_web(HZ_BOARD), search_urls=[HZ_POST])
        self.assertEqual(result.status, MATCHED)
        self.assert_no_trust_from_chain(result, job)


# --------------------------------------------------------------------------- careers cache
ACME_ROOT = "https://acmeanalytics.com/"
ACME_BOARD = "https://job-boards.greenhouse.io/acmeanalytics"
ACME_API = "https://boards-api.greenhouse.io/v1/boards/acmeanalytics/jobs?content=true"


def acme_web():
    return Web({
        ACME_ROOT: organization("Acme Analytics", ACME_ROOT, f"<a href='{ACME_BOARD}'>Careers</a>"),
        ACME_BOARD: "<title>Jobs</title>",
        ACME_API: {"jobs": [{"id": 1, "title": "Senior Data Engineer", "absolute_url": ACME_BOARD + "/jobs/1"},
                            {"id": 2, "title": "Analytics Engineer", "absolute_url": ACME_BOARD + "/jobs/2"}]},
        ACME_BOARD + "/jobs/1": jsonld_posting("Senior Data Engineer", "Acme Analytics", location="Remote"),
        ACME_BOARD + "/jobs/2": jsonld_posting("Analytics Engineer", "Acme Analytics", location="Remote"),
        "https://job-boards.greenhouse.io/acmeother/jobs/9": jsonld_posting(
            "Analytics Engineer", "Acme Analytics", location="Remote"),
    })


def acme_job(title):
    return {"record_key": title, "source": "linkedin", "title": title, "company_name": "Acme Analytics",
            "location": "Remote, US", "apply_url": "https://www.linkedin.com/jobs/view/1/"}


class CareersCacheTests(unittest.TestCase):
    def resolve(self, web, job, search_urls=()):
        with web.client() as client, \
                patch.object(resolver, "search_candidates", side_effect=search_returning(search_urls)), \
                patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
            return resolver.resolve_official_job(job, client)

    def setUp(self):
        careers.CAREERS_CACHE.clear()
        ATS_DISCOVERY_CACHE.clear()

    def test_chain_proven_employer_is_reused_without_refetching_and_lifetime_is_unchanged(self):
        self.assertEqual(careers.CACHE_TTL_SECONDS, 6 * 60 * 60)
        web = acme_web()
        first = self.resolve(web, acme_job("Senior Data Engineer"))
        self.assertEqual((first.status, first.ownership_attestation), (VERIFIED, "chain"))
        self.assertEqual(careers.CAREERS_CACHE["acme analytics"][1]["root_source"], "generated")
        web.requests.clear()
        second = self.resolve(web, acme_job("Analytics Engineer"))
        self.assertEqual(second.status, VERIFIED)
        self.assertNotIn(ACME_ROOT, web.requests)              # attested chain reused, root not refetched
        self.assertEqual(second.official_job_url, ACME_BOARD + "/jobs/2")

    def test_guessed_tenant_verification_cannot_populate_the_cache(self):
        web = Web({ACME_API: acme_web().pages[ACME_API],
                   ACME_BOARD + "/jobs/1": acme_web().pages[ACME_BOARD + "/jobs/1"]})
        result = self.resolve(web, acme_job("Senior Data Engineer"))
        self.assertEqual(result.status, MATCHED)
        self.assertFalse(careers.CAREERS_CACHE)
        legacy = dict(acme_job("x"), official_job_url=ACME_BOARD + "/jobs/1", official_url_status=VERIFIED,
                      official_url_source="employer", official_resolved_company="Acme Analytics",
                      verified_posting_key="greenhouse:1", verified_posting_key_trust="trusted",
                      verified_posting_key_source=VERIFIED_KEY_SOURCE_OFFICIAL_FOUND_VERIFIED)
        self.assertIsNone(careers.remember_verified_careers(legacy))   # inherited 'employer' label
        self.assertFalse(careers.CAREERS_CACHE)

    def test_cached_proof_cannot_authorize_a_posting_on_a_different_tenant(self):
        web = acme_web()
        self.assertEqual(self.resolve(web, acme_job("Senior Data Engineer")).status, VERIFIED)
        other = "https://job-boards.greenhouse.io/acmeother/jobs/9"
        # Remove the owned tenant's copy so only the unproven tenant can match.
        del web.pages[ACME_BOARD + "/jobs/2"]
        web.pages[ACME_API] = {"jobs": []}
        result = self.resolve(web, acme_job("Analytics Engineer"), search_urls=[other])
        self.assertEqual(result.status, MATCHED)
        self.assertIsNone(result.official_job_url)
        self.assertEqual(result.description_result.final_url, other)


# --------------------------------------------------------------------------- queue priority
from src.test_enrichment_recovery import NOW, OLD, job as plan_job, plan, retry  # noqa: E402


def complete_matched(key, when=OLD):
    return retry(key, full=True, status=MATCHED, when=when)


class PriorityTests(unittest.TestCase):
    def test_complete_matched_jobs_cannot_displace_unresolved_jobs(self):
        unresolved = [plan_job(f"u{n}") for n in range(26)]
        selected, _ = plan(unresolved + [complete_matched(f"m{n}") for n in range(3)])
        self.assertEqual(len(selected), 25)
        self.assertFalse([j for j in selected if j["record_key"].startswith("m")])

    def test_complete_matched_jobs_use_only_remaining_slots_and_keep_other_order(self):
        unresolved = [plan_job(f"u{n}") for n in range(20)] + [retry(f"r{n}") for n in range(2)]
        alone, _ = plan(list(unresolved))
        mixed, _ = plan([complete_matched("m0")] + unresolved + [complete_matched("m1")])
        keys = [j["record_key"] for j in mixed]
        self.assertEqual(keys[:len(alone)], [j["record_key"] for j in alone])   # unchanged order
        self.assertEqual(sorted(keys[len(alone):]), ["m0", "m1"])            # backfill only

    def test_matched_retry_respects_the_existing_cooldown(self):
        selected, stats = plan([complete_matched("recent", when=NOW - timedelta(days=1))])
        self.assertEqual(selected, [])
        self.assertEqual(enrich_jobs.OFFICIAL_RETRY_COOLDOWN_DAYS, 7)
        selected, _ = plan([complete_matched("due", when=NOW - timedelta(days=8))])
        self.assertEqual([j["record_key"] for j in selected], ["due"])

    @pytest.mark.grouping_off
    def test_load_jobs_to_enrich_backfills_complete_matched_jobs_last(self):
        def scenario():
            old = datetime.now(timezone.utc) - timedelta(days=30)
            for key in ("u1", "u2"):
                insert_raw_job(key, source="linkedin", title="Senior Data Engineer", company_name="Acme",
                               description="Short alert", apply_url=f"https://www.linkedin.com/jobs/view/{key}/")
                insert_attempt(key, source="linkedin", status="blocked", official_status="OFFICIAL_NOT_FOUND",
                               official_resolved_at=old, attempted_at=old)
            for key in ("m1", "m2"):   # inserted last -> newest, would otherwise sort first
                # Aggregator alerts: complete matched jobs stay eligible for an ownership retry.
                insert_raw_job(key, source="glassdoor", title="Senior Data Engineer", company_name="Acme",
                               description=DESCRIPTION,
                               apply_url=f"https://www.glassdoor.com/job-listing/index.htm?jl={key}")
                insert_attempt(key, source="glassdoor", status="enriched", official_status=MATCHED,
                               official_resolved_at=old, attempted_at=old)
            load = lambda limit: [j["record_key"] for j in enrich_jobs.load_jobs_to_enrich(  # noqa: E731
                limit=limit, minimum_words=40, source=None, retry_failed=True, force=False)]
            self.assertEqual(sorted(load(2)), ["u1", "u2"])
            three = load(3)
            self.assertEqual(sorted(three[:2]), ["u1", "u2"])
            self.assertIn(three[2], {"m1", "m2"})
        with_temp_database(scenario)


# --------------------------------------------------------------------------- counters
P1C_GH = "https://job-boards.greenhouse.io/acmeanalytics/jobs/101"


def fetched(company="Acme Analytics"):
    return extract_job_description_from_html(P1C_GH, P1C_GH, 200, jsonld_posting(
        "Senior Data Engineer", company, location="Remote"))


def resolution(status, result, *, attested=False):
    if attested:   # P1c-2 4C: the chain is admitted, as discovery does before a save
        from src.test_enrich_jobs_official_retry import admit_chain_to_registry
        admit_chain_to_registry(ownership_proof("Acme Analytics", "https://job-boards.greenhouse.io/acmeanalytics",
                                                P1C_GH), "Acme Analytics")
    identity = validate_job_identity(original_title="Senior Data Engineer", original_company="Acme Analytics",
                                     resolved_title=result.resolved_title, resolved_company=result.resolved_company,
                                     original_location="Remote", resolved_location=result.resolved_location)
    return resolver.OfficialJobResolutionResult(
        status=status, official_job_url=P1C_GH if status == VERIFIED else None,
        official_url_source="employer" if attested else "greenhouse",
        official_url_resolved_at=datetime.now(timezone.utc), official_url_confidence=identity.confidence,
        official_url_validation_reason=identity.reason, resolved_title=result.resolved_title,
        resolved_company=result.resolved_company, resolved_location=result.resolved_location,
        description_result=result, identity_validation=identity,
        employer_provenance=(ownership_proof("Acme Analytics", "https://job-boards.greenhouse.io/acmeanalytics",
                                             P1C_GH) if attested else None),
        ownership_attestation="chain" if attested else None)


def counter_job(key="c"):
    insert_raw_job(key, source="glassdoor", title="Senior Data Engineer", company_name="Acme Analytics",
                   apply_url=f"https://www.glassdoor.com/job-listing/index.htm?jl={key}")
    return [j for j in selected_jobs() if j["record_key"] == key][0]


def save(job, res, update=True):
    return enrich_jobs.save_enrichment_attempt(job=job, result=res.description_result, status="enriched",
                                               identity_validation=res.identity_validation, official_resolution=res,
                                               description_update=res.description_result if update else None)


class CounterTests(unittest.TestCase):
    def test_matched_counts_once_then_genuine_verification_counts_once(self):
        def scenario():
            job = counter_job()
            first = save(job, resolution(MATCHED, fetched()))
            self.assertEqual((first.newly_matched, first.newly_verified), (True, False))
            self.assertTrue(first.newly_recovered_complete)
            repeat = save(dict(job, official_url_status=MATCHED), resolution(MATCHED, fetched()))
            self.assertEqual((repeat.newly_matched, repeat.newly_verified), (False, False))
            verified = save(job, resolution(VERIFIED, fetched(), attested=True), update=False)
            self.assertEqual((verified.newly_matched, verified.newly_verified), (False, True))
            self.assertFalse(verified.description_updated)            # verification without a description update
            again = save(dict(job, **{k: attempt("c")[k] for k in (
                "official_url_status", "official_job_url", "verified_posting_key",
                "verified_posting_key_source", "verified_posting_key_trust")}),
                resolution(VERIFIED, fetched(), attested=True), update=False)
            self.assertEqual((again.newly_matched, again.newly_verified), (False, False))
        with_temp_database(scenario)

    def test_rejected_matched_write_earns_no_credit_and_changes_nothing(self):
        def scenario():
            job = counter_job()
            with self.assertRaises(ValueError):
                save(job, resolution(MATCHED, fetched(company="Vida Health")))
            self.assertEqual(attempt("c"), {})
            self.assertEqual(description("c"), "")
        with_temp_database(scenario)

    def test_per_source_newly_matched_reconciles_with_batch_totals(self):
        def scenario():
            jobs = [counter_job(k) for k in ("a", "b", "rejected")]
            outcomes = {"a": resolution(MATCHED, fetched()), "b": resolution(MATCHED, fetched()),
                        "rejected": resolution(MATCHED, fetched(company="Vida Health"))}

            def processor(job, client, **kwargs):
                res = outcomes[job["record_key"]]
                return enrich_jobs.EnrichmentProcessingResult(
                    result=res.description_result, stored_status="enriched", stored_error=None,
                    identity_validation=res.identity_validation, official_resolution=res, updated=False,
                    pending_description=res.description_result)
            with patch.object(enrich_jobs, "process_enrichment_job", side_effect=processor):
                summary = enrich_jobs.process_enrichment_batch(jobs, client=object())
            counts = summary.source_outcomes["glassdoor"]
            self.assertEqual((counts["jobs_processed"], counts["newly_matched"], counts["newly_verified"]), (3, 2, 0))
            self.assertEqual(summary.persistence_error, 1)
            self.assertEqual(sum(c["descriptions_updated"] for c in summary.source_outcomes.values()),
                             summary.descriptions_updated)
            self.assertTrue(any("newly matched (not verified) 2" in line for line in summary.log_lines))
        with_temp_database(scenario)


# --------------------------------------------------------------------------- history
class HistoryTests(unittest.TestCase):
    def test_stored_verification_is_not_demoted_or_rewritten_by_a_matched_result(self):
        def scenario():
            insert_raw_job("legacy", source="linkedin", title="Senior Data Engineer", company_name="Acme Analytics",
                           apply_url="https://www.linkedin.com/jobs/view/7/")
            insert_attempt("legacy", source="linkedin", status="enriched", official_status=VERIFIED,
                           official_url=P1C_GH, verified_posting_key="greenhouse:101",
                           official_resolved_company="Acme Analytics")
            before = attempt("legacy")
            job = [j for j in selected_jobs(  # the row is FOUND_VERIFIED; load it explicitly
            ) if j["record_key"] == "legacy"] or [dict(before, record_key="legacy", source="linkedin",
                                                         title="Senior Data Engineer", company_name="Acme Analytics")]
            outcome = save(job[0], resolution(MATCHED, fetched()))
            after = attempt("legacy")
            for field in ("official_url_status", "official_job_url", "official_url_source", "verified_posting_key",
                          "verified_posting_key_source", "verified_posting_key_trust"):
                self.assertEqual(after[field], before[field], field)
            self.assertEqual((outcome.newly_matched, outcome.newly_verified), (False, False))
        with_temp_database(scenario)

    def test_legacy_verified_record_is_not_a_reuse_or_cache_authority(self):
        def scenario():
            insert_raw_job("legacy", source="linkedin", title="Senior Data Engineer", company_name="Acme Analytics",
                           description=DESCRIPTION, apply_url="https://www.linkedin.com/jobs/view/7/")
            insert_attempt("legacy", source="linkedin", status="enriched", official_status=VERIFIED,
                           official_url=P1C_GH, verified_posting_key="greenhouse:101",
                           official_resolved_company="Acme Analytics", official_resolved_title="Senior Data Engineer")
            candidates = enrich_jobs.load_verified_reuse_candidates(minimum_words=40)
            self.assertEqual([enrich_jobs.ownership_grade_verified_key(c) for c in candidates], [""])
            mark_ownership_verified("legacy")
            candidates = enrich_jobs.load_verified_reuse_candidates(minimum_words=40)
            self.assertEqual([enrich_jobs.ownership_grade_verified_key(c) for c in candidates], ["greenhouse:101"])
        with_temp_database(scenario)


# --------------------------------------------------------------------------- consumers
class ConsumerTests(unittest.TestCase):
    def test_matched_aggregator_job_stays_in_pending_verification(self):
        from src.test_pending_verification import NOW as PNOW, snapshot_row
        from src.ui.pending_verification import pending_verification_rows
        row = snapshot_row("matched", official_url_status=MATCHED, official_url_resolved_at=PNOW,
                           enrichment_status="enriched", description_state="FULL_JD")
        with patch.object(resolver, "search_candidates", side_effect=AssertionError("No search allowed")):
            rows = pending_verification_rows([row], [], now=PNOW)
        self.assertEqual([r["record_key"] for r in rows], ["matched"])

    def test_drain_report_counts_matched_separately_from_official_resolved(self):
        from src import drain_enrichment_backlog as drain
        inventory = [{"record_key": k, "title": "Data Engineer", "company_name": "Example", "attempt_count": 0,
                      "previous_status": None, "description_state": "NEEDS_ENRICHMENT",
                      "needs_description_enrichment": True, "needs_official_resolution": True}
                     for k in ("matched", "verified")]
        statuses = {"matched": MATCHED, "verified": VERIFIED}
        done = set()
        connection = SimpleNamespace(execute=lambda query, params: SimpleNamespace(
            fetchone=lambda: (1,) if params[0] in done else None))
        manager = unittest.mock.MagicMock()
        manager.__enter__.return_value = connection

        def processor(job, client):
            done.add(job["record_key"])
            return SimpleNamespace(stored_status="enriched", updated=True, stored_error=None, identity_validation=None,
                                   official_resolution=SimpleNamespace(status=statuses[job["record_key"]]),
                                   result=SimpleNamespace(http_status=200, word_count=300))
        with patch.object(drain, "get_connection", return_value=manager), \
                patch.object(drain, "prepare_verified_candidate_metadata_before_queue",
                             return_value={"offline_reused": 0}), \
                patch("src.enrichment.employer_careers.discover_employer_candidates", return_value=[]):
            report = drain.drain(None, loader=lambda: [dict(j) for j in inventory if j["record_key"] not in done],
                                 processor=processor, emit=lambda text: None, sleeper=lambda seconds: None)
        self.assertEqual((report["official_resolved"], report["official_matched_unverified"]), (1, 1))


if __name__ == "__main__":
    unittest.main()
