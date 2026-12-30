"""State limits that were not read (J-21, user approval, December 30, 2026).

The sentences are the ones saved in the job descriptions, with the lines around them. A remote job
closed to the configured residency is INELIGIBLE: it is not sent to the AI and not shown as APPLY.
"""
import os
import unittest
from unittest.mock import patch

import pytest

from src import database, score_jobs_ai
from src.job_screening import ScreeningBudget
from src.repositories import recommendation_repository as repository
from src.residency_eligibility import (
    ELIGIBLE, INELIGIBLE, UNKNOWN, _clean, configured_residency, effective_recommendation, evaluate_residency,
    parse_residency,
)
from src.test_candidate_assessments import JD, NEW, migrate
from src.test_recommendation_repository import seed_job, with_temp_review_database
from src.ui.job_recommendation_service import JobRecommendationServiceError, rescore_saved_job
from src.ui.job_visibility import classify_job_review_bucket

# United States Senate Federal Credit Union, Data Engineer (record b3fe23a6…, run e28e4038).
USSFCU = "Remote opportunities in the following states ONLY: MD, DC, VA, CT, FL, NC, SC, TX, LA"
REMOTE_ONLY_IN = "Remote only in the following states: MD, VA"
REMOTE_IN_ONLY = "Remote in TX, FL, NC only"
TORENTIFY_SENTENCE = (
    "Commence is headquartered in Virginia Beach, Virginia, and remote candidates must reside in one of "
    "the following states or jurisdictions: Arizona, Arkansas, Colorado, Delaware, Florida, Georgia, "
    "Illinois, Indiana, Kansas, Kentucky, Massachusetts, Maryland, Michigan, Mississippi, Missouri, "
    "Montana, North Carolina, Nebraska, Nevada, New York, Ohio, Oklahoma, Pennsylvania, South Carolina, "
    "Tennessee, Texas, Virginia, Washington, D.C., Wisconsin, or West Virginia.")
TORENTIFY = (
    "Salary & Benefits\nThe advertised salary range for this position is $130,000–$160,000.\n"
    "Location and Work Arrangement\nThis is a full-time, remote position. " + TORENTIFY_SENTENCE + "\n"
    "The role requires the ability to work at a computer and view a screen for extended periods.")
WEBSTAURANT_SENTENCE = (
    "Legal residents of one of the following states: (AK, AL, AR, AZ, CT, DE, FL, GA, IA, ID, IN, KS, KY, "
    "LA, MD, ME, MI, MN, MO, MS, MT, NC, ND, NE, NH, NM, NV, OH, OK, PA, SC, SD, TN, TX, UT, VA, VT, WI, "
    "WV, or WY)")
# It is one of the requirements, with the computer equipment that is sent to the home address.
WEBSTAURANT = (
    "A valid, physical address (apartment, suite, etc.). PO Boxes are not supported, as a physical address "
    "is required for you to receive your computer equipment.\n"
    "The desire and ability to work and communicate with other team members via chat, webcam, etc.\n"
    + WEBSTAURANT_SENTENCE + ". H-1B Visa Sponsorship Not Available, W2 only.\nExperience\n"
    "Bachelor’s degree in Computer Science, Information Systems, Engineering, or a related field.")
COHERE_SENTENCE = "This role is not eligible for hire in: CA, NY, or WA"
COHERE = (
    "Individual pay decisions are ultimately based on a number of factors, including but not limited to "
    "qualifications for the role, experience level, skillset, and internal alignment. " + COHERE_SENTENCE
    + ".\nInterview Process*:\nConnect with Talent Acquisition for a Preliminary Phone Screening")
TWILIO_SENTENCE = "but is not eligible to be hired in CA, CT, NJ, NY, PA, WA"
TWILIO = (
    "Remote - US\nWho we are\nAt Twilio, we're shaping the future of communications, all from the comfort "
    "of our homes.\nLocation\nThis role will be remote,\n" + TWILIO_SENTENCE + ".\nTravel\n"
    "We prioritize connection and opportunities to build relationships with our customers and each other.")
OCHSNER_SENTENCE = (
    "Individuals who reside in and will work from the following areas are not eligible for remote work "
    "position: Colorado, California, Hawaii, Illinois, Maine, Maryland, Massachusetts, Minnesota, New Jersey, "
    "New York, Vermont, Washington, and Washington D.C.")
OCHSNER_NOTICE = (
    "Please refer to the job description to determine whether the position you are interested in is remote "
    "or on-site.\n" + OCHSNER_SENTENCE + "\nOchsner Health endeavors to make our site accessible to all users.")
OCHSNER = "Remote With Occasional Travel Required.\n" + OCHSNER_NOTICE
# Same employer as Torentify, on its own page: a list without limiting words excludes nobody.
COMMENCE = (
    "Commence' headquarters are in Virginia Beach, VA, however we are open to remote candidates in the "
    "following states: AZ, AR, CO, DE, FL, GA, IL, IN, KS, KY, MA, MD, MI, MS, MO, MT, NC, NE, NV, NY, OH, "
    "OK, PA, SC, TN, TX, VA, DC, WI, and WV*\nThis is a remote position.")
EVOLVE = ("This is a remote position. Some positions may also have restrictions based on compensation in the "
          "following states: California, Maryland, New York, Pennsylvania, Rhode Island, and Washington.")
GITLAB = ("This is a remote role. The base salary range for this role’s listed level is currently for residents "
          "of the United States only.")


def result(text, location="Remote", residency="CA, US"):
    return evaluate_residency(text, location, parse_residency(residency))


def configured(residency):
    return patch("src.residency_eligibility.load_searches",
                 return_value=({"actionability": {"candidate_residency": residency}}, []))


class ClosedToTheConfiguredState(unittest.TestCase):
    CASES = (
        (USSFCU, "Remote", USSFCU),
        (REMOTE_ONLY_IN, "Remote", REMOTE_ONLY_IN),
        ("This is a remote position.\n" + REMOTE_IN_ONLY + ".", "Remote", REMOTE_IN_ONLY),
        ("", REMOTE_IN_ONLY, REMOTE_IN_ONLY),
        (TORENTIFY, "United States (Remote)", TORENTIFY_SENTENCE),
        (WEBSTAURANT, "Lititz, PA (Remote)", WEBSTAURANT_SENTENCE),
        (COHERE, "Remote", COHERE_SENTENCE),
        (TWILIO, "Remote", TWILIO_SENTENCE),
        (OCHSNER, "New Orleans, LA", OCHSNER_SENTENCE),
    )

    def test_a_california_resident_is_not_eligible(self):
        for text, location, sentence in self.CASES:
            with self.subTest(sentence=sentence):
                found = result(text, location)
                self.assertEqual((found.status, found.evidence), (INELIGIBLE, _clean(sentence).strip(" .")))

    def test_the_residency_comes_from_the_configuration(self):
        """Nothing names California: a Texas resident is let in by the same sentences, except where
        Texas is left out too."""
        with configured("TX, US"):
            texas = configured_residency()
        with configured("CA, US"):
            california = configured_residency()
        for text, location, sentence in self.CASES:
            with self.subTest(sentence=sentence):
                self.assertEqual(evaluate_residency(text, location, california).status, INELIGIBLE)
                closed_to_texas = sentence == REMOTE_ONLY_IN
                self.assertEqual(evaluate_residency(text, location, texas).status == INELIGIBLE, closed_to_texas)


class AllowedOrNotALimit(unittest.TestCase):
    def test_the_same_limits_when_the_state_is_allowed(self):
        for text, location, residency in (
            (USSFCU, "Remote", "MD, US"),
            (USSFCU, "Remote", "DC, US"),
            (REMOTE_ONLY_IN, "Remote", "VA, US"),
            (REMOTE_IN_ONLY, "Remote", "TX, US"),
            (TORENTIFY, "United States (Remote)", "DC, US"),
            (TORENTIFY, "United States (Remote)", "VA, US"),
            (WEBSTAURANT, "Lititz, PA (Remote)", "WY, US"),
        ):
            with self.subTest(text=text[:60], residency=residency):
                self.assertEqual(result(text, location, residency).status, ELIGIBLE)

    def test_an_exclusion_that_leaves_the_state_out(self):
        for text, location in ((COHERE, "Remote"), (TWILIO, "Remote"), (OCHSNER, "New Orleans, LA"),
                               ("This role is not eligible for hire in: NY or WA.", "Remote")):
            with self.subTest(text=text[:60]):
                self.assertNotEqual(result(text, location, "TX, US").status, INELIGIBLE)
        self.assertNotEqual(result("This role is not eligible for hire in: NY or WA.").status, INELIGIBLE)
        # "Remote - US" with an exclusion that leaves Texas out: remote anywhere else in the US.
        self.assertEqual(result(TWILIO, residency="TX, US").status, ELIGIBLE)

    def test_a_list_without_limiting_words(self):
        self.assertEqual(result(COMMENCE, "Virginia Beach, VA").status, UNKNOWN)
        self.assertEqual(result("We are open to remote candidates in the following states: MD, VA.").status, UNKNOWN)

    def test_lists_about_pay_benefits_offices_or_the_team(self):
        for text in (
            EVOLVE,
            GITLAB,
            "This is a remote role. We have offices in the following states only: MD, VA.",
            "This is a remote role. Remote salary ranges apply in the following states only: MD, VA.",
            "This is a remote role. Benefits are offered only in the following states: MD, VA.",
            "This is a remote role. Our remote team lives in TX, FL, NC only.",
            "This is a remote role. Pay is set for TX, FL, NC only.",
        ):
            with self.subTest(text=text):
                self.assertNotEqual(result(text).status, INELIGIBLE)

    def test_a_remote_only_limit_does_not_close_an_on_site_job(self):
        on_site = "This is an on-site role at our New Orleans campus.\n" + OCHSNER_NOTICE
        self.assertNotEqual(result(on_site, "New Orleans, LA").status, INELIGIBLE)
        self.assertNotEqual(result(on_site, "New Orleans, LA (On-site)").status, INELIGIBLE)
        # Only the notice speaks of remote work: the job is not shown to be remote.
        unstated = "Work Type: Full Time\nShift: Day\n" + OCHSNER_NOTICE
        self.assertNotEqual(result(unstated, "New Orleans, LA").status, INELIGIBLE)

    def test_a_list_that_goes_on_over_several_lines_is_not_cut_to_its_first_line(self):
        text = "Remote opportunities in the following states ONLY:\nMD\nCA\nVA"
        self.assertNotEqual(result(text).status, INELIGIBLE)

    def test_a_country_wide_remote_line_and_a_country_requirement_still_conflict(self):
        text = "Remote - US\nCandidates must reside in the UK."
        self.assertEqual(result(text).status, UNKNOWN)

    def test_two_lists_of_states_still_conflict(self):
        text = ("This is a remote role. We are open to candidates located in CA, TX, and FL.\n" + COHERE_SENTENCE)
        self.assertEqual(result(text).status, UNKNOWN)
        self.assertEqual(evaluate_residency(COHERE_SENTENCE, "Remote", parse_residency("CA, US"),
                                            applicant_locations=("California", "Texas")).status, UNKNOWN)


class NotScoredAndNotApply(unittest.TestCase):
    TEXTS = {"ussfcu": USSFCU, "torentify": TORENTIFY, "webstaurant": WEBSTAURANT, "cohere": COHERE,
             "twilio": TWILIO, "ochsner": OCHSNER}

    def test_a_closed_job_is_not_sent_to_the_ai(self):
        def run():
            migrate(keys=())
            for index, (key, text) in enumerate(self.TEXTS.items()):
                seed_job(key, text + "\n" + JD, f"Data Engineer {index}")
            seed_job("eligible", "This role is remote anywhere in the United States.\n" + JD, "Data Engineer E")
            with configured("CA, US"), patch.dict(os.environ, {"SCREENING_MAX_PER_RUN": "0"}):
                self.assertEqual(ScreeningBudget.from_config().limit, 0)
                self.assertEqual([job["record_key"] for job in repository.load_candidate_jobs(
                    NEW, "test", 10, 0, reuse_any_model=True)], ["eligible"])
                self.assertEqual([job["record_key"] for job in score_jobs_ai.load_candidate_jobs(10, 0)],
                                 ["eligible"])
        with_temp_review_database(run)

    @pytest.mark.grouping_off
    def test_a_job_already_scored_apply_is_not_shown_as_apply(self):
        for key, text in self.TEXTS.items():
            with self.subTest(job=key):
                def run():
                    migrate(keys=("scored",))
                    with database.get_connection() as connection:
                        connection.execute("UPDATE raw_jobs SET description=?", [text + "\n" + JD])
                        stored = connection.execute("SELECT * FROM candidate_assessments").fetchall()
                    with configured("CA, US"):
                        job = {job["record_key"]: job for job in repository.load_all_jobs(NEW)}["scored"]
                        self.assertEqual((job["ai_score"], job["recommendation"]), (95, "apply"))
                        self.assertEqual(job["residency_status"], INELIGIBLE)
                        self.assertEqual(effective_recommendation(job), "residency_ineligible")
                        self.assertEqual(job["job_review_bucket"], "needs_review")
                        self.assertEqual(classify_job_review_bucket(job), "needs_review")
                        with self.assertRaisesRegex(JobRecommendationServiceError, "Residency restriction"):
                            rescore_saved_job("scored", NEW)
                    with database.get_connection() as connection:
                        self.assertEqual(connection.execute("SELECT * FROM candidate_assessments").fetchall(), stored)
                with_temp_review_database(run)


if __name__ == "__main__":
    unittest.main()
