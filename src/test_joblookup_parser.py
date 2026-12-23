from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bs4 import BeautifulSoup

from src import candidate_assessments, database
from src.connectors.yahoo_imap import extract_email_content, extract_links
from src.parsers.joblookup import parse_joblookup_email
from src.repositories import recommendation_repository as repo
from src.test_candidate_assessments import initialize_ai_tables, profile, score


SAMPLE_TEXT = """
Hello,
welcome to JobLookup!
Check out these jobs below to get started:
Job title: Principal Data & Analytics Engineer
Location: New River, AZ
https://joblookup.com/us/dispatch/job/jbe/principal-data-analytics-engineer-job-in-chandler-az?uid=11346470&t=1786647604
------------------------------
Find more Analytics Engineer jobs here
"""

FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/authentic_email_replay/joblookup.html"


def test_joblookup_single_job_is_extracted() -> None:
    jobs = parse_joblookup_email(text=SAMPLE_TEXT)

    assert len(jobs) == 1
    assert jobs[0]["source"] == "joblookup"
    # No job ID: the uid is the alert account and the page name is built from title and city.
    assert jobs[0]["source_job_id"] is None
    assert jobs[0]["title"] == "Principal Data & Analytics Engineer"
    assert jobs[0]["company_name"] == "Unknown company"
    assert jobs[0]["location"] == "New River, AZ"
    assert jobs[0]["apply_url"].startswith("https://joblookup.com/us/dispatch/job/")


def test_current_digest_extracts_primary_jobs_and_preserves_record_keys() -> None:
    html = FIXTURE.read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")
    card_links = [a["href"] for a in soup.select("td.job-box a.a[href]")]
    message = EmailMessage()
    message.set_content(
        "Job title: Data Engineer - Remote Freelance Project\nLocation: Remote\n" + card_links[0],
        cte="quoted-printable",
    )
    message.add_alternative(html, subtype="html", cte="quoted-printable")
    text, html = extract_email_content(message)
    jobs = parse_joblookup_email(text=text, html=html, links=extract_links(html, text))
    assert [job["apply_url"] for job in jobs] == card_links
    assert [job["company_name"] for job in jobs] == [
        "NewtonX", "SinclairTA!123", "Enercon", "Jacobs Engineering Group", "RedCloud Consulting",
    ]
    assert [job["title"] for job in jobs] == [
        "Data Engineer - Remote Freelance Project",
        "Senior Data Engineer",
        "Lead Mechanical Design Engineer - Data Center (Remote)",
        "Civil Engineer, Data Center Site Development (Hybrid)",
        "Remote Controls Engineer for Hyperscale Data Centers",
    ]
    assert [job["location"] for job in jobs] == [
        "Remote", "Hunt Valley, Maryland, Remote", "Naperville, IL, Remote",
        "Clovis, NM, Hybrid", "Seattle, WA, Remote",
    ]
    assert [job["salary_text"] for job in jobs] == [
        None, "$102,000 - $136,000 per annum", "$100,000 - 160,800",
        "$111,000 - 148,000", "$125,000 - 145,000",
    ]
    assert all(job["source_job_id"] is None for job in jobs)
    metadata = {"email_message_id": "offline-joblookup-replay"}
    with TemporaryDirectory() as temporary, patch.object(
        database, "DATABASE_PATH", Path(temporary) / "jobs.duckdb"
    ):
        assert database.insert_jobs(jobs + [jobs[0]], metadata) == (5, 1)
        assert database.insert_jobs(jobs, metadata) == (0, 5)


def test_ambiguous_primary_link_does_not_borrow_a_recommendation() -> None:
    html = FIXTURE.read_text(encoding="utf-8")
    for failure in ("host", "conflicting action", "missing title", "missing company", "orphaned card"):
        soup = BeautifulSoup(html, "html.parser")
        first, second, *_ = soup.select("td.job-box")
        title = first.select_one("a.a")
        if failure == "host":
            title["href"] = title["href"].replace("joblookup.com", "notjoblookup.com")
        elif failure == "conflicting action":
            first.select("a[href]")[-1]["href"] = second.select_one("a.a")["href"]
        elif failure == "missing title":
            title.decompose()
        elif failure == "missing company":
            first.select_one("p.text.p span").decompose()
        else:
            del first["class"]
        assert parse_joblookup_email(text=SAMPLE_TEXT, html=str(soup)) == [], failure


def test_job_box_without_primary_metadata_is_not_counted_as_a_card() -> None:
    html = FIXTURE.read_text(encoding="utf-8").replace(
        "</table>", '<tr><td class="job-box"><a href="/help">Help</a></td></tr></table>',
        1,
    )
    assert len(parse_joblookup_email(html=html)) == 5


def test_legacy_observation_keeps_its_status_and_assessment_on_digest_replay() -> None:
    jobs = parse_joblookup_email(html=FIXTURE.read_text(encoding="utf-8"))
    first = jobs[0]
    legacy = parse_joblookup_email(
        text=f'Job title: {first["title"]}\nLocation: {first["location"]}\n{first["apply_url"]}',
    )[0]
    assert legacy["source_job_id"] is None and first["source_job_id"] is None
    # Records stored before the correction hold the account uid as their job ID.
    legacy["source_job_id"] = "10000001"
    assert first["apply_url"] == legacy["apply_url"]
    email_id = "historical-joblookup"
    other_email = "later-joblookup"
    original = database.create_record_key(legacy, email_id)
    replay = database.create_record_key(first, email_id)
    assert original == replay
    later = database.create_record_key(first, other_email)
    metadata = {"email_message_id": email_id}
    keys = {database.create_record_key(job, email_id) for job in jobs}
    assert len(keys) == 5

    with TemporaryDirectory() as temporary, patch.object(
        database, "DATABASE_PATH", Path(temporary) / "jobs.duckdb"
    ):
        assert database.insert_jobs([legacy], metadata) == (1, 0)
        repo.update_application_status(original, "applied")
        resume = "joblookup-legacy-resume"
        initialize_ai_tables()
        profile(resume)
        with database.get_connection() as connection:
            candidate_assessments.initialize(connection)
            candidate = candidate_assessments.register_candidate(connection, "Example", "Candidate")
            candidate_assessments.associate_resume(connection, candidate, resume, confirmed=True)
            identity = candidate_assessments.scoring_identity(connection, original)
            assessment_id, inserted = candidate_assessments.append_assessment(
                connection, candidate, identity, score(original, h=resume)
            )
            assert inserted
            original_action = connection.execute("SELECT * FROM application_status").fetchone()

        assert database.insert_jobs(jobs, metadata) == (4, 1)
        assert database.insert_jobs([first], {"email_message_id": other_email}) == (1, 0)
        with database.get_connection() as connection:
            repo._register_posting_associations(connection, has_attempts=False)
            repo._register_effective_application_status(connection)
            statuses = dict(connection.execute(
                "SELECT record_key, application_status FROM effective_application_status"
            ).fetchall())
            assert statuses == {key: "applied" if key == original else "new" for key in keys | {later}}
            assert connection.execute("SELECT * FROM application_status").fetchall() == [original_action]
            identities = candidate_assessments.job_identities(connection)
            assert len(set(identities.values())) == 6
            assert candidate_assessments.completed_record_keys(connection, resume) == {original}
            rows = [{"record_key": key} for key in keys | {later}]
            candidate_assessments.overlay_saved_scores(connection, resume, rows)
            assert {row["record_key"]: row["candidate_assessment_id"]
                    for row in rows if row.get("ai_score") is not None} == {original: assessment_id}


def main() -> None:
    test_joblookup_single_job_is_extracted()
    test_current_digest_extracts_primary_jobs_and_preserves_record_keys()
    test_ambiguous_primary_link_does_not_borrow_a_recommendation()
    test_job_box_without_primary_metadata_is_not_counted_as_a_card()
    test_legacy_observation_keeps_its_status_and_assessment_on_digest_replay()
    print("Joblookup parser tests passed.")


if __name__ == "__main__":
    main()
