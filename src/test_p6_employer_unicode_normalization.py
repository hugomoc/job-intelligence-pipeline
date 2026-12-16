"""P6: employer-name comparison ignores Unicode diacritics ("ŌURA" == "Oura").

The identity check's company similarity accepted the Greenhouse-reported
"ŌURA" for the alert's "Oura" (0.889 >= 0.82), but the exact ATS company rule
(ats_company_agrees) compared "o ura" with "oura" and rejected the posting.
Only the comparison changes: stored keys, ownership, provenance, posting and
requisition identity, title and location validation are unchanged. Offline.
"""
from __future__ import annotations

import json
import unicodedata
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest

from src.enrich_jobs import registry_company_agrees
from src.enrichment import official_job_resolver as official_resolver
from src.enrichment.ats.base import OfficialJobCandidate, company_slug_candidates
from src.enrichment.job_description import extract_job_description_from_html
from src.enrichment.job_identity import (
    employer_name_comparison_key, employer_names_equivalent, normalize_company_name, similarity,
    validate_job_identity,
)
from src.enrichment.official_job_resolver import (
    OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED, official_verification_eligible, resolve_official_job,
)
from src.verified_posting_identity import ats_company_agrees

COMPOSED = "ŌURA"           # Ō as one code point (as published by the ATS)
DECOMPOSED = "ŌURA"        # O + combining macron
assert unicodedata.normalize("NFC", DECOMPOSED) == COMPOSED

ALERT_COMPANY = "Oura"
MARKETING = "Senior Data Engineer, Marketing"
SUPPLY_CHAIN = "Senior Data Engineer, Supply Chain"
MARKETING_REQ, SUPPLY_CHAIN_REQ = "4545932009", "4547314009"
SLUG = company_slug_candidates(ALERT_COMPANY)[0]
GH_API = f"https://boards-api.greenhouse.io/v1/boards/{SLUG}/jobs?content=true"
GH_POST = f"https://job-boards.greenhouse.io/{SLUG}/jobs/{MARKETING_REQ}"
DESCRIPTION = " ".join(
    "Responsibilities include building reliable batch and streaming data pipelines, modelling marketing "
    "and product data in the warehouse, partnering with analytics and data science teams, and owning "
    "data quality. Requirements include Python, SQL, Spark, Airflow and cloud data platforms."
    for _ in range(12))


def ats_result(company, source="greenhouse_job_board_api", conflict=False):
    return SimpleNamespace(resolved_company=company, resolved_company_source=source,
                           company_evidence_conflict=conflict)


# ---------------------------------------------------------------- comparison
@pytest.mark.parametrize("left,right", [
    (COMPOSED, ALERT_COMPANY),            # ŌURA vs Oura
    (ALERT_COMPANY, COMPOSED),            # reverse
    ("ōura", "OURA"), ("ŌURA", "oura"), ("Ōura", "oUrA"),   # case variations
    (COMPOSED, DECOMPOSED), (DECOMPOSED, ALERT_COMPANY),     # composed / decomposed
    ("Ōura, Inc.", "Oura"),               # legal suffix handling unchanged
    ("Société Générale", "SOCIETE GENERALE"), ("Nestlé", "Nestle"),
])
def test_unicode_equivalent_employer_names_compare_equal(left, right):
    assert employer_names_equivalent(left, right)
    assert employer_names_equivalent(right, left)


@pytest.mark.parametrize("left,right", [
    (COMPOSED, "Aura"), (ALERT_COMPANY, "Ourabox"), (ALERT_COMPANY, "Oura Ring Health"),
    ("Vatica Health", "Vida Health"), (ALERT_COMPANY, ""), ("", ""), (None, None),
])
def test_unrelated_or_missing_employers_remain_different(left, right):
    assert not employer_names_equivalent(left, right)


@pytest.mark.parametrize("name", ["Acme Analytics", "Acme Analytics, Inc.", "AT&T", "Procter & Gamble Co.",
                                  "O Ura", "  Data   Corp  ", "ACME-LABS LLC"])
def test_names_without_combining_marks_keep_their_existing_key(name):
    assert employer_name_comparison_key(name) == normalize_company_name(name)


def test_stored_and_discovery_keys_are_not_changed():
    # normalize_company_name keeps producing the same keys (registry, proofs, caches,
    # discovery tokens); only comparisons use the diacritic-insensitive form.
    assert normalize_company_name(COMPOSED) == "o ura"
    assert company_slug_candidates(COMPOSED) == [unicodedata.normalize("NFKD", "ōura")]
    assert employer_name_comparison_key(COMPOSED) == "oura"


# ------------------------------------------------- exact ATS company rule
def test_exact_ats_company_rule_accepts_diacritic_spelling_in_both_directions():
    assert ats_company_agrees(ALERT_COMPANY, ats_result(COMPOSED))
    assert ats_company_agrees(COMPOSED, ats_result(ALERT_COMPANY))
    assert ats_company_agrees("oura", ats_result(DECOMPOSED))
    assert registry_company_agrees({"company_name": ALERT_COMPANY}, ats_result(COMPOSED))


def test_exact_ats_company_rule_keeps_its_other_requirements():
    assert ats_company_agrees("Acme Analytics", ats_result("Acme Analytics, Inc."))   # unchanged exact match
    assert ats_company_agrees("O Ura", ats_result(COMPOSED))                          # pre-existing equal keys
    assert not ats_company_agrees(ALERT_COMPANY, ats_result("Aura"))
    assert not ats_company_agrees("Vatica Health", ats_result("Vida Health"))
    assert not ats_company_agrees(ALERT_COMPANY, ats_result(COMPOSED, conflict=True))
    assert not ats_company_agrees(ALERT_COMPANY, ats_result(COMPOSED, source="search_result"))
    assert not ats_company_agrees(ALERT_COMPANY, ats_result(None))
    assert not ats_company_agrees(None, ats_result(COMPOSED))
    # Aliases remain registry keys, matched exactly.
    assert ats_company_agrees("Acme", ats_result("Acme Data Group"), aliases={"acme data group"})
    assert not ats_company_agrees("Acme", ats_result("Acme Data Group"), aliases={"acme data"})


# --------------------------------------------------------- identity check
def test_identity_company_similarity_no_longer_penalises_diacritics():
    before = similarity(normalize_company_name(ALERT_COMPANY), normalize_company_name(COMPOSED))
    assert before == pytest.approx(0.8889, abs=1e-4)
    result = validate_job_identity(MARKETING, ALERT_COMPANY, MARKETING, COMPOSED, "Remote - US", "Remote - US")
    assert result.accepted and result.company_similarity == 1.0


@pytest.mark.parametrize("left,right", [("Acme Analytics", "Acme Analytics LLC"), ("Vatica Health", "Vida Health"),
                                        ("Oura", "Aura"), ("O Ura", COMPOSED)])
def test_identity_company_similarity_is_unchanged_or_higher(left, right):
    before = similarity(normalize_company_name(left), normalize_company_name(right))
    after = validate_job_identity(MARKETING, left, MARKETING, right).company_similarity
    assert after == pytest.approx(round(before, 4)) or "̄" in unicodedata.normalize("NFKD", left + right)
    assert after >= round(before, 4)


def test_unicode_equivalent_employer_with_conflicting_title_is_rejected():
    result = validate_job_identity(MARKETING, ALERT_COMPANY, "Registered Nurse", COMPOSED)
    assert not result.accepted and "title mismatch" in result.reason


def test_unicode_equivalent_employer_with_conflicting_posting_key_is_rejected():
    # Without a usable company the only route is exact posting proof; a different
    # requisition is never that proof.
    result = validate_job_identity(MARKETING, None, MARKETING, COMPOSED,
                                   trusted_original_posting_key=f"greenhouse:{SUPPLY_CHAIN_REQ}",
                                   resolved_posting_key=f"greenhouse:{MARKETING_REQ}")
    assert not result.accepted and "independent same-posting proof unavailable" in result.reason


# ------------------------------------------- offline resolver (Dec 14 case)
def posting_html(*, title=MARKETING, company=COMPOSED, identifier=MARKETING_REQ):
    node = {"@context": "https://schema.org", "@type": "JobPosting", "title": title,
            "identifier": {"@type": "PropertyValue", "value": identifier},
            "jobLocation": {"@type": "Place", "address": {"addressLocality": "Remote", "addressCountry": "US"}},
            "description": DESCRIPTION}
    if company is not None:
        node["hiringOrganization"] = {"@type": "Organization", "name": company}
    return f"<html><head><script type='application/ld+json'>{json.dumps(node)}</script></head></html>"


def resolve(post_html, *, job_title=MARKETING, company_name=ALERT_COMPANY, **job_fields):
    """Guessed Greenhouse tenant with one posting; corporate roots and search find nothing."""
    from src.enrichment import employer_careers
    from src.enrichment.ats import ATS_DISCOVERY_CACHE
    employer_careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    routes = {GH_API: {"jobs": [{"id": int(MARKETING_REQ), "title": job_title, "absolute_url": GH_POST,
                                 "location": {"name": "Remote - US"}}]},
              GH_POST: post_html}
    requests = []

    def handler(request):
        requests.append(str(request.url))
        body = routes.get(str(request.url))
        if body is None:
            return httpx.Response(404, request=request)
        if isinstance(body, str):
            return httpx.Response(200, text=body, headers={"content-type": "text/html"}, request=request)
        return httpx.Response(200, json=body, request=request)

    job = {"record_key": "p6", "source": "linkedin", "title": job_title, "company_name": company_name,
           "location": "Remote - US", "apply_url": "https://www.linkedin.com/jobs/view/4400000006/", **job_fields}
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client, \
            patch.object(official_resolver, "search_candidates", return_value=[]), \
            patch.object(official_resolver, "fetch_dynamic_job_description", return_value=None):
        result = resolve_official_job(job, client)
    assert GH_API in requests and all(url.startswith("https://") for url in requests)
    trace = [entry for entry in job.get("candidate_validation_trace", []) if entry["url"] == GH_POST]
    return result, trace


def test_oura_posting_reaches_downstream_validation_as_matched_not_verified():
    result, trace = resolve(posting_html())
    assert trace and trace[0]["accepted"], trace
    # The company rule no longer rejects it; ownership is still not attested.
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED
    assert result.status != OFFICIAL_FOUND_VERIFIED
    assert result.official_job_url is None
    assert not result.employer_provenance
    assert result.description_result is not None and result.description_result.final_url == GH_POST
    assert result.description_result.resolved_company == COMPOSED   # original spelling preserved


def test_unicode_equivalence_does_not_establish_ownership():
    fetched = extract_job_description_from_html(GH_POST, GH_POST, 200, posting_html())
    candidate = OfficialJobCandidate(GH_POST, MARKETING, "greenhouse", title=MARKETING, company=ALERT_COMPANY,
                                     location="Remote - US", job_id=MARKETING_REQ)
    assert ats_company_agrees(ALERT_COMPANY, fetched)
    assert not official_verification_eligible(candidate, fetched, ALERT_COMPANY)


def test_unicode_equivalent_employer_with_conflicting_title_is_not_matched():
    result, trace = resolve(posting_html(title="Registered Nurse"))
    assert result.status not in (OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED)
    assert result.description_result is None
    assert not trace or not trace[0]["accepted"]


def test_unicode_equivalent_employer_with_conflicting_requisition_is_not_matched():
    # The job's known employer requisition is the Supply Chain posting; the fetched
    # ŌURA posting is the Marketing requisition (existing requisition-conflict rule).
    result, trace = resolve(posting_html(), original_requisition_id=SUPPLY_CHAIN_REQ)
    assert result.status not in (OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED)
    assert result.description_result is None
    assert not trace or not trace[0]["accepted"]


def test_unrelated_ats_company_is_still_rejected():
    # Dissimilar: rejected by the identity check's company similarity (0.75 < 0.82).
    result, trace = resolve(posting_html(company="Aura"))
    assert result.status not in (OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED)
    assert trace and not trace[0]["accepted"] and "company mismatch" in trace[0]["reason"]
    # Similar but different (0.89 passes the fuzzy check): still rejected by the exact rule.
    for company in ("Ouray", "Ōuray"):
        result, trace = resolve(posting_html(company=company))
        assert result.status not in (OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED), company
        assert trace and trace[0]["reason"] == "ownership unverified: ATS-reported company does not exactly match"
