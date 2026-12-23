"""JobLookup links identify no job, so every JobLookup record is its own posting.

Real cases (production copy, December 22, 2026): every JobLookup link carries the same
``uid`` (the alert account), so every record that stored it as its job ID was one
"posting" and one removal hid them all. The link's page name is no job ID either: it is
built from the title and city ("senior-data-engineer-job-in-austin-tx"), so two employers
can share one. Neither the stored ID nor the link is read for identity, in the app or in
the analytics model, for old and new records alike. The account number is synthetic.
"""
from pathlib import Path

import duckdb
import pytest

from src import candidate_assessments, database
from src.enrich_jobs import initialize_enrichment_tables
from src.enrichment_dispatch_membership import PostingMembership
from src.parsers.joblookup import parse_joblookup_email
from src.repositories import recommendation_repository as repo

UID = "10000001"
BASE = "https://joblookup.com/us/dispatch/job/jbe/"
SHARED_PAGE = "senior-data-engineer-job-in-austin-tx"
# (record, page name, title, alert token, stored status) of the real group.
REAL_GROUP = [
    ("principal", "principal-data-analytics-engineer-job-in-chandler-az",
     "Principal Data & Analytics Engineer", "a1", "removed"),
    ("finops", "senior-data-analyst-engineer-finops-job-in-tempe-az",
     "Senior Data Analyst Engineer- FinOps", "b1", "removed"),
    ("security", "senior-cyber-security-specialist-az-on-site-job-in-chandler-az",
     "Senior Cyber Security Specialist - AZ, On Site", "c1", "removed"),
    ("finops-again", "senior-data-analyst-engineer-finops-job-in-tempe-az",
     "Senior Data Analyst Engineer- FinOps", "d1", None),
    ("merchandising", "merchandising-data-science-manager-ai-ml-job-in-tempe-az",
     "Merchandising Data Science Manager (AI/ML)", "e1", None),
    ("software", "senior-software-engineer-analytics-compute-platform-team-job-in-chandler-az",
     "Senior Software Engineer; Analytics Compute Platform Team", "f1", None),
    ("owner", "senior-digital-product-owner-finops-job-in-tempe-az-1",
     "Senior Digital Product Owner (FinOps)", "g1", None),
    ("owner-again", "senior-digital-product-owner-finops-job-in-tempe-az-1",
     "Senior Digital Product Owner (FinOps)", "h1", None),
    ("remote", "senior-data-engineer-remote-job-in-menomonee-falls-wi",
     "Senior Data Engineer (Remote)", "i1", None),
    ("platform", "senior-data-platform-engineer-job-in-san-diego-ca",
     "Senior Data Platform Engineer", "j1", None),
    ("freelance", "data-engineer-remote-freelance-project-job-in-myrtle-point-or",
     "Data Engineer - Remote Freelance Project", "k1", None),
]
KEYS = [row[0] for row in REAL_GROUP]
# Two employers whose jobs JobLookup names identically, in every stored-ID and link shape.
LINK_SHAPES = {
    "different alert tokens": (f"?uid={UID}&t=1&tkn=a1&cmp=1&un=1", f"?uid={UID}&t=2&tkn=b2&cmp=2&un=1"),
    "identical links": (f"?uid={UID}&t=1&tkn=a1&cmp=1&un=1",) * 2,
    "bare page links": ("", ""),
    "trailing slash": ("/", ""),
}
STORED_IDS = {"no stored id": (None, None), "account uid": (UID, UID),
              "page name": (SHARED_PAGE, SHARED_PAGE), "mixed": (UID, None)}


def link(page, token, uid=UID):
    return f"{BASE}{page}?uid={uid}&t=1786647604&tkn={token}&cmp=5643&un=1"


def insert(connection, key, *, page, title, company, url, source_job_id=UID, email=None):
    connection.execute(
        "INSERT INTO raw_jobs (record_key, job_fingerprint, source, source_job_id, title, company_name,"
        " location, apply_url, email_message_id) VALUES (?, ?, 'joblookup', ?, ?, ?, 'Austin, TX', ?, ?)",
        [key, key, source_job_id, title, company, url, email or "email-" + key])


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "jobs.duckdb")
    initialize_enrichment_tables()
    return tmp_path / "jobs.duckdb"


@pytest.fixture
def real_group(db):
    with database.get_connection() as connection:
        for key, page, title, token, status in REAL_GROUP:
            insert(connection, key, page=page, title=title, company="Unknown company", url=link(page, token))
            if status:
                connection.execute("INSERT INTO application_status VALUES (?, ?, now())", [key, status])
    return db


def readers(connection):
    """Every grouping reader's view: record -> the set of records it groups with it."""
    repo._register_posting_associations(connection)
    repo._register_effective_application_status(connection)
    local = dict(connection.execute("SELECT record_key, local_key FROM posting_associations").fetchall())
    status_group = dict(connection.execute(
        "SELECT record_key, application_status_group FROM effective_application_status").fetchall())
    identities = candidate_assessments.job_identities(connection)
    membership = PostingMembership()

    def peers(mapping, key):
        return frozenset(other for other in mapping if mapping[other] == mapping[key])
    return {key: dict(graph=peers(local, key), status=peers(status_group, key), assessment=peers(identities, key),
                      dispatch=frozenset(row[0] for row in membership.members(connection, key)))
            for key in local}


def analytics_keys(path):
    model = (Path(__file__).resolve().parents[1] / "job_intelligence_dbt/models/staging/stg_jobs.sql").read_text()
    query = model.replace("{{ source('job_pipeline', 'raw_jobs') }}", "raw_jobs")
    assert "{{" not in query
    with duckdb.connect(str(path)) as connection:
        return dict(connection.execute(f"SELECT record_key, exact_posting_key FROM ({query})").fetchall())


@pytest.mark.parametrize("text", [
    f"Job title: Senior Data Engineer\nLocation: Austin, TX\n{BASE}{SHARED_PAGE}?uid={UID}&t=1",
    f"Job title: Senior Data Engineer\nLocation: Austin, TX\n{BASE}{SHARED_PAGE}",
])
def test_parser_stores_no_job_id(text):
    job, = parse_joblookup_email(text=text)
    assert job["source_job_id"] is None


@pytest.mark.parametrize("stored", STORED_IDS.values(), ids=STORED_IDS.keys())
@pytest.mark.parametrize("queries", LINK_SHAPES.values(), ids=LINK_SHAPES.keys())
def test_two_companies_sharing_a_page_name_stay_separate(db, queries, stored):
    jobs = {"acme": "Acme Analytics", "globex": "Globex Corporation"}
    with database.get_connection() as connection:
        for (key, company), query, source_job_id in zip(jobs.items(), queries, stored):
            insert(connection, key, page=SHARED_PAGE, title="Senior Data Engineer", company=company,
                   url=BASE + SHARED_PAGE + query, source_job_id=source_job_id)
    repo.update_application_status("acme", "removed")
    with database.get_connection() as connection:
        view = readers(connection)
        statuses = dict(connection.execute(
            "SELECT record_key, application_status FROM effective_application_status").fetchall())
        actions = connection.execute("SELECT record_key, status FROM application_status").fetchall()
        rows = connection.execute("SELECT record_key, source_job_id, apply_url FROM raw_jobs").fetchall()
    for key in jobs:
        assert set(view[key].values()) == {frozenset({key})}
    assert statuses == {"acme": "removed", "globex": "new"}
    assert actions == [("acme", "removed")]
    identities = {repo.exact_posting_identity("joblookup", sid, url, key) for key, sid, url in rows}
    identities |= {repo.association_source_identity("joblookup", sid, url, key) for key, sid, url in rows}
    assert identities == {"joblookup|record:acme", "joblookup|record:globex"}
    assert analytics_keys(db) == {"acme": "joblookup|record:acme", "globex": "joblookup|record:globex"}


def test_existing_uid_records_stop_grouping_and_every_action_stays_on_its_job(real_group):
    with database.get_connection() as connection:
        view = readers(connection)
        rows = {key: (status, owner) for key, status, owner in connection.execute(
            "SELECT record_key, application_status, application_status_record_key"
            " FROM effective_application_status").fetchall()}
        actions = sorted(connection.execute("SELECT record_key, status FROM application_status").fetchall())
    assert sorted(view) == sorted(KEYS)
    for key in KEYS:
        assert set(view[key].values()) == {frozenset({key})}, key
    for key, _, _, _, status in REAL_GROUP:
        assert rows[key] == ((status, key) if status else ("new", None)), key
    assert actions == sorted((key, status) for key, *_, status in REAL_GROUP if status)


def test_a_new_action_stays_on_its_own_record(real_group):
    repo.update_application_status("owner", "applied")
    with database.get_connection() as connection:
        readers(connection)
        statuses = dict(connection.execute(
            "SELECT record_key, application_status FROM effective_application_status").fetchall())
    assert statuses["owner"] == "applied" and statuses["owner-again"] == "new"
    assert statuses["finops"] == "removed" and statuses["finops-again"] == "new"


@pytest.mark.parametrize("url", [
    link(SHARED_PAGE, "x"), BASE + SHARED_PAGE, BASE + SHARED_PAGE + "/", f"{BASE}?uid={UID}",
    f"https://joblookup.com/us/jobs?uid={UID}", "https://www.linkedin.com/jobs/view/42/", "",
])
@pytest.mark.parametrize("source_job_id", [None, UID, SHARED_PAGE, "42"])
def test_no_fallback_reads_the_link_or_a_stored_id(url, source_job_id):
    built = repo.build_posting_identity("JobLookup", source_job_id, url, "r1", resolved_apply_url=url)
    assert (built.identity, built.identity_type, built.resolved_url) == ("joblookup|record:r1", "record_key", "")
    assert repo.exact_posting_identity("joblookup", source_job_id, url, "r1") == "joblookup|record:r1"
    assert repo.association_source_identity("joblookup", source_job_id, url, "r1") == "joblookup|record:r1"


def test_analytics_model_keeps_every_joblookup_record_separate(real_group):
    assert analytics_keys(real_group) == {key: "joblookup|record:" + key for key in KEYS}


def test_other_sources_keep_their_native_ids():
    assert repo.association_source_identity("glassdoor", "1010", link("a-job", "x"), "r") == "glassdoor|1010"
    assert repo.exact_posting_identity("linkedin", "42", None, "r") == "linkedin|42"
    assert repo.exact_posting_identity(
        "lever", None, "https://jobs.lever.co/acme/abc-123", "r") == "lever|lever:abc-123"
