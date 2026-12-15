"""Checks for the Indeed alert parser.

The location checks run offline. The mailbox inspection at the end is skipped
when Yahoo credentials are unavailable.
"""

import os
from pathlib import Path

from src.connectors.yahoo_imap import read_messages
from src.ingest_all import PARSERS
from src.parsers.indeed import LOCATION_PATTERN, parse_indeed_email


# Real location strings observed in Indeed alert emails.
VALID_LOCATIONS = (
    "Remote",
    "Hybrid",
    "On-site",
    "Onsite",
    "San Diego, CA",
    "San Diego, CA 92101",
    "Washington, DC",
    "United States",
    "California",
    "New Hampshire",
    "Michigan",
    "Georgia",
    "District of Columbia",
    "Puerto Rico",
)

# Real title fragments that follow " - " and must never be read as locations,
# otherwise the parser splits a title into a bogus company and location.
INVALID_LOCATIONS = (
    "AI Trainer",
    "II",
    "IV",
    "Application Developer",
    "Databricks",
    "Federal Client",
    "AWS Data Platform (Redshift, Glue, and Airflow)",
    "Biotech & Life Sciences",
    "P&C Insurance",
    "Analytics",
    "Senior Data Analyst",
)

SAMPLE_EMAIL = """
Senior Data Engineer
innoVet Health, LLC - United States
From $130,000 a year
Easily apply
Gather and translate business requirements.
https://www.indeed.com/rc/clk?jk=aaaaaaaaaaaaaaaa
Analytics Engineer - II
Volto - Remote
$100 - $110 an hour
Easily apply
6+ years of professional experience in data analytics.
https://www.indeed.com/rc/clk?jk=bbbbbbbbbbbbbbbb
Senior Quantitative Analyst - AI Trainer
DataAnnotation - New Hampshire
$50 - $100 an hour
https://www.indeed.com/rc/clk?jk=cccccccccccccccc
"""


def check_location_pattern() -> None:
    for location in VALID_LOCATIONS:
        assert LOCATION_PATTERN.fullmatch(location), (
            f"Location should be accepted: {location}"
        )

    for value in INVALID_LOCATIONS:
        assert not LOCATION_PATTERN.fullmatch(value), (
            f"Title fragment should be rejected: {value}"
        )

    print(
        f"Location pattern: {len(VALID_LOCATIONS)} accepted, "
        f"{len(INVALID_LOCATIONS)} rejected."
    )


def check_sample_email() -> None:
    jobs = parse_indeed_email(SAMPLE_EMAIL)

    parsed = [
        (job["title"], job["company_name"], job["location"])
        for job in jobs
    ]

    expected = [
        (
            "Senior Data Engineer",
            "innoVet Health, LLC",
            "United States",
        ),
        (
            "Analytics Engineer - II",
            "Volto",
            "Remote",
        ),
        (
            "Senior Quantitative Analyst - AI Trainer",
            "DataAnnotation",
            "New Hampshire",
        ),
    ]

    assert parsed == expected, parsed

    print(f"Sample email: {len(jobs)} jobs parsed as expected.")


MATCH_FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/parser_layout_corrections/indeed_match_single_job.txt"
MATCH_SUBJECT = "Data Engineer @ OnTrac"
VIEW = "https://cts.indeed.com/v3/example-view/example-token"


def match_message(subject: str = MATCH_SUBJECT, replacements: tuple[tuple[str, str], ...] = ()) -> dict:
    text = MATCH_FIXTURE.read_text(encoding="utf-8")
    for old, new in replacements:
        assert old in text, old
        text = text.replace(old, new)
    return {"text": text, "html": "", "links": [], "subject": subject}


def check_single_job_match_email() -> None:
    jobs = PARSERS["indeed"](match_message())
    assert jobs == [{
        "source": "indeed",
        "source_job_id": None,
        "title": "Data Engineer",
        "company_name": "OnTrac",
        "location": "Remote",
        "salary_text": "$104,800 - $157,200 a year",
        "description": "Work setting: Remote",
        "apply_url": VIEW,
    }], jobs
    # The "View job" tracker is kept, never a distinct "Apply now" link.
    apply = "https://cts.indeed.com/v3/example-apply/example-token"
    split = match_message(replacements=((f"Apply now: {VIEW}", f"Apply now: {apply}"),))
    assert [job["apply_url"] for job in PARSERS["indeed"](split)] == [VIEW]
    # Location with a ZIP code, job type and schedule lines are read verbatim.
    detailed = match_message(replacements=(
        ("\nRemote\nSalary:", "\nSan Diego, CA 92101\nSalary:"),
        ("Work setting: Remote\n", "Job type: Full-time\nSchedule: Overtime\nWork setting: Office, Remote\n"),
    ))
    assert [(job["location"], job["description"]) for job in PARSERS["indeed"](detailed)] == [
        ("San Diego, CA 92101", "Job type: Full-time; Schedule: Overtime; Work setting: Office, Remote")]


def check_match_email_needs_its_own_identity() -> None:
    cases = {
        "subject names another job": match_message("Data Engineer @ Other Company"),
        "subject is not a match subject": match_message("Your next career move could be here"),
        "no subject": match_message(""),
        "apply link only": match_message(replacements=((f"View job: {VIEW}\n", ""),)),
        "two view links": match_message(replacements=((f"View job: {VIEW}\n", f"View job: {VIEW}\nView job: {VIEW}\n"),)),
        "view link not an Indeed tracker": match_message(replacements=((f"View job: {VIEW}",
                                                                         "View job: https://cts.indeed.com.example/v3/a/b"),)),
        "card line is not a location": match_message(replacements=(("\nRemote\nSalary:", "\nGreat benefits\nSalary:"),)),
    }
    for label, message in cases.items():
        assert PARSERS["indeed"](message) == [], label
    # Non-alert Indeed mail (application status, recruiter message) has no match card.
    for subject, text in (
        ("Indeed Application: Senior Data Engineer", "Your application has been submitted.\nSenior Data Engineer\nExample Co\nRemote\n"),
        ("New Message from Example Co - Data Analyst", "Example Co sent you a message.\nView message: " + VIEW + "\n"),
    ):
        assert PARSERS["indeed"]({"text": text, "html": "", "links": [], "subject": subject}) == [], subject
    # The digest template still takes precedence and ignores the subject.
    assert len(parse_indeed_email(SAMPLE_EMAIL, subject=MATCH_SUBJECT)) == 3


def inspect_mailbox() -> None:
    try:
        messages = read_messages(
            folder_name="jobs/Indeed",
            limit=1,
            unread_only=False,
        )
    except ValueError as error:
        print(f"Skipping mailbox inspection: {error}")
        return

    if not messages:
        print("No Indeed messages found.")
        return

    message = messages[0]
    jobs = parse_indeed_email(message["text"], subject=message.get("subject"))

    print(f"\nEmail subject: {message['subject']}")
    print(f"Jobs extracted: {len(jobs)}")

    for number, job in enumerate(jobs, start=1):
        print(f"\nJob {number}")
        print(f"Title: {job['title']}")
        print(f"Company: {job['company_name']}")
        print(f"Location: {job['location']}")
        print(f"Salary: {job['salary_text'] or 'Not provided'}")
        print(f"Description: {(job['description'] or '')[:300]}")
        print(f"URL: {job['apply_url'][:150]}...")


def main() -> None:
    check_location_pattern()
    check_sample_email()
    check_single_job_match_email()
    check_match_email_needs_its_own_identity()

    if os.getenv("RUN_LIVE_EMAIL_TESTS") == "1":
        inspect_mailbox()
        return

    print("Skipping live Yahoo mailbox inspection.")


if __name__ == "__main__":
    main()


def test_offline_indeed_checks():
    check_location_pattern()
    check_sample_email()


def test_single_job_match_email():
    check_single_job_match_email()


def test_match_email_needs_its_own_identity():
    check_match_email_needs_its_own_identity()
