import re
from pathlib import Path

from src.ingest_all import PARSERS
from src.parsers.remotehunter import parse_remotehunter_email

LAYOUT_DIR = Path(__file__).resolve().parents[1] / "tests/fixtures/parser_layout_corrections"
APPLY = "https://www.remotehunter.com/apply-with-ai/00000000-0000-4000-8000-00000000000{n}"


SANITIZED_REMOTEHUNTER_TEXT = """
RemoteHunter - Improve Your Score

Your Next Roles To Explore

Best Match

Innovaccer Analytics

Forward Deployed Engineer (AI/Agents)

Forward Deployed Engineer (AI/Agents)
Remote
Engineering And Analytics
United States

Description

About the Role

We are hiring an AI Engineer to build agentic systems for enterprise customers...

On-site
$/yr
US Optimize For This Role → ( https://www.remotehunter.com/apply-with-ai/f609bbe2-fb62-47ad-b23a-b42668aeb396?utm_source=email )

CrowdStrike

Sr. Backend Engineer - Charlotte AI (Remote, EST)

As a global leader in cybersecurity, CrowdStrike protects modern organizations...

As a global leader in cybersecurity, CrowdStrike protects modern organizations...

On-site
$215000/yr
US Optimize For This Role → ( https://www.remotehunter.com/apply-with-ai/fb3a2135-f70f-40c6-91f3-b4a2f7885b6d?utm_source=email )
"""


def test_multiple_job_cards_extraction() -> None:
    jobs = parse_remotehunter_email(
        text=SANITIZED_REMOTEHUNTER_TEXT,
        html=None,
        links=[],
    )

    assert len(jobs) == 2

    first = jobs[0]
    assert first["source"] == "remotehunter"
    assert first["source_job_id"] == (
        "f609bbe2-fb62-47ad-b23a-b42668aeb396"
    )
    assert first["company_name"] == "Innovaccer Analytics"
    assert first["title"] == (
        "Forward Deployed Engineer (AI/Agents)"
    )
    assert first["location"] == "United States"
    assert first["salary_text"] == "$/yr"
    assert "agentic systems" in first["description"]
    assert first["apply_url"].startswith(
        "https://www.remotehunter.com/apply-with-ai/"
    )

    second = jobs[1]
    assert second["company_name"] == "CrowdStrike"
    assert second["title"] == (
        "Sr. Backend Engineer - Charlotte AI (Remote, EST)"
    )
    assert second["location"] == "US"
    assert second["salary_text"] == "$215000/yr"
    assert second["description"] == (
        "As a global leader in cybersecurity, CrowdStrike "
        "protects modern organizations..."
    )


def test_marketing_email_is_ignored() -> None:
    jobs = parse_remotehunter_email(
        text="""
        RemoteHunter - Improve Your Score
        Search roles you actually want, then tighten your resume.
        Search Roles Now
        Unsubscribe
        """,
        html=None,
        links=[],
    )

    assert jobs == []


def layout_text(name: str) -> str:
    return (LAYOUT_DIR / name).read_text(encoding="utf-8")


def latest_jobs(text: str) -> list[tuple]:
    # The HTML part's links are opaque trackers; only the text part is read.
    message = {"text": text, "html": "<p>Here Are Your Latest Remote Job Matches</p>", "links": []}
    return [(j["company_name"], j["title"], j["location"], j["salary_text"], j["source_job_id"], j["apply_url"])
            for j in PARSERS["remotehunter"](message)]


LATEST = [
    ("SCM Services d’assurances", "Customer Support Specialist - REMOTE - Little Rock, Arkansas, United States",
     "Little Rock, AR, US", "$17/hr"),
    ("GHX", "Customer Support Analyst II - Applications", "Suresnes, US", "$26.92/hr"),
    ("Dellin Investments", "Remote Customer Success Specialist", "Philadelphia, PA, US", "$70k/yr"),
    ("ICA.ai", "Data Scientist (Remote, Continental United States)", "Arlington, MA, US", "$117k/yr"),
    ("AECOM", "Gas to Power Engineering Design Manager (Remote U.S.)", "Houston, TX, US", "$240k/yr"),
]


def expected_latest(numbers=range(1, 6)) -> list[tuple]:
    return [LATEST[n - 1] + (APPLY.format(n=n).rsplit("/", 1)[1], APPLY.format(n=n)) for n in numbers]


def test_apply_now_cards_bind_title_link_to_their_own_apply_link() -> None:
    text = layout_text("remotehunter_latest_matches.txt")
    assert latest_jobs(text) == expected_latest()
    # The same email with every URL wrapped onto its own line.
    wrapped = re.sub(r" (\( https://\S+ \))", r"\n\1", text)
    assert wrapped != text and latest_jobs(wrapped) == expected_latest()


def test_apply_now_cards_without_their_own_identity_are_skipped() -> None:
    text = layout_text("remotehunter_latest_matches.txt")
    # Title link and Apply Now link name different postings.
    crossed = text.replace(f"Applications ( {APPLY.format(n=2)} )", f"Applications ( {APPLY.format(n=3)} )")
    assert latest_jobs(crossed) == expected_latest((1, 3, 4, 5))
    # One posting ID on two different cards identifies neither.
    shared = text.replace(APPLY.format(n=4), APPLY.format(n=3))
    assert latest_jobs(shared) == expected_latest((1, 2, 5))
    # No location: the card is not emitted (no location is invented).
    unlocated = text.replace("Remote $26.92/hr Suresnes, US", "Remote $26.92/hr")
    assert latest_jobs(unlocated) == expected_latest((1, 3, 4, 5))
    # A non-RemoteHunter apply link binds nothing.
    foreign = text.replace(APPLY.format(n=5), "https://example.invalid/apply-with-ai/00000000-0000-4000-8000-000000000005")
    assert latest_jobs(foreign) == expected_latest((1, 2, 3, 4))


def test_weekly_rundown_without_locations_and_newsletters_yield_nothing() -> None:
    assert latest_jobs(layout_text("remotehunter_weekly_rundown.txt")) == []
    newsletter = "Learn about all the most recent job hunting news\nRead time: 5 minutes\nApply now while hiring is hot.\n"
    assert latest_jobs(newsletter) == []


def main() -> None:
    test_multiple_job_cards_extraction()
    test_marketing_email_is_ignored()
    test_apply_now_cards_bind_title_link_to_their_own_apply_link()
    test_apply_now_cards_without_their_own_identity_are_skipped()
    test_weekly_rundown_without_locations_and_newsletters_yield_nothing()
    print("RemoteHunter parser tests passed.")


if __name__ == "__main__":
    main()
