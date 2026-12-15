import json
from html import escape
from pathlib import Path

from src.ingest_all import PARSERS
from src.parsers.lensa import parse_lensa_email

LAYOUT_DIR = Path(__file__).resolve().parents[1] / "tests/fixtures/parser_layout_corrections"


SANITIZED_LENSA_TEXT = """
Just in: new jobs from 52+ job boards

logo.webp) | LTM
---|---
nCino Developer
$78K-$95K / yr. (est.)
Full-Time• Remote• Outstanding Work-Life Balance
](https://sg3email.lensa.com/ls/click?upn=abc123)

logo.webp) |
Eton Technologies
---|---
Boomi Developer
$120K-$150K / yr. (est.)
Full-Time• Remote• Contract
](https://sg3email.lensa.com/ls/click?upn=def456)

Unsubscribe
"""


def test_multiple_lensa_cards_extraction() -> None:
    jobs = parse_lensa_email(
        text=SANITIZED_LENSA_TEXT,
        html=None,
        links=[],
    )

    assert len(jobs) == 2

    first = jobs[0]
    assert first["source"] == "lensa"
    assert first["company_name"] == "LTM"
    assert first["title"] == "nCino Developer"
    assert first["salary_text"] == "$78K-$95K / yr. (est.)"
    assert first["location"] == "Remote"
    assert first["description"] is None
    assert first["apply_url"].endswith("abc123")

    second = jobs[1]
    assert second["company_name"] == "Eton Technologies"
    assert second["title"] == "Boomi Developer"
    assert second["apply_url"].endswith("def456")


def test_marketing_email_is_ignored() -> None:
    jobs = parse_lensa_email(
        text="""
        Change preferences
        Manage alerts
        Unsubscribe
        """,
        html=None,
        links=[],
    )

    assert jobs == []


def test_wrapped_text_link_does_not_swallow_next_card() -> None:
    jobs = parse_lensa_email(
        text="""
        logo.webp) | RIT Solutions, Inc.
        ---|---
        Snowflake DBT Developer
        $101K-$123K / yr. (est.)
        Full-Time• Remote
        ](https://sg3email.lensa.com/ls/click?upn=first
        [ | | ![LE](https://sg3email.lensa.com/ls/click?upn=image
        logo.webp) | Next Company
        """,
        html=None,
        links=[
            "https://sg3email.lensa.com/ls/click?upn=complete-first-link",
        ],
    )

    assert len(jobs) == 1
    assert jobs[0]["apply_url"].endswith("complete-first-link")
    assert "[ |" not in jobs[0]["apply_url"]
    assert "logo.webp" not in jobs[0]["apply_url"]


def test_nearby_card_link_wins_over_unrelated_link_list() -> None:
    jobs = parse_lensa_email(
        text="""
        logo.webp) | Defense Unicorns
        ---|---
        Data Engineer
        $149K / yr.
        Full-Time• Remote
        ](https://sg3email.lensa.com/ls/click?upn=defense-unicorns-link)

        logo.webp) | Other Company
        ---|---
        Remote Databricks Data AI Engineer
        $120K-$140K / yr. (est.)
        Full-Time• Remote
        ](https://sg3email.lensa.com/ls/click?upn=other-company-link)
        """,
        html=None,
        links=[
            "https://sg3email.lensa.com/ls/click?upn=other-company-link",
            "https://sg3email.lensa.com/ls/click?upn=defense-unicorns-link",
        ],
    )

    assert len(jobs) == 2
    assert jobs[0]["company_name"] == "Defense Unicorns"
    assert jobs[0]["title"] == "Data Engineer"
    assert jobs[0]["apply_url"].endswith("defense-unicorns-link")
    assert jobs[1]["company_name"] == "Other Company"
    assert jobs[1]["apply_url"].endswith("other-company-link")


def test_email_greeting_separator_is_not_a_job_card() -> None:
    jobs = parse_lensa_email(
        text="""
        August 15, 2026
        ---|---
        Hi there,
        Here are jobs we thought you might like.
        ](https://sg3email.lensa.com/ls/click?upn=bad-header-link)

        logo.webp) | Paradigm Corp.
        ---|---
        Remote Data Engineer III
        $75K-$91K / yr. (est.)
        Full-Time• Remote
        ](https://sg3email.lensa.com/ls/click?upn=real-job-link)
        """,
        html=None,
        links=[],
    )

    assert len(jobs) == 1
    assert jobs[0]["title"] == "Remote Data Engineer III"
    assert jobs[0]["company_name"] == "Paradigm Corp."
    assert jobs[0]["apply_url"].endswith("real-job-link")


def test_malformed_markdown_link_card_is_ignored() -> None:
    jobs = parse_lensa_email(
        text="""
        ›
        ---|---
        [Senior BI Analyst - Remote Dashboards &
        Here is some wrapped link text.
        ](https://sg3email.lensa.com/ls/click?upn=bad-link-card)

        logo.webp) | Clean Company
        ---|---
        Senior Data Engineer
        $120K-$140K / yr. (est.)
        Full-Time• Remote
        ](https://sg3email.lensa.com/ls/click?upn=real-clean-card)
        """,
        html=None,
        links=[],
    )

    assert len(jobs) == 1
    assert jobs[0]["title"] == "Senior Data Engineer"
    assert jobs[0]["company_name"] == "Clean Company"
    assert jobs[0]["apply_url"].endswith("real-clean-card")


def card_html(card: dict) -> str:
    parts = []
    for part in card["parts"]:
        if part == card["nested_title"]:
            parts.append(f'<a href="{card["href"]}-title">{escape(part)}</a>')
        else:
            parts.append(f"<div>{escape(part)}</div>")
    return f'<a href="{card["href"]}"><img alt="LE" src="https://example.invalid/logo.webp">{"".join(parts)}</a>'


def lensa_email_html(cards: list[dict], settings_href: str) -> str:
    # A non-card tracker link comes first, as in the authentic emails.
    return (f'<html><body><a href="{settings_href}">edit settings</a><p>Your Job Alerts</p>'
            + "".join(card_html(card) for card in cards)
            + f'<a href="{settings_href}-unsubscribe">unsubscribe</a></body></html>')


def lensa_fixture() -> list[dict]:
    return json.loads((LAYOUT_DIR / "lensa_card_emails.json").read_text(encoding="utf-8"))["emails"]


def card_records(html: str, text: str = "") -> list[list]:
    jobs = PARSERS["lensa"]({"text": text, "html": html, "links": []})
    assert all(job["source"] == "lensa" and job["source_job_id"] is None for job in jobs)
    return [[j["company_name"], j["title"], j["location"], j["salary_text"], j["apply_url"]] for j in jobs]


def test_other_click_hosts_and_personalised_layout_bind_each_card_to_its_anchor() -> None:
    emails = lensa_fixture()
    assert [email["label"] for email in emails] == [
        "op_930_jobalert_mg3", "op_964_aggregated_f_a", "op_939_last_24_hours",
        "op_926_jobalert_sg1_ls_click", "op_920_personalised"]
    for email in emails:
        settings = email["cards"][0]["href"].replace("example-", "settings-")
        assert card_records(lensa_email_html(email["cards"], settings)) == email["expected"], email["label"]
        assert len(email["expected"]) == len(email["cards"])
    # Locations: "Remote" from the details, a stated place when the card names one,
    # and the personalised card's own location line.
    locations = {record[2] for email in emails for record in email["expected"]}
    assert {"Remote", "San Diego, CA", "Remote, Remote"} <= locations


def test_markdown_text_of_other_hosts_is_never_paired_by_position() -> None:
    # The text part of a "last 24 hours" digest has no card links at all; the
    # card links only exist on the HTML anchors.
    email = next(e for e in lensa_fixture() if e["label"] == "op_939_last_24_hours")
    first, second = email["cards"][:2]
    text = (
        "[ |  |  ![LE](https://email.mg3.lensa.com/c/logo-1\nlogo.webp) | OnTrac\n---|---\n"
        "Analytics Engineer\n$75K-$92K / yr. (est.)\n|  Posted 12 hours ago\n---\nNew• Full-Time• Remote\n"
        "[ |  |  ![LE](https://email.mg3.lensa.com/c/logo-2\nhealth-logo.webp) | Novant Health\n---|---\n"
    )
    html = lensa_email_html([first, second], "https://email.mg3.lensa.com/c/settings")
    assert card_records(html, text) == email["expected"][:2]


def test_unsafe_or_ambiguous_card_anchors_are_skipped() -> None:
    email = next(e for e in lensa_fixture() if e["label"] == "op_930_jobalert_mg3")
    cards = email["cards"][:4]
    expected = email["expected"][:4]

    def variant(index: int, **changes) -> list[dict]:
        changed = [dict(card) for card in cards]
        changed[index].update(changes)
        return changed

    settings = "https://email.mg3.lensa.com/c/settings"
    cases = {
        "lookalike host": variant(1, href="https://email.mg3.lensa.com.example/c/example-2"),
        "plain http": variant(1, href="http://email.mg3.lensa.com/c/example-2"),
        "unknown lensa host": variant(1, href="https://lensa.com/c/example-2"),
        "tracker without token": variant(1, href="https://email.mg3.lensa.com/c/"),
        "no salary or details": variant(1, parts=cards[1]["parts"][:2] + ["Sign up today"]),
        "two places": variant(1, parts=cards[1]["parts"][:3] + ["San Diego, CA", "Austin, TX"]),
    }
    for label, changed in cases.items():
        assert card_records(lensa_email_html(changed, settings)) == expected[:1] + expected[2:], label
    # One link on two different cards identifies neither.
    shared = variant(2, href=cards[1]["href"])
    assert card_records(lensa_email_html(shared, settings)) == [expected[0], expected[3]]
    # The same card twice under one link is one job.
    assert card_records(lensa_email_html(cards + cards[:1], settings)) == expected
    # The sg3email /ls/click link needs its query token.
    sg3 = variant(1, href="https://sg3email.lensa.com/ls/click")
    assert card_records(lensa_email_html(sg3, settings)) == expected[:1] + expected[2:]


def main() -> None:
    test_multiple_lensa_cards_extraction()
    test_marketing_email_is_ignored()
    test_wrapped_text_link_does_not_swallow_next_card()
    test_nearby_card_link_wins_over_unrelated_link_list()
    test_email_greeting_separator_is_not_a_job_card()
    test_malformed_markdown_link_card_is_ignored()
    test_other_click_hosts_and_personalised_layout_bind_each_card_to_its_anchor()
    test_markdown_text_of_other_hosts_is_never_paired_by_position()
    test_unsafe_or_ambiguous_card_anchors_are_skipped()
    print("Lensa parser tests passed.")


if __name__ == "__main__":
    main()
