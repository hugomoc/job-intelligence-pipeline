"""P7: explicit geographic conflicts are rejected before a description or
employer posting is accepted; missing geography stays unknown.

SAMSARA-001 and OLIVEJAR-001 are reproduced with SYNTHETIC offline fixtures
(no original page captures exist). They exercise the code paths, not the
live postings. No network, search or AI calls.
"""
from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from src import enrich_jobs
from src.enrichment import official_job_resolver as resolver
from src.enrichment.job_description import country_text, extract_job_description_from_html, location_text
from src.enrichment.job_identity import (
    AUTHORITATIVE_CITY_MATCH, geographic_compatibility, location_compatibility, posting_location_statement,
    validate_job_identity,
)
from src.enrichment.official_job_resolver import (
    OFFICIAL_AMBIGUOUS, OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED, OfficialJobCandidate,
)

TITLE = "Senior Data Engineer"
BODY = " ".join(
    "Responsibilities include building reliable batch and streaming data pipelines, modelling product "
    "data in the warehouse, partnering with analytics teams and owning data quality. Requirements "
    "include Python, SQL, Spark, Airflow and cloud data platforms."
    for _ in range(10))
JSON_LD = "jobposting_json_ld"


def statement_only(original, description):
    return geographic_compatibility(original, None, None, description)


# ------------------------------------------------------------ comparisons
@pytest.mark.parametrize("original,resolved,description", [
    # US vs Canada remote: structured field, ISO country code, or posting statement.
    ("Remote USA", "Remote - Canada", None),
    ("Remote USA", location_text({"address": {"addressCountry": "CA"}}), None),
    ("Remote USA", None, "This is a remote position open to candidates residing in Canada."),
    # US vs UK remote.
    ("United States (Remote)", "London, England", None),
    ("United States (Remote)", "Remote - GB", None),
    ("United States (Remote)", None, "We are hiring a UK-based Senior Data Engineer."),
    ("United States (Remote)", "Remote", "Location: Remote (UK)"),
    ("United States (Remote)", None, "Candidates must reside in the United Kingdom."),
    ("San Francisco, CA", None, "This role is based in London, United Kingdom."),
])
def test_explicit_incompatible_country_is_a_mismatch(original, resolved, description):
    status, reason = geographic_compatibility(original, resolved, JSON_LD if resolved else None, description)
    assert status == "mismatch", reason


@pytest.mark.parametrize("original,resolved,description", [
    ("Remote USA", "Remote - US", None),
    ("Remote USA", "United States (Remote)", None),
    ("Remote USA", None, "This is a remote position open to candidates residing in the U.S."),
    ("United States (Remote)", "Remote", "This role is remote within the United States."),
    # Multi-country eligibility including the original country.
    ("Remote USA", "Remote - US; Remote - Canada", None),
    ("Remote USA", None, "This role is open to candidates in the US, Canada or Mexico."),
    ("United States (Remote)", None, "Applicants must be based in the US or the UK."),
])
def test_explicit_compatible_or_multi_country_remote_is_compatible(original, resolved, description):
    status, reason = geographic_compatibility(original, resolved, JSON_LD if resolved else None, description)
    assert status == "compatible", reason


@pytest.mark.parametrize("original,resolved,description", [
    ("Remote", None, "This is a remote position open to candidates residing in Canada."),  # alert has no country
    ("Remote", "Remote - Canada", None),              # bare Remote alert has no country to conflict
    ("United States (Remote)", "Remote", None),       # resolved Remote alone is not US eligibility
    ("United States (Remote)", None, BODY),           # no evidence at all
    (None, None, "This role is based in the UK."),    # original geography unavailable
])
def test_missing_or_bare_remote_geography_stays_unknown(original, resolved, description):
    status, reason = geographic_compatibility(original, resolved, JSON_LD if resolved else None, description)
    assert status == "unknown", reason


@pytest.mark.parametrize("description", [
    "We have offices in London, Toronto and New York.",
    "Our headquarters is located in Vancouver, Canada.",
    "We are a UK-based company serving customers worldwide.",
    "Benefits for UK employees include private healthcare; Canadian employees receive RRSP matching.",
    "This role is not open to candidates located in Canada.",
    "We can't hire candidates residing outside the UK.",
    "Office location: 1 King St W, Toronto, Canada",
    "Experience with GDPR in the United Kingdom is a plus.",
    "You will collaborate with teams in India and Germany.",
])
def test_incidental_country_references_are_not_location_restrictions(description):
    assert posting_location_statement(description) == set()
    assert statement_only("Remote USA", description)[0] == "unknown"


def test_statement_place_ends_at_the_next_clause():
    assert posting_location_statement(
        "Candidates must reside in the UK and must travel to our New York office quarterly.") == {"GB"}
    assert posting_location_statement("This position is open to candidates residing in Canada who "
                                      "can visit our Seattle office.") == {"CA"}


# Review correction r2: the place is only the location itself; the pronoun "us"
# and incidental references after the statement are not countries.
@pytest.mark.parametrize("description,expected", [
    ("Location: Remote (UK) — join us today.", {"GB"}),
    ("This role is based in the UK and supports customers in the US.", {"GB"}),
    ("This role is based in the UK and supports customers in California.", {"GB"}),
    ("This role is based in the UK supporting US customers.", {"GB"}),
    ("Location: Remote (UK) - talk to us about flexible hours.", {"GB"}),
    # Legitimate alternatives are preserved.
    ("Applicants must be based in the US or the UK.", {"US", "GB"}),
    ("This role is open to candidates in the US, Canada or Mexico.", {"US", "CA", "MX"}),
    ("This role is remote within the United States and Canada.", {"US", "CA"}),
    ("Location: Remote - US", {"US"}),
    ("This role is based in Austin, TX.", {"US"}),
    ("This role is based in San Francisco, California.", {"US"}),
])
def test_statement_place_excludes_pronoun_us_and_trailing_references(description, expected):
    assert posting_location_statement(description) == expected


def test_trailing_reference_no_longer_masks_a_uk_only_role():
    # Before r2 the trailing "US" made this UK-only role look compatible with a US alert.
    for description in ("This role is based in the UK and supports customers in the US.",
                        "Location: Remote (UK) — join us today."):
        assert statement_only("Remote USA", description)[0] == "mismatch"


CANADA_ONLY = "This is a remote position open to candidates residing in Canada."


@pytest.mark.parametrize("original", ["Remote USA", "Remote", None])
def test_structured_and_statement_contradiction_is_disputed_not_unknown(original):
    # Structured US, statement Canada-only: neither source is preferred.
    status, reason = geographic_compatibility(original, "Remote - US", "greenhouse_job_board_api", CANADA_ONLY)
    assert status == "disputed" and "disputed" in reason
    assert "US" in reason and "CA" in reason


def test_disputed_geography_prevents_identity_acceptance_but_missing_geography_does_not():
    disputed = validate_job_identity(TITLE, "Samsara", TITLE, "Samsara", "Remote USA", "Remote - US",
                                     "greenhouse_job_board_api", resolved_description=CANADA_ONLY)
    assert not disputed.accepted and disputed.location_compatibility == "disputed"
    assert "location disputed" in disputed.reason and "location mismatch" not in disputed.reason
    missing = validate_job_identity(TITLE, "Samsara", TITLE, "Samsara", "Remote USA", None, None,
                                    resolved_description=BODY)
    assert missing.accepted and missing.location_compatibility == "unknown"


def test_disputed_geography_is_reported_as_disputed_in_diagnostics():
    from src.workflow_diagnostics import match_details
    disputed = validate_job_identity(TITLE, "Samsara", TITLE, "Samsara", "Remote USA", "Remote - US",
                                     "greenhouse_job_board_api", resolved_description=CANADA_ONLY)
    details = match_details(disputed)
    assert details["location_check"] == "disputed" and details["match_to_original"] == "failed"


def test_conflicting_structured_and_statement_evidence_is_not_confirmed():
    status, reason = geographic_compatibility(
        "Remote USA", "Remote - US", "greenhouse_job_board_api", CANADA_ONLY)
    assert status == "disputed" and status != "compatible"
    # A structured conflict is still a mismatch whatever the text says.
    status, _ = geographic_compatibility(
        "Remote USA", "Remote - Canada", "greenhouse_job_board_api",
        "This is a remote position open to candidates residing in the US.")
    assert status == "mismatch"


def test_statements_are_never_read_from_untrusted_structured_sources():
    # A non-authoritative location field is ignored as before; only the statement counts.
    assert geographic_compatibility("Remote USA", "Remote - Canada", "search_snippet", None)[0] == "unknown"


def test_existing_city_and_state_validation_is_unchanged():
    for description in (None, "This role is based in San Francisco, California."):
        status, reason = geographic_compatibility(
            "San Francisco, CA", "San Francisco, California, United States", JSON_LD, description)
        assert (status, reason) == ("compatible", AUTHORITATIVE_CITY_MATCH)
        assert geographic_compatibility("San Francisco, CA", "Austin, TX", JSON_LD, description)[0] == "mismatch"
        assert geographic_compatibility("Austin, TX", "Texas", JSON_LD, description)[0] == "unknown"
    # Without a description the wrapper is exactly location_compatibility.
    for original, resolved in (("Remote USA", "Remote - US"), ("New York, NY", "Brooklyn, NY"),
                               ("New Mexico", "Mexico City, Mexico"), ("Boston, MA", "New England")):
        assert geographic_compatibility(original, resolved, JSON_LD) == location_compatibility(
            original, resolved, JSON_LD)


def test_regions_named_like_countries_are_not_countries():
    assert location_compatibility("Remote USA", "Newcastle, New South Wales", JSON_LD)[0] != "mismatch"
    # A major foreign city is recognised by itself (user decision, December 23, 2026).
    assert location_compatibility("Remote USA", "Sydney, New South Wales", JSON_LD)[0] == "mismatch"
    assert location_compatibility("Boston, MA", "New England", JSON_LD)[0] != "mismatch"
    assert location_compatibility("Remote USA", "Belfast, Northern Ireland", JSON_LD)[0] == "mismatch"


# --------------------------------------------------- structured extraction
def test_iso_country_codes_in_structured_fields_are_not_us_state_codes():
    assert location_text({"address": {"addressLocality": "Toronto", "addressRegion": "ON",
                                      "addressCountry": "CA"}}) == "Toronto, ON, Canada"
    assert location_text({"address": {"addressCountry": {"@type": "Country", "name": "IN"}}}) == "India"
    # Unchanged for the US and for spelled-out countries.
    assert location_text({"address": {"addressLocality": "Austin", "addressRegion": "TX",
                                      "addressCountry": "US"}}) == "Austin, TX, US"
    assert country_text("United Kingdom") == "United Kingdom"
    # addressRegion "CA" is still California.
    assert location_text({"address": {"addressLocality": "Oakland", "addressRegion": "CA",
                                      "addressCountry": "US"}}) == "Oakland, CA, US"


def test_applicant_location_requirement_country_code_is_extracted_as_country():
    html = posting_page(TITLE, "Samsara", location={"jobLocationType": "TELECOMMUTE",
                                                    "applicantLocationRequirements": {"@type": "Country",
                                                                                      "name": "CA"}})
    fetched = extract_job_description_from_html(GH % 7992889, GH % 7992889, 200, html)
    assert fetched.resolved_location == "Remote - Canada" and fetched.resolved_location_source == JSON_LD
    assert location_compatibility("Remote USA", fetched.resolved_location, JSON_LD)[0] == "mismatch"


# ------------------------------------------------------- identity validation
def test_geographic_conflict_rejects_otherwise_identical_title_and_company():
    accepted = validate_job_identity(TITLE, "Samsara", TITLE, "Samsara", "Remote USA", None, None,
                                     resolved_description=BODY)
    rejected = validate_job_identity(TITLE, "Samsara", TITLE, "Samsara", "Remote USA", None, None,
                                     resolved_description=BODY + " This is a remote position open to "
                                     "candidates residing in Canada.")
    assert accepted.accepted and accepted.location_compatibility == "unknown"
    assert not rejected.accepted and rejected.title_similarity == rejected.company_similarity == 1.0
    assert rejected.location_compatibility == "mismatch"
    assert "location mismatch: posting location statement" in rejected.reason


def test_geography_does_not_replace_title_company_or_posting_proof():
    us = " This is a remote position open to candidates residing in the US."
    assert not validate_job_identity(TITLE, "Samsara", "Registered Nurse", "Samsara", "Remote USA",
                                     resolved_description=us).accepted
    assert not validate_job_identity(TITLE, "Samsara", TITLE, "Motive", "Remote USA",
                                     resolved_description=us).accepted
    # Without a company only exact posting proof can accept; geography is not that proof.
    result = validate_job_identity(TITLE, None, TITLE, "Samsara", "Remote USA", resolved_description=us)
    assert not result.accepted and "independent same-posting proof unavailable" in result.reason


# --------------------------------------------- offline resolver fixtures
GH = "https://job-boards.greenhouse.io/samsara/jobs/%s"
JAZZ = "https://olivejardigital.applytojob.com/apply/%s/Senior-Data-Engineer"


def posting_page(title, company, *, location=None, statement="", identifier=None):
    node = {"@context": "https://schema.org", "@type": "JobPosting", "title": title,
            "hiringOrganization": {"@type": "Organization", "name": company},
            "description": f"<p>{BODY}</p>" + (f"<p>{statement}</p>" if statement else "")}
    if identifier:
        node["identifier"] = {"@type": "PropertyValue", "value": identifier}
    node.update(location or {})
    return f"<html><head><script type='application/ld+json'>{json.dumps(node)}</script></head></html>"


def resolve_candidates(job, pages):
    def handler(request):
        body = pages.get(str(request.url))
        if body is None:
            return httpx.Response(404, request=request)
        return httpx.Response(200, text=body, headers={"content-type": "text/html"}, request=request)

    candidates = [OfficialJobCandidate(url, TITLE, resolver.ats_type_for_url(url) or "search") for url in pages]
    from src.enrichment import employer_careers
    employer_careers.CAREERS_CACHE.clear()
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True) as client, \
            patch.object(resolver, "fetch_dynamic_job_description", return_value=None):
        result = resolver.resolve_from_candidates(job, client, candidates, "search")
    trace = {entry["url"]: entry for entry in job.get("candidate_validation_trace", [])}
    return result, trace


def samsara_job(**fields):
    # SYNTHETIC fixture for SAMSARA-001 (JobRight 6a51b0c0bf63b66c7997af84, Remote USA).
    return {"record_key": "p7-samsara", "source": "jobright", "title": TITLE, "company_name": "Samsara",
            "location": "Remote USA", **fields}


US_REMOTE = "This is a remote position open to candidates residing in the US."
CANADA_REMOTE = "This is a remote position open to candidates residing in Canada."


def samsara_pages(canada_location=None, canada_statement=CANADA_REMOTE):
    return {
        GH % 7922530: posting_page(TITLE, "Samsara", statement=US_REMOTE, identifier="7922530", location={
            "jobLocationType": "TELECOMMUTE",
            "applicantLocationRequirements": {"@type": "Country", "name": "United States"}}),
        GH % 7992889: posting_page(TITLE, "Samsara", location=canada_location, statement=canada_statement),
        GH % 8039914: posting_page("Senior Data Engineer II", "Samsara"),
    }


def test_samsara_canada_posting_is_rejected_and_insufficient_evidence_stays_ambiguous():
    result, trace = resolve_candidates(samsara_job(), samsara_pages())
    assert not trace[GH % 7992889]["accepted"]
    assert "location mismatch" in trace[GH % 7992889]["reason"]
    assert trace[GH % 7922530]["accepted"] and trace[GH % 8039914]["accepted"]
    # 7922530 (1.0) vs 8039914 "II" (0.9686, geography unknown): too close, so the
    # ambiguity is preserved; no posting identity or ownership is manufactured.
    assert result.status == OFFICIAL_AMBIGUOUS and result.official_job_url is None
    assert result.official_url_validation_reason.startswith("multiple matched postings were too close")
    assert "verified official" not in result.official_url_validation_reason


def test_samsara_structured_canada_location_is_rejected():
    pages = samsara_pages(canada_location={"jobLocation": {"@type": "Place", "address": {
        "addressCountry": "CA"}}}, canada_statement="")
    _, trace = resolve_candidates(samsara_job(), pages)
    assert not trace[GH % 7992889]["accepted"]
    assert "location mismatch" in trace[GH % 7992889]["reason"]


def test_samsara_without_competitors_is_matched_but_never_verified():
    pages = {GH % 7922530: samsara_pages()[GH % 7922530]}
    result, trace = resolve_candidates(samsara_job(), pages)
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED and result.status != OFFICIAL_FOUND_VERIFIED
    assert result.official_job_url is None and not result.employer_provenance
    assert result.identity_validation.location_compatibility == "compatible"


US_STRUCTURED = {"jobLocationType": "TELECOMMUTE",
                 "applicantLocationRequirements": {"@type": "Country", "name": "United States"}}


def test_resolver_withholds_association_for_disputed_geography_without_closing_the_job():
    from src.actionability import recorded_exclusion
    job = samsara_job()
    pages = {GH % 7992889: posting_page(TITLE, "Samsara", location=US_STRUCTURED, statement=CANADA_ONLY)}
    result, trace = resolve_candidates(job, pages)
    assert result.status == resolver.OFFICIAL_NOT_FOUND
    assert result.description_result is None and result.official_job_url is None
    assert not trace[GH % 7992889]["accepted"]
    assert trace[GH % 7992889]["reason"].startswith("location disputed:")
    # No conclusion about the job itself: nothing closed or geographically excluded.
    assert not any(key.startswith("actionability") for key in job)
    assert recorded_exclusion(job) == ""


def test_resolver_disputed_candidate_does_not_block_other_candidates():
    pages = samsara_pages()
    pages[GH % 7992889] = posting_page(TITLE, "Samsara", location=US_STRUCTURED, statement=CANADA_ONLY)
    result, trace = resolve_candidates(samsara_job(), pages)
    assert trace[GH % 7992889]["reason"].startswith("location disputed:")
    assert trace[GH % 7922530]["accepted"] and trace[GH % 8039914]["accepted"]
    assert result.status == OFFICIAL_AMBIGUOUS   # remaining genuine ambiguity preserved


def test_requisition_safeguard_is_preserved_for_geographically_compatible_postings():
    pages = {GH % 7922530: samsara_pages()[GH % 7922530]}
    result, trace = resolve_candidates(samsara_job(original_requisition_id="7992889"), pages)
    assert result.status not in (OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED)
    assert trace[GH % 7922530]["reason"] == "explicit employer requisition conflict"


def olive_jar_job():
    # SYNTHETIC fixture for OLIVEJAR-001 (LinkedIn alert, United States (Remote)).
    return {"record_key": "p7-olive", "source": "linkedin", "title": TITLE, "company_name": "Olive Jar Digital",
            "location": "United States (Remote)"}


BLANK_ADDRESS = {"jobLocation": {"@type": "Place", "address": {"@type": "PostalAddress", "addressLocality": "",
                                                               "addressRegion": "", "addressCountry": ""}}}


@pytest.mark.parametrize("location,statement", [
    (BLANK_ADDRESS, "Location: Remote (UK)"),
    (BLANK_ADDRESS, "We're looking for a UK-based Senior Data Engineer to join our London team."),
    (None, "This role is open to candidates based in the United Kingdom."),
    ({"jobLocation": {"@type": "Place", "address": {"addressLocality": "London", "addressRegion": "England"}}}, ""),
])
def test_olive_jar_uk_posting_without_structured_country_is_rejected(location, statement):
    result, trace = resolve_candidates(olive_jar_job(), {
        JAZZ % "D60r0HDJ0F": posting_page(TITLE, "Olive Jar Digital", location=location, statement=statement)})
    assert result.status not in (OFFICIAL_FOUND_VERIFIED, OFFICIAL_MATCHED_UNVERIFIED)
    assert result.description_result is None
    assert "location mismatch" in trace[JAZZ % "D60r0HDJ0F"]["reason"]


def test_olive_jar_sibling_with_structured_uk_location_is_still_rejected():
    _, trace = resolve_candidates(olive_jar_job(), {JAZZ % "h7NV2bGm9q": posting_page(
        TITLE, "Olive Jar Digital", location={"jobLocation": {"@type": "Place", "address": {
            "addressLocality": "London", "addressCountry": "United Kingdom"}}})})
    assert "location mismatch" in trace[JAZZ % "h7NV2bGm9q"]["reason"]


def test_olive_jar_posting_without_any_geography_is_not_blanket_rejected():
    result, trace = resolve_candidates(olive_jar_job(), {
        JAZZ % "D60r0HDJ0F": posting_page(TITLE, "Olive Jar Digital", location=BLANK_ADDRESS)})
    assert result.status == OFFICIAL_MATCHED_UNVERIFIED and result.official_job_url is None
    assert result.identity_validation.location_compatibility == "unknown"


# ------------------------------------------------------- save boundaries
def matched_resolution(page, url):
    fetched = extract_job_description_from_html(url, url, 200, page)
    validation = validate_job_identity(TITLE, "Olive Jar Digital", fetched.resolved_title, fetched.resolved_company,
                                       "United States (Remote)", fetched.resolved_location,
                                       fetched.resolved_location_source)   # geography-blind on purpose
    resolution = resolver.OfficialJobResolutionResult(
        status=OFFICIAL_MATCHED_UNVERIFIED, official_job_url=None, official_url_source="search",
        official_url_resolved_at=resolver.now_utc(), official_url_confidence=validation.confidence,
        official_url_validation_reason=validation.reason, resolved_title=fetched.resolved_title,
        resolved_company=fetched.resolved_company, resolved_location=fetched.resolved_location,
        description_result=fetched, identity_validation=validation)
    return fetched, validation, resolution


def test_matched_unverified_save_boundary_rejects_a_geographic_conflict():
    url = JAZZ % "D60r0HDJ0F"
    fetched, validation, resolution = matched_resolution(
        posting_page(TITLE, "Olive Jar Digital", location=BLANK_ADDRESS, statement="Location: Remote (UK)"), url)
    assert validation.accepted   # a caller that skipped the geography check
    with pytest.raises(ValueError, match="original posting geography"):
        enrich_jobs._validate_matched_posting_for_save(olive_jar_job(), fetched, validation, resolution)


def test_matched_unverified_save_boundary_rejects_disputed_geography():
    # Structured US (agrees with the alert) contradicted by a UK-only statement.
    url = JAZZ % "D60r0HDJ0F"
    us_address = {"jobLocation": {"@type": "Place", "address": {"addressCountry": "US"}}}
    fetched, validation, resolution = matched_resolution(
        posting_page(TITLE, "Olive Jar Digital", location=us_address, statement="Location: Remote (UK)"), url)
    assert validation.accepted and validation.location_compatibility == "compatible"   # geography-blind caller
    with pytest.raises(ValueError, match="undisputed posting geography"):
        enrich_jobs._validate_matched_posting_for_save(olive_jar_job(), fetched, validation, resolution)


def test_matched_unverified_save_boundary_accepts_unknown_or_compatible_geography():
    url = JAZZ % "D60r0HDJ0F"
    for statement in ("", "This role is open to candidates residing in the US."):
        fetched, validation, resolution = matched_resolution(
            posting_page(TITLE, "Olive Jar Digital", location=BLANK_ADDRESS, statement=statement), url)
        assert enrich_jobs._validate_matched_posting_for_save(
            olive_jar_job(), fetched, validation, resolution) is validation


# ------------------------------------------------------- ambiguity wording
class _Contender:
    def __init__(self, eligible):
        self.official_eligible = eligible


@pytest.mark.parametrize("eligibility,expected", [
    ((True, True), "multiple verified official candidates were too close to choose safely"),
    ((False, False), "multiple matched postings were too close to choose safely; "
                     "employer ownership not independently established for any of them"),
    ((True, False), "multiple identity-matched candidates were too close to choose safely; "
                    "not all are verified official postings"),
])
def test_ambiguity_wording_matches_what_the_candidates_established(eligibility, expected):
    assert resolver._ambiguity_reason([_Contender(flag) for flag in eligibility]) == expected


# ------------------------------------- original source vs resolved posting
def test_statements_count_only_on_resolved_employer_postings_not_the_alert_source():
    from dataclasses import replace
    url = JAZZ % "D60r0HDJ0F"
    ats = extract_job_description_from_html(url, url, 200, posting_page(
        TITLE, "Olive Jar Digital", location=BLANK_ADDRESS, statement="Location: Remote (UK)"))
    job = dict(olive_jar_job(), apply_url="https://www.linkedin.com/jobs/view/4400000007/")
    rejected = enrich_jobs.validate_enrichment_identity(job, ats)
    assert not rejected.accepted and rejected.location_compatibility == "mismatch"
    # The same text on the alert's own LinkedIn posting page is original-source
    # content, not resolved employer geography: no statement veto there.
    source_page = replace(ats, requested_url=job["apply_url"], final_url=job["apply_url"],
                          resolved_location=None, resolved_location_source=None)
    assert enrich_jobs.validate_enrichment_identity(job, source_page).location_compatibility == "unknown"
