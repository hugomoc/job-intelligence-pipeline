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


# Scoring-gate classifications captured on unmodified main b7cbacc before the
# P4 change: (category, matched_pattern). These must never change.
PRESERVED_SCORING_BASELINE = {
    "BI Developer": ("STRONG_MATCH", "business intelligence developer"),
    "BI Engineer": ("STRONG_MATCH", "business intelligence engineer"),
    "SQL Developer": ("POSSIBLE_MATCH", "sql developer"),  # a target since J-39
    "SQL Programmer": ("POSSIBLE_MATCH", None),
    "SQL Server Developer": ("POSSIBLE_MATCH", "sql developer"),  # a target since J-39
    "ETL Developer": ("STRONG_MATCH", "etl developer"),  # a target since J-39
    "Looker Developer": ("STRONG_MATCH", "looker"),
    "PySpark Developer": ("POSSIBLE_MATCH", None),
    "Data Engineer": ("STRONG_MATCH", "data engineer"),
    "Senior Data Engineer": ("STRONG_MATCH", "data engineer"),
    "Data Platform Engineer": ("POSSIBLE_MATCH", "data platform"),
    "Data Warehouse Engineer": ("STRONG_MATCH", "data warehouse engineer"),
    "Data Warehouse Developer": ("POSSIBLE_MATCH", "data warehouse"),
    "Snowflake Developer": ("STRONG_MATCH", "snowflake engineer"),
    "Analytics Engineer": ("STRONG_MATCH", "analytics engineer"),
    "Senior Analytics Engineer": ("STRONG_MATCH", "analytics engineer"),
    "Database Developer": ("POSSIBLE_MATCH", "database developer"),  # a target since J-39
    "Data Strategist": ("POSSIBLE_MATCH", None),
    "Analytics Strategist": ("POSSIBLE_MATCH", None),
}

DOTNET_DEVELOPER_TITLES = (
    ".NET/SQL Programmer",
    "SQL/.NET Developer",
    "C#/.NET Developer",
    ".NET Developer",
    ".net developer",
    "Senior .NET Developer",
    "Sr. .Net / SQL Programmer",
    ".NET/SQL Database Programmer",
    ".NET-SQL Developer",
    "C# .NET Developer",
    "Programmer - .NET",
    "Developer, .NET",
    "VB.NET Programmer",
    "Dotnet Developer",
    "Sr.Dot Net Developer",
)

PLATFORM_DEVELOPER_TITLES = (
    "CKAN Developer",
    "CKAN developer",
    "Senior CKAN Developer",
    "MMIS Developer",
    "Sr. MMIS Developer",
)

SALES_ACCOUNT_STRATEGIST_TITLES = (
    "Strategic Account Technology Strategist",
    "Strategic Account Technology - Strategist",
    "Strategic Accounts Strategist",
)


# Explicit .NET technology spellings, detected on the raw title.
EXPLICIT_DOTNET_TITLES = (
    ".NET Developer",
    ".NET/SQL Programmer",
    "SQL/.NET Developer",
    "ASP.NET Developer",
    "VB.NET Developer",
    "C#/.NET Developer",
    "Full Stack.Net Developer",
    "CSLA.Net Developer",
    "Dotnet Developer",
    "Sr.Dot Net Developer",
    "Facets Developer (Facets Extension, Azure, PL SQL, C#, . NET, SQ)",
)

# Ordinary "net" and lookalike words; scoring classification captured on
# unmodified main b7cbacc: (category, matched_pattern). These must not change.
NET_LOOKALIKE_SCORING_BASELINE = {
    "Net Zero Developer": ("POSSIBLE_MATCH", None),
    "Net-Zero Programmer": ("POSSIBLE_MATCH", None),
    "Net Revenue Developer": ("POSSIBLE_MATCH", None),
    "Sr. Net Zero Developer": ("POSSIBLE_MATCH", None),
    "NetSuite Developer": ("POSSIBLE_MATCH", None),
    "Network Developer": ("POSSIBLE_MATCH", None),
    "Internet Developer": ("POSSIBLE_MATCH", None),
    "Sr.Network Developer": ("POSSIBLE_MATCH", None),
    "Sr.NetSuite Developer": ("POSSIBLE_MATCH", None),
    ".Network Developer": ("POSSIBLE_MATCH", None),
    ".NetSuite Developer": ("POSSIBLE_MATCH", None),
    "SQL Programmer": ("POSSIBLE_MATCH", None),
    "SQL Server Developer": ("POSSIBLE_MATCH", "sql developer"),  # a target since J-39
    ".NET ETL Developer": ("STRONG_MATCH", "etl developer"),  # a target since J-39
    "Data Warehouse Developer – .NET": ("POSSIBLE_MATCH", "data warehouse"),
}


def test_ordinary_net_titles_are_not_treated_as_dotnet() -> None:
    for title in ("Net Zero Developer", "Net-Zero Programmer", "Net Revenue Developer",
                  "Sr. Net Zero Developer"):
        result = classify_scoring_title(title)
        assert (result.category, result.matched_pattern) == NET_LOOKALIKE_SCORING_BASELINE[title], title


def test_net_lookalike_titles_keep_main_scoring_classification() -> None:
    for title, (category, pattern) in NET_LOOKALIKE_SCORING_BASELINE.items():
        result = classify_scoring_title(title)
        assert (result.category, result.matched_pattern) == (category, pattern), title


def test_explicit_dotnet_spellings_remain_excluded() -> None:
    for title in EXPLICIT_DOTNET_TITLES:
        result = classify_scoring_title(title)
        assert (result.category, result.matched_pattern) == (FILTERED_OUT, "dotnet developer"), title
        assert classify_job_title(title).category == POSSIBLE_MATCH, title


def test_preserve_list_scoring_classification_unchanged_from_main() -> None:
    for title, (category, pattern) in PRESERVED_SCORING_BASELINE.items():
        result = classify_scoring_title(title)
        assert (result.category, result.matched_pattern) == (category, pattern), title
        assert result.category != FILTERED_OUT, title


def test_scoring_gate_excludes_dotnet_programmer_and_developer_titles() -> None:
    for title in DOTNET_DEVELOPER_TITLES:
        assert classify_scoring_title(title).category == FILTERED_OUT, title
        assert classify_job_title(title).category == POSSIBLE_MATCH, title


def test_scoring_gate_excludes_non_target_platform_developers() -> None:
    for title in PLATFORM_DEVELOPER_TITLES:
        assert classify_scoring_title(title).category == FILTERED_OUT, title
        assert classify_job_title(title).category == POSSIBLE_MATCH, title


def test_scoring_gate_excludes_strategic_account_strategists_only() -> None:
    for title in SALES_ACCOUNT_STRATEGIST_TITLES:
        assert classify_scoring_title(title).category == FILTERED_OUT, title
        assert classify_job_title(title).category == POSSIBLE_MATCH, title
    for title in ("Data Strategist", "Analytics Strategist", "Senior Data Strategist",
                  "Data and Analytics Strategist", "Technology Strategist",
                  "Strategic Account Data Strategist"):
        assert classify_scoring_title(title).category != FILTERED_OUT, title


def test_new_scoring_exclusions_do_not_override_target_or_generic_titles() -> None:
    # .NET alone, SQL alone, generic database/programmer titles, data-role
    # titles that mention .NET or a platform keep their classification.
    for title in ("SQL Programmer", "SQL Developer", "Database Developer", "Programmer Analyst",
                  ".NET Data Engineer", "BI Developer (.NET)", "Data Engineer - CKAN",
                  "Data Analyst developer Neo4j MongoDb CKAN SOLR DKAN Socrata",
                  "Network Developer", "Data Warehouse Developer - .NET Migration",
                  ".NET ETL Developer", "PySpark / .NET Developer", "MMIS Data Warehouse Developer"):
        assert classify_scoring_title(title) == classify_job_title(title), title
        assert classify_scoring_title(title).category != FILTERED_OUT, title


def test_vendor_product_titles_are_left_unhandled() -> None:
    # EUNA is a vendor/product brand (Euna Budget), not a platform term.
    for title in ("EUNA Developer", "EUNA Budget Senior Developer"):
        assert classify_scoring_title(title).category == POSSIBLE_MATCH, title


def main() -> None:
    test_normalization()
    test_strong_titles()
    test_possible_titles()
    test_filtered_titles()
    test_primary_role_precedence()
    test_false_substring_matches()
    test_scoring_title_policy_keeps_non_scoring_classification()
    test_scoring_queues_filter_titles_and_keep_rule_zero_and_residency()
    test_preserve_list_scoring_classification_unchanged_from_main()
    test_scoring_gate_excludes_dotnet_programmer_and_developer_titles()
    test_scoring_gate_excludes_non_target_platform_developers()
    test_scoring_gate_excludes_strategic_account_strategists_only()
    test_new_scoring_exclusions_do_not_override_target_or_generic_titles()
    test_vendor_product_titles_are_left_unhandled()
    test_ordinary_net_titles_are_not_treated_as_dotnet()
    test_net_lookalike_titles_keep_main_scoring_classification()
    test_explicit_dotnet_spellings_remain_excluded()
    print("Job title filter tests passed.")


if __name__ == "__main__":
    main()
