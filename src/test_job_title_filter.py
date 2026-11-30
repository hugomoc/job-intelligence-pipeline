from src.job_title_filter import (
    FILTERED_OUT,
    POSSIBLE_MATCH,
    STRONG_MATCH,
    classify_job_title,
    classify_scoring_title,
    normalize_job_title,
)


STRONG_TITLES = (
    "Senior Data Engineer",
    "Principal Data Engineer, Analytics",
    "Sr. Data Engineer - Snowflake",
    "Data Engineer III",
    "Senior Analytics Engineer",
    "Analytics Engineer, Growth",
    "Senior Analytics Engineer - Data Platform",
    "BI Data Engineer",
    "Senior BI Developer",
    "Business Intelligence Engineer",
    "Snowflake Data Engineer",
    "Looker Developer",
    "Senior Looker Developer",
    "Analytics Architect",
    "Data Warehouse Engineer",
    "ETL Engineer",
    "Senior Data & Analytics Engineer",
    "Data Engineer - Machine Learning Platform",
    "Senior Data Engineer - Azure",
    "Analytics Engineer - BigQuery",
    "Analytics Engineer - GCP",
    "Data Engineer - Kafka",
    "Analytics Engineer - Tableau",
)

POSSIBLE_TITLES = (
    "Senior Data Analyst",
    "Senior BI Analyst",
    "Data Analyst",
    "Data Architect",
    "Data Platform Engineer",
    "Database Engineer",
    "Reporting Developer",
    "Solutions Architect - Data",
    "Data Business Analyst",
)

FILTERED_TITLES = (
    "Remote Software Engineer III - ML-Driven Asset Analytics",
    "Senior Software Engineer",
    "Software Engineer - Data Analytics",
    "Backend Software Engineer - Data Platform",
    "Frontend Engineer",
    "Full Stack Engineer",
    "Machine Learning Engineer",
    "Senior Machine Learning Engineer",
    "ML Engineer - Analytics Platform",
    "AI Engineer",
    "Senior Data Scientist",
    "Applied Scientist",
    "DevOps Engineer",
    "Site Reliability Engineer",
    "Database Administrator",
    "Oracle DBA",
    "Product Manager - Data Platform",
    "Technical Product Manager - Analytics",
    "Financial Analyst",
    "Marketing Analyst",
    "Junior Data Engineer",
    "Data Engineering Manager",
    "Director of Data Engineering",
)


def test_normalization() -> None:
    assert normalize_job_title(" Sr. BI Engineer - Remote, US ") == (
        "senior business intelligence engineer"
    )
    assert normalize_job_title("Analytics Engineer, Growth") == (
        "analytics engineer growth"
    )


def test_strong_titles() -> None:
    for title in STRONG_TITLES:
        assert classify_job_title(title).category == STRONG_MATCH, title


def test_possible_titles() -> None:
    for title in POSSIBLE_TITLES:
        assert classify_job_title(title).category == POSSIBLE_MATCH, title


def test_filtered_titles() -> None:
    for title in FILTERED_TITLES:
        assert classify_job_title(title).category == FILTERED_OUT, title


def test_primary_role_precedence() -> None:
    assert classify_job_title(
        "Software Engineer - Data Analytics"
    ).category == FILTERED_OUT
    assert classify_job_title(
        "Data Engineer - Analytics Platform"
    ).category == STRONG_MATCH
    assert classify_job_title(
        "ML Engineer - Data Platform"
    ).category == FILTERED_OUT
    assert classify_job_title(
        "Data Engineer - ML Platform"
    ).category == STRONG_MATCH


def test_false_substring_matches() -> None:
    assert classify_job_title(
        "Retail Data Engineer"
    ).category == STRONG_MATCH
    assert classify_job_title(
        "Business Intelligence Engineer"
    ).matched_pattern == "business intelligence engineer"


def test_scoring_title_policy_keeps_non_scoring_classification() -> None:
    exclusions = (
        "SVP, Customer Relationship Management",
        "SVP, Revenue Operations",
        "Global Resource Management Leader, Professional Services",
        "Senior Workforce Management Analyst",
        "Senior Sage 300 Developer",
        "SharePoint / Power Platform Developer",
        "Ansible Developer",
        "Senior ServiceNow Developer",
        "Web Developer | Active Secret clearance",
    )
    for title in exclusions:
        assert classify_scoring_title(title).category == FILTERED_OUT, title
        assert classify_job_title(title).category == POSSIBLE_MATCH, title
    for title in (*STRONG_TITLES, *POSSIBLE_TITLES,
                  "Lead Data Analytics Engineer", "Staff Data Engineer",
                  "Senior Analyst/Developer", "Data Engineer, Power Platform"):
        assert classify_scoring_title(title) == classify_job_title(title), title


def test_scoring_queues_filter_titles_and_keep_rule_zero_and_residency() -> None:
    from src import database, score_jobs_ai
    from src.repositories import recommendation_repository as repository
    from src.test_candidate_assessments import JD, NEW, migrate
    from src.test_recommendation_repository import seed_job, with_temp_review_database

    def seed(key, title, rule_score, description=JD):
        seed_job(key, description, title, source="linkedin")
        with database.get_connection() as connection:
            connection.execute(
                "UPDATE raw_jobs SET source_job_id=? WHERE record_key=?",
                [str(int.from_bytes(key.encode("utf-8"))), key],
            )
            connection.execute("UPDATE job_matches SET match_score=? WHERE record_key=?", [rule_score, key])

    def run():
        migrate(keys=())
        exclusions = (
            "SVP, Customer Relationship Management",
            "SVP, Revenue Operations",
            "Global Resource Management Leader, Professional Services",
            "Senior ServiceNow Developer",
        )
        retained = ("Lead Data Analytics Engineer", "Staff Data Engineer", "Business Intelligence Engineer",
                    "Senior Analyst/Developer", "Data Engineer, Power Platform")
        for index, title in enumerate(exclusions):
            seed(f"excluded-{index}", title, 60)
        for index, title in enumerate(retained):
            seed(f"retained-{index}", title, 0)
        seed("geo-blocked", "Senior Data Engineer", 90, "California residents cannot apply.\n" + JD)
        expected = {f"retained-{i}" for i in range(len(retained))}
        current = repository.load_candidate_jobs(NEW, "model", 100, 0, reuse_any_model=True)
        assert {job["record_key"] for job in current} == expected
        assert {job["record_key"] for job in score_jobs_ai.load_candidate_jobs(100, 0)} == expected
        assert repository.load_candidate_jobs(NEW, "model", 1, 0, reuse_any_model=True)[0] == current[0]
        assert score_jobs_ai.load_candidate_jobs(1, 0)[0]["record_key"] in expected

    with_temp_review_database(run)


def main() -> None:
    test_normalization()
    test_strong_titles()
    test_possible_titles()
    test_filtered_titles()
    test_primary_role_precedence()
    test_false_substring_matches()
    test_scoring_title_policy_keeps_non_scoring_classification()
    test_scoring_queues_filter_titles_and_keep_rule_zero_and_residency()
    print("Job title filter tests passed.")


if __name__ == "__main__":
    main()
