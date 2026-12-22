"""Regression matrix for select_job_open_target: every link state, exact label,
destination and note. Only the matched-but-not-FOUND_VERIFIED label changed;
expectations below are the pre-change values captured from the unmodified code.
"""
import unittest
from unittest.mock import patch

from src.ui.job_links import (
    LINK_DEFERRED_SEARCH, LINK_PENDING, public_job_navigation_url, select_job_open_target,
)

# R-01: a job without a usable link shows what automatic recovery has done.
NOT_FINISHED = "Automatic recovery has not finished for this job yet."
OFFICIAL = "https://boards.greenhouse.io/acme/jobs/123"
RESOLVED = "https://careers.acme.example/jobs/456"
LINKEDIN = "https://www.linkedin.com/jobs/view/4400000001/"
GLASSDOOR = "https://www.glassdoor.com/job-listing/data-engineer-acme-JV_IC1.htm"
THIRD_PARTY = "https://www.lensa.com/job/data-engineer/789"
STRIPE_API = "https://boards-api.greenhouse.io/v1/boards/stripe/jobs/8415333"
STRIPE_PUBLIC = "https://job-boards.greenhouse.io/stripe/jobs/8415333"

GREENHOUSE_NAVIGATION_CASES = [
    (STRIPE_API, STRIPE_PUBLIC),
    ("https://boards-api.greenhouse.io/v1/boards/acme-us/jobs/456",
     "https://job-boards.greenhouse.io/acme-us/jobs/456"),
    ("https://boards-api.eu.greenhouse.io/v1/boards/acme_eu/jobs/987",
     "https://job-boards.eu.greenhouse.io/acme_eu/jobs/987"),
    (STRIPE_API + "?content=true&utm_source=mail", STRIPE_PUBLIC),
    (STRIPE_API + "?gh_jid=8415333&jobId=8415333", STRIPE_PUBLIC),
    (STRIPE_API + "?gh_jid=1", STRIPE_API + "?gh_jid=1"),
    (STRIPE_API + "?gh_jid=8415333&jobId=1", STRIPE_API + "?gh_jid=8415333&jobId=1"),
    (STRIPE_API + "?id=", STRIPE_API + "?id="),
    *[(url, url) for url in (
        STRIPE_PUBLIC,
        RESOLVED,
        "https://boards-api.greenhouse.io/v1/boards/stripe/jobs?content=true",
        STRIPE_API.replace("greenhouse.io", "greenhouse.io.example"),
        STRIPE_API.replace("https:", "http:"),
        STRIPE_API.replace(".io/", ".io:invalid/"),
        STRIPE_API.replace(".io/", ".io:444/"),
        STRIPE_API.replace("://", "://@"),
        STRIPE_API.replace("/v1/", "//v1/"),
        STRIPE_API.replace("8415333", "not-an-id"),
        STRIPE_API + "?content=%zz",
        None,
        "",
    )],
]

VERIFIED_ACTIVE_NOTE = "Verified official employer/ATS posting."
UNCONFIRMED_NOTE = "Current actionability is unconfirmed."
NOT_ACTIONABLE_NOTE = "Posting is not currently actionable for a new application."
AGGREGATOR_NOTE = "Aggregator listing. Employer posting and current activity are not verified."
THIRD_PARTY_NOTE = "Third-party listing; not verified employer/ATS evidence. Current actionability is unknown."
MATCHED_NOTE = "Resolved page passed identity validation."
DEFAULT_NOTE = "Verified official application link unavailable; this opens the source listing."


def job(**fields):
    return {"source": "linkedin", "apply_url": LINKEDIN, **fields}


def wanted(**fields):
    """A job the daily queue still works on (relevant title)."""
    return job(title="Senior Data Engineer", company_name="Acme", **fields)


def verified(**fields):
    return job(**{"official_url_status": "FOUND_VERIFIED", "official_job_url": OFFICIAL, **fields})


def matched(**fields):
    return job(**{"resolved_candidate_url": RESOLVED, "enrichment_status": "enriched",
                  "identity_confidence": 0.9, **fields})


# (state, effective_status patch or None, input variants, expected label, url, note)
CASES = [
    ("third_party_official_url", None,
     [job(official_job_url=THIRD_PARTY, official_url_status="FOUND_VERIFIED"),
      job(official_job_url=THIRD_PARTY, official_url_status="OFFICIAL_NOT_FOUND")],
     "Inspect third-party listing", THIRD_PARTY, THIRD_PARTY_NOTE),
    ("verified_official_active", "ACTIVE", [verified()],
     "Open official job", OFFICIAL, VERIFIED_ACTIVE_NOTE),
    ("verified_official_actionability_unknown", "UNKNOWN", [verified()],
     "Open official job", OFFICIAL, UNCONFIRMED_NOTE),
    ("verified_official_inactive", "INACTIVE", [verified()],
     "Inspect posting (inactive)", OFFICIAL, NOT_ACTIONABLE_NOTE),
    ("verified_official_location_mismatch", "LOCATION_MISMATCH", [verified()],
     "Inspect posting (location mismatch)", OFFICIAL, NOT_ACTIONABLE_NOTE),
    ("aggregator_usable_source_url", None,
     [job(source="glassdoor", apply_url=GLASSDOOR),
      job(source="glassdoor", apply_url=GLASSDOOR, official_url_status="OFFICIAL_NOT_FOUND",
          resolved_candidate_url=RESOLVED, enrichment_status="enriched", identity_confidence=0.95)],
     "Open original source listing — unverified", GLASSDOOR, AGGREGATOR_NOTE),
    ("aggregator_unusable_source_url", None,
     [wanted(source="glassdoor", apply_url=""), wanted(source="glassdoor", apply_url="javascript:void(0)")],
     LINK_PENDING, None, NOT_FINISHED),
    # The corrected state: identity-matched candidate page, official status not FOUND_VERIFIED.
    ("matched_candidate_not_found_verified", None,
     [matched(official_url_status="OFFICIAL_NOT_FOUND"),
      matched(official_url_status="SEARCH_DEFERRED", identity_confidence=0.78),
      matched(official_url_status="AMBIGUOUS"),
      matched(identity_confidence=None)],                       # no official status at all
     "Open matched posting (not verified)", RESOLVED, MATCHED_NOTE),
    # FOUND_VERIFIED reached this branch only because no usable official URL exists:
    # the existing label is retained (no change to verification semantics).
    ("matched_candidate_found_verified_without_official_url", None,
     [matched(official_url_status="FOUND_VERIFIED")],
     "Open verified job", RESOLVED, MATCHED_NOTE),
    ("identity_not_passed_with_official_status", None,
     [matched(official_url_status="OFFICIAL_NOT_FOUND", identity_confidence=0.5),
      matched(official_url_status="OFFICIAL_NOT_FOUND", enrichment_status="resolution_rejected"),
      job(official_url_status="OFFICIAL_NOT_FOUND")],
     "Open source page", LINKEDIN, "Official job link status: OFFICIAL_NOT_FOUND."),
    ("official_status_without_source_url", None,
     [wanted(apply_url="", official_url_status="SEARCH_DEFERRED")],
     LINK_DEFERRED_SEARCH, None, "Public search could not finish; it is retried automatically."),
    ("default_source_url", None,
     [job(), matched(identity_confidence=0.1), job(official_url_status="FOUND_VERIFIED")],
     "Open job", LINKEDIN, DEFAULT_NOTE),
    ("default_without_source_url", None,
     [wanted(apply_url="")], LINK_PENDING, None, NOT_FINISHED),
    ("verified_status_without_any_url", None,
     [wanted(apply_url="", official_url_status="FOUND_VERIFIED")],
     LINK_PENDING, None, "An earlier attempt found no usable link; an automatic retry is due."),
]


def target_for(job_fields, actionability):
    if actionability is None:
        return select_job_open_target(job_fields)
    with patch("src.actionability.effective_status", return_value=actionability):
        return select_job_open_target(job_fields)


class JobOpenTargetMatrix(unittest.TestCase):
    def test_stripe_official_button_opens_public_page_without_mutating_job(self):
        from src.verified_posting_identity import verified_posting_key_from_url

        stripe = verified(source="glassdoor", apply_url=GLASSDOOR, official_job_url=STRIPE_API,
                          verified_posting_key="greenhouse:8415333",
                          verified_posting_key_source="official_found_verified",
                          verified_posting_key_trust="trusted")
        original = stripe.copy()
        target = select_job_open_target(stripe)
        self.assertEqual((target.label, target.url, target.note),
                         ("Open official job", STRIPE_PUBLIC, UNCONFIRMED_NOTE))
        self.assertEqual(stripe, original)
        self.assertEqual(verified_posting_key_from_url(target.url), stripe["verified_posting_key"])

    def test_greenhouse_public_navigation_url_table(self):
        for url, expected in GREENHOUSE_NAVIGATION_CASES:
            with self.subTest(url=url):
                self.assertEqual(public_job_navigation_url(url), expected)

    def test_normalizes_only_the_destination_the_existing_policy_selected(self):
        cases = [
            (verified(official_job_url=STRIPE_API), "ACTIVE", "Open official job",
             STRIPE_PUBLIC, VERIFIED_ACTIVE_NOTE),
            (verified(official_job_url=STRIPE_API), "INACTIVE", "Inspect posting (inactive)",
             STRIPE_PUBLIC, NOT_ACTIONABLE_NOTE),
            (matched(resolved_candidate_url=STRIPE_API, official_url_status="OFFICIAL_NOT_FOUND"), None,
             "Open matched posting (not verified)", STRIPE_PUBLIC, MATCHED_NOTE),
            (matched(resolved_candidate_url=STRIPE_API, official_url_status="FOUND_VERIFIED"), None,
             "Open verified job", STRIPE_PUBLIC, MATCHED_NOTE),
            (job(apply_url=STRIPE_API), None, "Open job", STRIPE_PUBLIC, DEFAULT_NOTE),
            (job(apply_url=STRIPE_API, official_url_status="OFFICIAL_NOT_FOUND"), None,
             "Open source page", STRIPE_PUBLIC, "Official job link status: OFFICIAL_NOT_FOUND."),
            (matched(source="glassdoor", apply_url=GLASSDOOR, resolved_candidate_url=STRIPE_API,
                     official_url_status="OFFICIAL_NOT_FOUND"), None,
             "Open original source listing — unverified", GLASSDOOR, AGGREGATOR_NOTE),
        ]
        for variant, state, label, url, note in cases:
            with self.subTest(variant=variant, state=state):
                target = target_for(variant, state)
                self.assertEqual((target.label, target.url, target.note), (label, url, note))

    def test_every_link_state_label_destination_and_note(self):
        for state, actionability, variants, label, url, note in CASES:
            with self.subTest(state=state):
                for variant in variants:
                    target = target_for(variant, actionability)
                    self.assertEqual((target.label, target.url, target.note), (label, url, note), variant)

    def test_matrix_covers_each_distinct_state_once(self):
        self.assertEqual(len({case[0] for case in CASES}), len(CASES))


if __name__ == "__main__":
    unittest.main()
