"""JobRight intake contract using explicitly reconstructed fixtures."""

from email.message import EmailMessage
from pathlib import Path

import pytest

from src import ingest_all
from src.connectors.yahoo_imap import extract_email_content, extract_links


FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures"
POSTING_ROOT = "https://jobright.ai/jobs/info/"
FIRST_ID = "111111111111111111111111"
SECOND_ID = "222222222222222222222222"
THIRD_ID = "333333333333333333333333"
FOURTH_ID = "444444444444444444444444"
FIRST_URL = f"{POSTING_ROOT}{FIRST_ID}"
SECOND_URL = f"{POSTING_ROOT}{SECOND_ID}"
THIRD_URL = f"{POSTING_ROOT}{THIRD_ID}"
FOURTH_URL = f"{POSTING_ROOT}{FOURTH_ID}"
FIELDS = ("source", "source_job_id", "title", "company_name", "location", "apply_url")

CURATED_TEXT = """Here are today's top matches.

Northwind Data, LLC
Big Data · Growth Stage
93%
Analytics Engineer
$145K/yr - $175K/yr
Westport, CT
17 minutes ago ·
APPLY NOW

Paper & Timber Co.
Information Technology · Public
89%
Senior Data Engineer
Remote
2 hours ago ·
APPLY NOW
"""


def parse_message(*, html="", text=""):
    message = EmailMessage()
    if html and text:
        message.set_content(text)
        message.add_alternative(html, subtype="html")
    elif html:
        message.set_content(html, subtype="html")
    else:
        message.set_content(text)
    message_text, message_html = extract_email_content(message)
    links = extract_links(message_html, message_text)
    return ingest_all.PARSERS["jobright"]({
        "text": message_text,
        "html": message_html,
        "links": links,
    })


def bindings(jobs):
    return [tuple(job[field] for field in FIELDS) for job in jobs]


def card(*, title, company, location, title_url, apply_url):
    # Small synthetic neighboring cards for explicit boundary cases.
    return f"""
    <table role="presentation">
      <tr><td>{company}</td></tr>
      <tr><td><a href="{title_url}">{title}</a></td></tr>
      <tr><td>{location}</td></tr>
      <tr><td><a href="{apply_url}">APPLY NOW</a></td></tr>
    </table>
    """


def good_second_card():
    return card(
        title="Business Intelligence Developer",
        company="Redwood Systems, LLC",
        location="Denver, CO",
        title_url=SECOND_URL,
        apply_url=SECOND_URL,
    )


SECOND_BINDING = (
    "jobright", SECOND_ID, "Business Intelligence Developer",
    "Redwood Systems, LLC", "Denver, CO", SECOND_URL,
)


def test_match_badges_preserve_every_field_on_its_own_card():
    html = (FIXTURES / "jobright_curated_reconstructed.html").read_text()
    assert bindings(parse_message(html=html, text=CURATED_TEXT)) == [
        ("jobright", FIRST_ID, "Analytics Engineer", "Northwind Data, LLC", "Westport, CT", FIRST_URL),
        ("jobright", SECOND_ID, "Senior Data Engineer", "Paper & Timber Co.", "Remote", SECOND_URL),
    ]


def test_industry_and_stage_rows_are_not_posting_titles():
    html = (FIXTURES / "jobright_industry_reconstructed.html").read_text()
    assert bindings(parse_message(html=html)) == [
        ("jobright", THIRD_ID, "Business Intelligence Engineer", "Harbor Analytics, Inc.", "Minneapolis, MN", THIRD_URL),
        ("jobright", FOURTH_ID, "ETL and BI Reporting Lead", "Stone & Vale, Ltd.", "Remote", FOURTH_URL),
    ]


@pytest.mark.parametrize(
    ("title", "company", "posting_url"),
    [
        ("Analytics Engineer", "", FIRST_URL),
        ("", "Harbor Analytics", FIRST_URL),
        ("Analytics Engineer", "Harbor Analytics", POSTING_ROOT),
    ],
    ids=["missing-company", "missing-title", "missing-posting-id"],
)
def test_incomplete_card_never_borrows_from_its_neighbor(title, company, posting_url):
    first = card(
        title=title,
        company=company,
        location="Remote",
        title_url=posting_url,
        apply_url=posting_url,
    )
    assert bindings(parse_message(html=first + good_second_card())) == [SECOND_BINDING]


def test_conflicting_title_and_apply_posting_ids_do_not_bind_either_to_first_card():
    first = card(
        title="Analytics Engineer",
        company="Harbor Analytics",
        location="Remote",
        title_url=FIRST_URL,
        apply_url=FOURTH_URL,
    )
    assert bindings(parse_message(html=first + good_second_card())) == [SECOND_BINDING]


def test_card_local_posting_link_wins_over_unrelated_message_link_order():
    first = card(
        title="Analytics Engineer",
        company="Harbor Analytics",
        location="Remote",
        title_url=FIRST_URL,
        apply_url=FIRST_URL,
    )
    text = f"""Analytics opportunities
{SECOND_URL}
{FIRST_URL}
Harbor Analytics
Analytics Engineer
Remote
APPLY NOW

Redwood Systems, LLC
Business Intelligence Developer
Denver, CO
APPLY NOW
"""
    assert bindings(parse_message(html=first + good_second_card(), text=text)) == [
        ("jobright", FIRST_ID, "Analytics Engineer", "Harbor Analytics", "Remote", FIRST_URL),
        SECOND_BINDING,
    ]


def test_repeated_title_and_apply_anchors_keep_one_posting_identity():
    assert bindings(parse_message(html=good_second_card())) == [SECOND_BINDING]


def test_navigation_only_message_does_not_create_job():
    html = """
    <p>Explore the platform and update your profile.</p>
    <a href="https://jobright.ai/jobs">Browse jobs</a>
    <a href="https://jobright.ai/account">Account</a>
    """
    assert parse_message(html=html) == []


def test_jobot_intermediary_is_preserved_without_a_jobright_posting_id():
    url = "https://sample.alerts.jobot.com/ls/click"
    text = f"""[Jobot logo]
Recommended Apply -- Based on your resume
Senior Data Engineer
[{url}]
Build analytics products.
[🏡] REMOTE [📍] San Diego, CA [💵] $130,000 - $160,000
1-Click Apply
"""
    assert bindings(parse_message(text=text)) == [
        ("jobright", None, "Senior Data Engineer", "Jobot", "San Diego, CA (Remote)", url),
    ]


def test_marked_email_is_skipped_before_parser_and_persistence(monkeypatch):
    message = {"email_message_id": "synthetic-intake-regression", "subject": "Fixture"}
    route = {
        "source_id": "jobright",
        "source_name": "JobRight",
        "mailbox_folder": "jobs/Jobright",
    }
    monkeypatch.setattr(ingest_all, "read_messages", lambda **kwargs: [message])

    def assert_processed(*, source, email_metadata):
        assert source == "jobright"
        assert email_metadata is message
        return True

    def unexpected_call(*args, **kwargs):
        pytest.fail("A processed email reached parsing or persistence")

    monkeypatch.setattr(ingest_all, "is_email_processed", assert_processed)
    monkeypatch.setitem(ingest_all.PARSERS, "jobright", unexpected_call)
    monkeypatch.setattr(ingest_all, "insert_jobs", unexpected_call)
    monkeypatch.setattr(ingest_all, "mark_email_processed", unexpected_call)

    assert ingest_all.ingest_source(route) == (0, 0, 1)
