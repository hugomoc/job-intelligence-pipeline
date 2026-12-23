"""Offline residency evidence, scoring, and saved recommendation regressions."""
import pytest
import json
import os
import unittest
from unittest.mock import patch

from src import database, score_jobs_ai
from src.actionability import Settings, check_job, effective_status
from src.job_screening import ScreeningBudget
from src.repositories import recommendation_repository as repository
from src.residency_eligibility import (
    ELIGIBLE, INELIGIBLE, UNKNOWN, configured_residency, effective_recommendation,
    evaluate_residency, parse_residency,
)
from src.test_actionability import client, job as active_job, page, tagged
from src.test_candidate_assessments import JD, NEW, migrate
from src.test_recommendation_repository import seed_job, with_temp_review_database
from src.ui.job_links import select_job_open_target
from src.ui.job_visibility import classify_job_review_bucket
from src.ui.job_recommendation_service import JobRecommendationServiceError, rescore_saved_job


FIRST_CITIZENS = (
    "This is a remote role that may only be hired in the following location(s): "
    "North Carolina, Arizona, Texas and Florida."
)
# Minimal excerpts and location fields present on the stored Maximus alert.
MAXIMUS = (
    "Be part of something great\nMaximus is a global organisation that specialises "
    "in providing health and employment services to millions of people every year. "
    "Here in the UK we employ around 5,000 people across the country to deliver "
    "services that have a profound impact on people’s lives."
)


class ResidencyTests(unittest.TestCase):
    def result(self, text="", location="Remote", residency="CA, US", **kwargs):
        return evaluate_residency(text, location, parse_residency(residency), **kwargs)

    def test_stored_incidents(self):
        result = self.result(FIRST_CITIZENS, "Tallahassee, FL (Remote)")
        self.assertEqual((result.status, result.evidence), (INELIGIBLE, FIRST_CITIZENS.rstrip(".")))
        self.assertEqual(self.result(MAXIMUS, None).status, UNKNOWN)
        self.assertEqual(self.result("", "Remote").status, UNKNOWN)

    def test_remote_nationwide_and_exhaustive_state_lists(self):
        for description, location in (
            ("Work remotely from anywhere in the U.S.", "Remote"),
            ("", "United States (Remote)"),
            ("", "Remote anywhere in the United States"),
            ("We are only hiring candidates located in the following states:\n"
             "AZ, CA, CO, OR, and WV.", "Remote"),
            ("This is a remote position. Candidates must be based in California, Oregon, "
             "Washington, Utah, or Texas.", "Remote"),
        ):
            with self.subTest(description=description, location=location):
                self.assertEqual(self.result(description, location).status, ELIGIBLE)
        self.assertEqual(self.result("Hiring is limited to the following states: TX, FL, OR.").status,
                         INELIGIBLE)

    def test_explicit_state_and_country_exclusions(self):
        for text in (
            "California residents are not eligible for this role.",
            "Residents of California cannot apply.",
            "This position is not available to residents of California.",
            "Remote work is being considered for this role excluding the following states: "
            "California, Connecticut, Delaware, and Illinois.",
            "This role is open to candidates outside of California, Colorado, Hawaii, "
            "Washington D.C., and Washington State.",
            "Applicants must reside in the United Kingdom.",
            "Candidates must be based in the UK.",
            "This role is open only to candidates located in Texas and Arizona.",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.result(text).status, INELIGIBLE)
        self.assertEqual(self.result("", "United Kingdom only").status, INELIGIBLE)
        self.assertEqual(self.result(applicant_locations=("United Kingdom",)).status, INELIGIBLE)
        self.assertEqual(self.result(applicant_locations=("UK", "United States")).status, ELIGIBLE)

    def test_offices_and_relocation_are_separate_from_residency(self):
        for location in ("Boston, MA (Hybrid)", "Seattle, WA (On-site)",
                         "New York, New York (in-office)", "San Diego, CA (Hybrid)"):
            with self.subTest(location=location):
                self.assertEqual(self.result("Our headquarters are in the UK.", location).status,
                                 ELIGIBLE)
        description = "Candidates must be based in Massachusetts. Some meetings include remote teammates."
        self.assertEqual(self.result(description, "Boston, MA (Hybrid)").status, ELIGIBLE)
        self.assertEqual(self.result("Candidates must currently be based in Massachusetts.", "Boston, MA (Hybrid)").status,
                         INELIGIBLE)
        self.assertEqual(self.result("Our main office is in London. Work EST hours.").status, UNKNOWN)

    def test_ambiguous_international_or_conflicting_evidence_never_blocks(self):
        for text, location in (
            ("", "London, United Kingdom"),
            ("", "UK (Remote)"),
            ("Applicants must have UK work authorization.", "Remote"),
            ("Applicants must reside in CA.", "Remote"),
            ("Applicants must reside in IN.", "Remote"),
            ("Location preference: NY or TX", "Remote"),
            ("Candidates must live within commuting distance of our Boston office.", "Hybrid"),
            ("Staff in CA and DE collaborate with UK teams.", "Remote"),
            ("We have offices across the United States.", "Remote"),
            ("Candidates must reside in the UK. Candidates may work remotely anywhere in the United States.", "Remote"),
            ("Candidates must reside in the following states: TX, FL, or other locations.", "Remote"),
            ("Great job.\nSimilar jobs\nCalifornia residents are not eligible.", "Remote"),
        ):
            with self.subTest(text=text, location=location):
                self.assertEqual(self.result(text, location).status, UNKNOWN)
        self.assertEqual(self.result(applicant_locations=("UK", None)).status, UNKNOWN)

    def test_welcoming_specific_states_without_an_exhaustive_restriction(self):
        text = ("We prefer applicants in Ohio, but are open to candidates located in "
                "AZ, FL, GA, IL, IN, OH, TX, and WI.")
        self.assertEqual(self.result(text).status, UNKNOWN)
        self.assertEqual(self.result(text, residency="TX, US").status, ELIGIBLE)

    def test_candidate_residency_comes_from_configuration(self):
        with patch("src.residency_eligibility.load_searches",
                   return_value=({"actionability": {"candidate_residency": "TX, US"}}, [])):
            self.assertEqual(evaluate_residency(FIRST_CITIZENS, "Remote", configured_residency()).status, ELIGIBLE)
        with patch("src.residency_eligibility.load_searches",
                   return_value=({"actionability": {"candidate_residency": "CA, US"}}, [])):
            self.assertEqual(evaluate_residency(FIRST_CITIZENS, "Remote", configured_residency()).status, INELIGIBLE)

    def test_verified_fetched_state_restriction_uses_current_residency_context(self):
        html = page().replace("Responsibilities:", FIRST_CITIZENS + " Responsibilities:", 1)
        with client(html) as offline:
            result = check_job(active_job(), offline, Settings(residency="CA, US"))
        self.assertEqual(result.status, "LOCATION_MISMATCH")
        saved = tagged(
            result.status, actionability_candidate_context=result.candidate_context,
            actionability_evidence=json.dumps(result.evidence), residency_status=ELIGIBLE,
        )
        self.assertEqual(effective_recommendation(saved), "residency_ineligible")
        self.assertEqual(effective_status(saved, Settings(residency="TX, US")), "UNKNOWN")

    def test_both_scoring_queues_skip_restricted_entries_before_the_limit(self):
        def run():
            migrate(keys=())
            seed_job("blocked", FIRST_CITIZENS + "\n" + JD, "Data Engineer A")
            seed_job("eligible", "This role is remote anywhere in the United States.\n" + JD,
                     "Data Engineer B")
            seed_job("unknown", JD, "Data Engineer C")
            with patch.dict(os.environ, {"SCREENING_MAX_PER_RUN": "0"}):
                self.assertEqual(ScreeningBudget.from_config().limit, 0)
                self.assertEqual([job["record_key"] for job in repository.load_candidate_jobs(
                    NEW, "test", 2, 0, reuse_any_model=True)], ["eligible", "unknown"])
                self.assertEqual([job["record_key"] for job in score_jobs_ai.load_candidate_jobs(2, 0)],
                                 ["eligible", "unknown"])
        with_temp_review_database(run)

    @pytest.mark.grouping_off
    def test_saved_scores_and_application_history_remain_inspectable(self):
        def run():
            migrate(keys=("scored", "history"))
            with database.get_connection() as connection:
                connection.execute("UPDATE raw_jobs SET description=?", [FIRST_CITIZENS + "\n" + JD])
                connection.execute("INSERT INTO application_status(record_key,status) VALUES ('history','applied')")
                stored = connection.execute("SELECT * FROM candidate_assessments ORDER BY record_key").fetchall()
            jobs = {job["record_key"]: job for job in repository.load_all_jobs(NEW)}
            self.assertEqual(set(jobs), {"scored", "history"})
            for job in jobs.values():
                self.assertEqual((job["ai_score"], job["recommendation"]), (95, "apply"))
                self.assertEqual(effective_recommendation(job), "residency_ineligible")
                self.assertEqual(select_job_open_target(job).label, "Inspect posting")
                self.assertIn("North Carolina", job["residency_evidence"])
            self.assertEqual(jobs["history"]["application_status"], "applied")
            self.assertEqual(jobs["scored"]["job_review_bucket"], "needs_review")
            active = tagged(residency_status=INELIGIBLE)
            self.assertEqual(classify_job_review_bucket(active), "needs_review")
            self.assertEqual(classify_job_review_bucket(dict(active, application_status="applied")), "recommended")
            with self.assertRaisesRegex(JobRecommendationServiceError, "Residency restriction"):
                rescore_saved_job("scored", NEW)
            with database.get_connection() as connection:
                self.assertEqual(connection.execute("SELECT * FROM candidate_assessments ORDER BY record_key").fetchall(),
                                 stored)
                self.assertEqual(connection.execute("SELECT status FROM application_status").fetchall(), [("applied",)])
        with_temp_review_database(run)


if __name__ == "__main__":
    unittest.main()
