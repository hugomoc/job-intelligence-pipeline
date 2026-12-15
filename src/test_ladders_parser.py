from pathlib import Path

from src.parsers.ladders import is_ladders_url, parse_ladders_email


SANITIZED_LADDERS_JOB_HTML = """
<html>
  <body>
    <p>Recommended jobs for you</p>
    <p>Acme Analytics</p>
    <a href="https://www.theladders.com/job/data-engineer-example">
      Data Engineer
    </a>
    <p>San Diego, CA</p>
    <p>$130K - $155K</p>
    <a href="https://www.theladders.com/privacy">Privacy</a>
    <a href="https://www.theladders.com/unsubscribe">Unsubscribe</a>
  </body>
</html>
"""


SANITIZED_LADDERS_MARKETING_TEXT = """
Hugo,
Your resume review is complete.
See Your Resume Results Now
Try Ladders Premium
Privacy
Terms & Conditions
Unsubscribe
"""


def test_single_job_card_extraction() -> None:
    jobs = parse_ladders_email(
        html=SANITIZED_LADDERS_JOB_HTML,
        text="",
        links=[],
    )

    assert len(jobs) == 1

    job = jobs[0]
    assert job["source"] == "ladders"
    assert job["title"] == "Data Engineer"
    assert job["company_name"] == "Acme Analytics"
    assert job["location"] == "San Diego, CA"
    assert job["salary_text"] == "$130K - $155K"
    assert job["description"] is None
    assert job["apply_url"].endswith(
        "/job/data-engineer-example"
    )


def test_marketing_email_is_ignored() -> None:
    jobs = parse_ladders_email(
        text=SANITIZED_LADDERS_MARKETING_TEXT,
        html=None,
        links=[
            "https://t.ladders.co/f/a/example",
        ],
    )

    assert jobs == []


def test_missing_link_fails_safely() -> None:
    jobs = parse_ladders_email(
        text="""
        Acme Analytics
        Data Engineer
        San Diego, CA
        $130K - $155K
        """,
        html=None,
        links=[],
    )

    assert jobs == []


def test_punctuation_title_is_ignored() -> None:
    jobs = parse_ladders_email(
        text="""
        Apple
        |
        Cupertino, CA
        $115K - $135K*
        """,
        html=None,
        links=[
            "https://t.ladders.co/f/a/example",
        ],
    )

    assert jobs == []


LAYOUT_DIR = Path(__file__).resolve().parents[1] / "tests/fixtures/parser_layout_corrections"


def layout_html(name: str) -> str:
    return (LAYOUT_DIR / name).read_text(encoding="utf-8")


def card_fields(jobs: list[dict]) -> list[tuple]:
    return [(j["title"], j["company_name"], j["location"], j["salary_text"], j["apply_url"]) for j in jobs]


def test_company_and_location_on_one_line_bind_to_title_anchor() -> None:
    jobs = parse_ladders_email(html=layout_html("ladders_company_is_hiring.html"), text="", links=[])
    assert card_fields(jobs) == [
        ("Senior IT Sourcing Manager - AI & Data", "Qualcomm", "San Diego, CA", "$152K - $228K*",
         "https://t.ladders.co/f/a/example-1"),
        ("Sr Director, IT Strategy & Operations", "United BioSource Corporation", "Remote", "$170K - $200K*",
         "https://t.ladders.co/f/a/example-2"),
        ("Senior DevOps Engineer", "Monarch Quantum", "San Diego, CA", "$125K - $175K*",
         "https://t.ladders.co/f/a/example-3"),
    ]
    assert all(j["source"] == "ladders" and j["source_job_id"] is None for j in jobs)


def remote_fields(html: str) -> list[tuple]:
    return [(j["title"], j["location"]) for j in parse_ladders_email(html=html, text="", links=[])]


def test_work_remotely_heading_sets_remote_only_when_it_governs_every_card() -> None:
    html = layout_html("ladders_work_remotely.html")
    jobs = parse_ladders_email(html=html, text="", links=[])
    # One "Remote Jobs for You:" heading directly above one unbroken run of cards.
    assert card_fields(jobs) == [
        ("Senior Data Engineer", "Motion Recruitment", "Remote", "$110K - $130K*", "https://t.ladders.co/f/a/example-1"),
        ("Lead AI Engineer", "RGA Reinsurance Company", "Remote", "$126K - $188K*", "https://t.ladders.co/f/a/example-2"),
        ("Senior Snowflake Data Engineer", "Prophecy Technologies", "Remote", "$120K - $145K*",
         "https://t.ladders.co/f/a/example-3"),
    ]
    unset = [("Senior Data Engineer", "Remote"), ("Lead AI Engineer", None), ("Senior Snowflake Data Engineer", None)]
    heading = "<tr><td>Remote Jobs for You:</td></tr>"
    second_card = '<tr><td><a href="https://t.ladders.co/f/a/example-2">'
    cases = {
        "no heading": html.replace(heading, ""),
        "other heading": html.replace(heading, "<tr><td>Jobs for You:</td></tr>"),
        "heading twice": html.replace(heading, heading + heading),
        "line between heading and first card": html.replace(heading, heading + "<tr><td>Featured</td></tr>"),
        "line between cards": html.replace(second_card, "<tr><td>Also hiring nearby</td></tr>" + second_card),
    }
    for label, variant in cases.items():
        assert variant != html, label
        assert remote_fields(variant) == unset, label
    # A card stating another location contradicts the heading: none is set.
    on_site = html.replace("Senior Data Engineer | Remote", "Senior Data Engineer | Austin, TX")
    assert remote_fields(on_site) == [
        ("Senior Data Engineer", "Austin, TX"), ("Lead AI Engineer", None), ("Senior Snowflake Data Engineer", None)]


def test_recent_actions_cards_with_company_location_and_salary_line() -> None:
    jobs = parse_ladders_email(html=layout_html("ladders_recent_actions.html"), text="", links=[])
    assert card_fields(jobs) == [
        ("DevOps Engineer I", "Redwood Credit Union", "Napa, CA", "$100K - $118K*", "https://t.ladders.co/f/a/example-1"),
        ("Sr. Data Engineer", "NBCUniversal Media, LLC", "New York, NY", "$115K - $145K*",
         "https://t.ladders.co/f/a/example-2"),
        ("Sr. Data Engineer", "Wepay", "Milpitas, CA", "$140K - $160K*", "https://t.ladders.co/f/a/example-3"),
    ]
    # A company line linked to another card's link is not trusted.
    crossed = layout_html("ladders_recent_actions.html").replace(
        '<a href="https://t.ladders.co/f/a/example-2">NBCUniversal', '<a href="https://t.ladders.co/f/a/example-3">NBCUniversal', 1)
    assert [j["company_name"] for j in parse_ladders_email(html=crossed, text="", links=[])] == [
        "Redwood Credit Union", "Wepay",
    ]


def test_cards_without_their_own_link_or_with_a_shared_link_are_skipped() -> None:
    html = layout_html("ladders_company_is_hiring.html")
    unlinked = html.replace(
        '<a href="https://t.ladders.co/f/a/example-2"><b>Sr Director, IT Strategy &amp; Operations</b></a>',
        "<b>Sr Director, IT Strategy &amp; Operations</b>", 1)
    assert [j["company_name"] for j in parse_ladders_email(html=unlinked, text="", links=[])] == [
        "Qualcomm", "Monarch Quantum",
    ]
    shared = html.replace(
        '<a href="https://t.ladders.co/f/a/example-3"><b>Senior DevOps',
        '<a href="https://t.ladders.co/f/a/example-2"><b>Senior DevOps', 1)
    assert [j["company_name"] for j in parse_ladders_email(html=shared, text="", links=[])] == ["Qualcomm"]
    foreign = html.replace(
        '<a href="https://t.ladders.co/f/a/example-1"><b>', '<a href="https://example.com/f/a/example-1"><b>', 1)
    assert [j["company_name"] for j in parse_ladders_email(html=foreign, text="", links=[])] == [
        "United BioSource Corporation", "Monarch Quantum",
    ]
    no_location = html.replace("| Qualcomm | San Diego, CA", "| Qualcomm | Hiring now", 1)
    assert len(parse_ladders_email(html=no_location, text="", links=[])) == 2


def test_existing_layout_still_takes_precedence() -> None:
    combined = SANITIZED_LADDERS_JOB_HTML.replace(
        "</body>", layout_html("ladders_company_is_hiring.html").split("<body>")[1].split("</body>")[0] + "</body>")
    jobs = parse_ladders_email(html=combined, text="", links=[])
    assert [(j["title"], j["company_name"]) for j in jobs] == [("Data Engineer", "Acme Analytics")]


def titles(html: str) -> list[str]:
    return [job["title"] for job in parse_ladders_email(html=html, text="", links=[])]


def replaced(name: str, *pairs: tuple[str, str]) -> str:
    html = layout_html(name)
    for old, new in pairs:
        assert html.count(old) == 1, old
        html = html.replace(old, new)
    return html


def test_ladders_url_requires_an_allowed_host_or_subdomain() -> None:
    for url in ("https://t.ladders.co/f/a/example-1", "https://ladders.co/job/1", "http://www.ladders.com/job/1",
                "https://www.theladders.com/job/1", "https://theladders.com/job/1", "https://T.LADDERS.CO/f/a/1"):
        assert is_ladders_url(url), url
    for url in ("https://notladders.co/f/a/1", "https://t.notladders.co/f/a/1", "https://evilladders.com/job/1",
                "https://ladders.co.example.net/f/a/1", "https://theladders.com.example/job/1",
                "https://t.ladders.co@example.net/f/a/1", "https://t.ladders.co:8443/f/a/1",
                "https://example.net/?next=https://t.ladders.co/f/a/1", "ftp://t.ladders.co/f/a/1", "not a url"):
        assert not is_ladders_url(url), url
    # A card whose title links to a lookalike host is skipped; the other cards stay.
    lookalike = replaced("ladders_company_is_hiring.html", (
        '<a href="https://t.ladders.co/f/a/example-2"><b>', '<a href="https://t.notladders.co/f/a/example-2"><b>'))
    assert titles(lookalike) == ["Senior IT Sourcing Manager - AI & Data", "Senior DevOps Engineer"]


def test_metadata_linking_another_posting_rejects_the_card_in_every_layout() -> None:
    other = "https://t.ladders.co/f/a/example-9"
    # "… Is Hiring": title / salary* / "| company | location".
    hiring = ["Senior IT Sourcing Manager - AI & Data", "Sr Director, IT Strategy & Operations", "Senior DevOps Engineer"]
    for line in ("$152K - $228K*", "| Qualcomm | San Diego, CA"):
        cell = f"<tr><td>{line}</td></tr>"
        assert titles(replaced("ladders_company_is_hiring.html",
                               (cell, f'<tr><td><a href="{other}">{line}</a></td></tr>'))) == hiring[1:], line
        same = "https://t.ladders.co/f/a/example-1"
        assert titles(replaced("ladders_company_is_hiring.html",
                               (cell, f'<tr><td><a href="{same}">{line}</a></td></tr>'))) == hiring, line
    # "Work Remotely": title / "| company" / "| salary*".
    remote = ["Senior Data Engineer", "Lead AI Engineer", "Senior Snowflake Data Engineer"]
    for line in ("| RGA Reinsurance Company", "| $126K - $188K*"):
        cell = f"<tr><td>{line}</td></tr>"
        assert titles(replaced("ladders_work_remotely.html",
                               (cell, f'<tr><td><a href="{other}">{line}</a></td></tr>'))) == [remote[0], remote[2]], line
        same = "https://t.ladders.co/f/a/example-2"
        assert titles(replaced("ladders_work_remotely.html",
                               (cell, f'<tr><td><a href="{same}">{line}</a></td></tr>'))) == remote, line
    # "Recent Actions": title / "company | location | salary*" (already linked to the same posting).
    recent = titles(layout_html("ladders_recent_actions.html"))
    crossed = replaced("ladders_recent_actions.html", (
        '<a href="https://t.ladders.co/f/a/example-2">NBCUniversal', f'<a href="{other}">NBCUniversal'))
    assert titles(crossed) == [recent[0]] + recent[2:]


def main() -> None:
    test_single_job_card_extraction()
    test_marketing_email_is_ignored()
    test_missing_link_fails_safely()
    test_punctuation_title_is_ignored()
    test_company_and_location_on_one_line_bind_to_title_anchor()
    test_work_remotely_heading_sets_remote_only_when_it_governs_every_card()
    test_recent_actions_cards_with_company_location_and_salary_line()
    test_cards_without_their_own_link_or_with_a_shared_link_are_skipped()
    test_existing_layout_still_takes_precedence()
    test_ladders_url_requires_an_allowed_host_or_subdomain()
    test_metadata_linking_another_posting_rejects_the_card_in_every_layout()
    print("Ladders parser tests passed.")


if __name__ == "__main__":
    main()
