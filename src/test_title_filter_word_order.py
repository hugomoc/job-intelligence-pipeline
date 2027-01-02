"""J-39: target jobs are recognised whatever the word order, punctuation or extra data/BI word.

Before, ``classify_job_title`` gave these titles no ``matched_pattern``, so the daily queue, the
Jobs page and the scoring list all treated them as outside the target roles.
"""
from __future__ import annotations

import pytest

from src.job_title_filter import (
    FILTERED_OUT, POSSIBLE_MATCH, STRONG_MATCH, classify_job_title, classify_scoring_title, normalize_job_title,
)

REQUESTED = (
    "Looker / LookML",
    "Looker / LookML Solution Architect",
    "LookML Developer",
    "Looker Consultant",
    "Senior Looker Analyst",
    "ETL Developer",
    "ETL Informatica Developer",
    "Informatica Developer",
    "SQL Developer",
    "SQL/ETL Developer",
    "Database Developer",
    "Data Modeler",
    "Snowflake Architect",
    "Data Eng / Snowflake",
    "Analyst, Business Intelligence",
    "Developer, Business Intelligence",
    "Engineer, Business Intelligence",
)

# The same jobs written another way: order, punctuation, seniority, level, place or contract words.
SAME_JOB = (
    ("Business Intelligence Analyst", "Analyst, Business Intelligence", "Analyst - Business Intelligence",
     "Analyst (Business Intelligence)", "Sr. Analyst, BI", "Senior Analyst, Business Intelligence - Remote",
     "Lead Analyst: Business Intelligence", "Analyst II | Business Intelligence", "Analyst, Business Intelligence & Insights",
     "Business Intelligence Senior Analyst", "Analyst, Business Intelligence - Marketing and Customer Analytics",
     "Analyst, Business Intelligence Job Details | Royal Caribbean Cruises Ltd"),
    ("Business Intelligence Engineer", "Engineer, Business Intelligence", "Engineer – Business Intelligence",
     "Sr. Engineer, Business Intelligence | IT Research Solutions | Onsite SD HQ"),
    ("Business Intelligence Developer", "Developer, Business Intelligence", "Developer II - Business Intelligence",
     "Sr Developer Business Intelligence", "Business Intelligence Solutions Developer", "BI Report Developer"),
    ("Data Engineer", "Engineer, Data", "Senior Engineer, Data (Remote)", "Staff Engineer (Data)", "Data Eng",
     "Sr. Data Eng - Snowflake", "Senior Engineer, Data Engineering"),
    ("Data Analyst", "Analyst, Data", "Senior Analyst - Data"),
    ("Data Architect", "Architect, Data", "Senior Architect - Data"),
    ("ETL Developer", "Developer, ETL", "ETL Developer (100% REMOTE/NO C2C)", "Senior ETL Developer",
     "ETL Developer - Informatica & PL/SQL", "ETL / Informatica Developer", "ELT Developer",
     "Data Warehouse and ETL Developer", "ETL/SQL Developer", "ETL Developer - Oracle & Informatica",
     "ETL Developer, Sales Support Systems"),
    ("SQL Developer", "Developer, SQL", "SQL Developer - Microsoft SQL Server", "SQL Server Developer", "PL/SQL Developer",
     "T-SQL Developer"),
    ("Database Developer", "Developer - Database", "Database Developer, Mid", "SQL Database Developer"),
    ("Data Modeler", "Modeler, Data", "Data Modeler (Remote)", "Sr. Data Modeler", "Data Modeller", "Data Modeler / Analyst - Healthcare"),
    ("Snowflake Architect", "Architect, Snowflake", "Snowflake Solution Architect", "Architect - Snowflake"),
    ("Looker Developer", "Looker / LookML", "LookML / Looker", "Developer, Looker", "Looker/LookML Architect",
     "Senior Looker SME", "Reports & Visualization Developer - Looker", "Looker", "Senior LookML Developer (Remote)"),
)

# The same families with another role or plural, from the December 30 run log.
OTHER_ROLES = (
    "Enterprise Looker & LookML Architecture Lead", "Snowflake Data Analytics & Engineering Specialist",
    "Data Engineering Lead", "Data Engineering Team Lead", "Technical Lead – Cloud Data Engineering", "Architect, Data Engineering",
    "Senior Data Engineering Consultant", "Senior Specialist - Data Engineering", "Data Engineers - Multiple Positions",
    "Analytics Engineering Solutions Architect", "Senior BI Consultant", "Business Intelligence (BI) Consultant",
    "Business Intelligence Specialist", "Business Intelligence Lead", "Business Intelligence Programmer Analyst",
    "Data Warehouse Developer", "Data Warehouse Specialist", "BigData Engineer", "Big Data Developer",
    "Data Integration Specialist", "Senior Data Platform Architect - AWS", "Cloud Data Platform Architect & Engineer",
    "Healthcare ETL Analyst", "Senior SQL Analyst", "ETL and BI Reporting Lead", "Informatica MDM Technical Specialist",
    "REMOTE _ Informatica IICS & IDQ Developer", "Senior Integration Engineer – Informatica Cloud",
)

# Junior, management and every earlier exclusion still win, also when the words are in another order.
STAY_OUT = (
    "Storage Engineer",
    "DevOps Engineer",
    "Software Engineer",
    "SQL Database Administrator",
    "Business Intelligence Manager",
    "Junior ETL Developer",
)
STAY_FILTERED = (
    "Jr. SQL Developer", "Entry Level Data Modeler", "Looker Developer Intern", "Graduate Analyst, Business Intelligence",
    "Manager, Business Intelligence", "Director, Business Intelligence", "Data Engineering Manager",
    "Software Engineer, Looker", "Software Developer - SQL", "Full Stack Developer (SQL)", "Java Developer - ETL",
    "Oracle Developer / SQL", "QA Analyst, Business Intelligence", "Oracle DBA / SQL Developer", "Database Administrator / Developer",
    "Product Manager, Looker", "Data Scientist / SQL Developer", "Application Developer, SQL",
)
NOT_TARGETS = (
    # exclusions written in another order or with a hyphen never become targets
    "Engineer, Software - Data", "Engineer, DevOps", "Analyst, Business - SQL (Remote in Florida)", "Analyst, Finance",
    "Full-Stack Developer, SQL", "Business Intelligence Front-End Developer", "Java/SQL Developer", "Java/ETL Developer",
    "Salesforce/SQL Developer", "Full Stack/SQL Developer", "C#/SQL Developer",
    "Oracle Database Developer (8+ years)", "Oracle PL/SQL Developer", "Developer, Java / SQL",
    # management and sales words without one of the earlier patterns
    "Looker Development Manager", "SQL Developer Manager", "Head of ETL Developers", "Sales Engineer, Looker",
    "Customer Engineer, Looker", "Account Executive - Looker", "Looker Support Engineer", "Database Developer Advocate",
    "Looker Recruiter", "QA ETL Developer", "Looker Trainer",
    # the other meanings of "data", "database" and "architect"
    "Engineer, Data Center", "Engineer - Data Centers & Power", "Principal Engineer Data Center Controls",
    "Architect, Data Center", "Data Center Engineer", "Staff Engineer, Tactical Data Links", "Data Entry Clerk",
    "Landscape Architect", "Solution Architect", "Simulation Data Modeler", "3D Modeler", "Financial Modeler",
    "Electrical Engineer, Data Centers - Remote (U.S.)", "Systems Engineer - MBSE & Data Analytics (Onsite San Diego)",
    "Senior Engineer, Hyperscale Analytics", "Staff Engineer, Workload Analytics",
    "Principal Engineer, System Performance Analytics",
    "EDI Developer - SQL, Claims routing", "Batch Developer (COBOL, UNIX/C/SQL)", "Mechanical Engineer - Snowflake",
    "Business Developer, Snowflake", "Snowflake Account Executive", "Informatica", "SQL", "Snowflake", "Data",
    "Data Warehouse Associate", "Warehouse Lead", "Data Integration Manager", "Looker Account Executive", "Looker Sales Specialist",
    "Business Intelligence Sales Lead", "Enterprise Data Engineering Leader, Cloud & AI", "Business Intelligence Coordinator",
    "Full Stack Data Engineering Instructor - Remote", "Remote BI Expert: Shape How AI Learns Analytics",
    "WEKA Data Platform Administrator (Remote US)", "Distributed Systems Engineer (Data Platform)", "Data Platform Product Manager",
    "Business Intelligence", "ETL", "Developer", "Engineer", "Analyst", "Architect", "Onlooker Developer",
)


def accepted(title: str) -> bool:
    found = classify_job_title(title)
    return found.category in (STRONG_MATCH, POSSIBLE_MATCH) and found.matched_pattern is not None


@pytest.mark.parametrize("title", REQUESTED)
def test_requested_titles_are_target_roles(title):
    assert accepted(title), classify_job_title(title)
    assert accepted(title.upper()) and accepted(title.lower())
    assert classify_scoring_title(title) == classify_job_title(title)


@pytest.mark.parametrize("title", [title for titles in SAME_JOB for title in titles])
def test_word_order_punctuation_and_extra_data_words_do_not_matter(title):
    assert accepted(title), classify_job_title(title)


@pytest.mark.parametrize("title", OTHER_ROLES)
def test_other_roles_of_the_same_families_are_targets(title):
    assert accepted(title), classify_job_title(title)
    assert classify_scoring_title(title).category != FILTERED_OUT


@pytest.mark.parametrize("plain, other", [
    ("Business Intelligence Analyst", "Analyst, Business Intelligence"),
    ("Business Intelligence Engineer", "Engineer, Business Intelligence"),
    ("Business Intelligence Developer", "Developer, Business Intelligence"),
    ("Data Engineer", "Engineer, Data"), ("Data Analyst", "Analyst, Data"), ("Data Architect", "Architect, Data"),
    ("Analytics Engineer", "Engineer, Analytics"), ("Snowflake Developer", "Developer, Snowflake"),
    ("ETL Developer", "Developer, ETL"), ("SQL Developer", "Developer, SQL"), ("Data Modeler", "Modeler, Data"),
    ("Snowflake Architect", "Architect, Snowflake"), ("Looker Consultant", "Consultant, Looker"),
    ("Data Engineer Snowflake", "Data Eng / Snowflake"),
])
def test_another_word_order_gets_the_same_answer(plain, other):
    first, second = classify_job_title(plain), classify_job_title(other)
    assert first.matched_pattern is not None
    assert (first.category, first.score, first.matched_pattern) == (second.category, second.score, second.matched_pattern)


@pytest.mark.parametrize("title", STAY_OUT)
def test_requested_exclusions_stay_out(title):
    assert not accepted(title), classify_job_title(title)


@pytest.mark.parametrize("title", STAY_FILTERED)
def test_junior_management_and_earlier_exclusions_still_win(title):
    assert classify_job_title(title).category == FILTERED_OUT, classify_job_title(title)


@pytest.mark.parametrize("title", NOT_TARGETS)
def test_unrelated_titles_do_not_get_in(title):
    assert not accepted(title), classify_job_title(title)


@pytest.mark.parametrize("title", [
    "SQL/.NET Developer", ".NET-SQL Developer", "Developer, SQL / .NET", "Database Developer (.NET)", "SharePoint / SQL Developer",
    "ServiceNow SQL Developer", "Web Developer / SQL Developer", "MMIS SQL Developer",
])
def test_scoring_exclusions_still_win(title):
    """A title the scoring list refuses is not searched for either."""
    assert classify_scoring_title(title).category == FILTERED_OUT, classify_scoring_title(title)
    assert not accepted(title)


@pytest.mark.parametrize("title", ["Analyst, Business Intelligence", "Data Eng / Snowflake", "Looker / LookML"])
def test_stored_normalized_title_does_not_change(title):
    """Duplicate detection and job identity use it: an abbreviation is read for the decision only."""
    assert classify_job_title(title).normalized_title == normalize_job_title(title)
    assert "data eng snowflake" == normalize_job_title("Data Eng / Snowflake")


@pytest.mark.parametrize("title, gaps", [
    ("Tableau / SQL Developer", ["Tableau"]), ("SQL Developer - Databricks", ["Databricks"]),
    ("Analyst, Business Intelligence (Power BI)", ["Power BI"]), ("Power BI Report Developer", ["Power BI"]),
    ("SAP ETL Developer", ["SAP"]), ("Data Modeler - Palantir Foundry", ["Palantir Foundry"]),
    ("Looker Developer", []), ("ETL Developer", []), ("Analyst, Business Intelligence", []),
])
def test_tools_missing_from_the_resume_are_still_left_out(title, gaps):
    from src.job_admission import evaluate_job_admission
    from src.targeted_enrichment import relevant_missing_jd
    resume = {"production_skills": ["SQL", "Looker", "Snowflake"], "target_roles": ["Data Engineer"]}
    job = {"title": title, "description": "", "record_key": "k", "application_status": "new"}
    found = evaluate_job_admission(job, resume).critical_skill_gaps
    assert found == gaps
    assert relevant_missing_jd(dict(job, critical_skill_gaps=found)) is (accepted(title) and not gaps)


@pytest.mark.parametrize("title, wanted", [
    *((title, True) for title in REQUESTED), *((title, False) for title in STAY_OUT),
])
def test_every_reader_of_the_title_agrees(title, wanted):
    """Daily queue, retries, the run log's reason, the Jobs page bucket and its link note."""
    from src.targeted_enrichment import _irrelevant_reason, _relevant_posting, first_attempt
    from src.ui.job_links import automatic_recovery_applies
    from src.ui.job_visibility import REVIEW_BUCKET_LOW_FIT, REVIEW_BUCKET_NEEDS_REVIEW, classify_job_fit_bucket
    job = {"title": title, "record_key": "k", "application_status": "new", "description": None, "attempt_count": 0,
           "critical_skill_gaps": [], "ai_score": None}
    assert first_attempt(job) is wanted
    assert _relevant_posting(job, [job]) is wanted
    assert _irrelevant_reason(job, [job]).startswith("the title is not a target role") is not wanted
    assert automatic_recovery_applies(job) is wanted
    assert classify_job_fit_bucket(job) == (REVIEW_BUCKET_NEEDS_REVIEW if wanted else REVIEW_BUCKET_LOW_FIT)


def test_scoring_list_takes_the_requested_titles():
    """With a full description that shows few of the resume's skills, only the title lets a job in."""
    from src import database
    from src.repositories import recommendation_repository as repository
    from src.test_candidate_assessments import NEW, migrate
    from src.test_recommendation_repository import seed_job, with_temp_review_database

    text = ("Responsibilities: Work with colleagues on requirements, documents and meetings. "
            "Requirements: Clear writing, planning, testing, documentation and collaboration. ") * 12

    def run():
        migrate(keys=())
        for index, title in enumerate((*REQUESTED, *STAY_OUT, "SQL/.NET Developer")):
            seed_job(f"t{index}", text, title, source="linkedin")
            with database.get_connection() as connection:
                connection.execute("UPDATE raw_jobs SET source_job_id=? WHERE record_key=?", [str(9_000_000 + index), f"t{index}"])
        found = {job["title"] for job in repository.load_candidate_jobs(NEW, "model", 100, 0, reuse_any_model=True)}
        assert found == set(REQUESTED)

    with_temp_review_database(run)
