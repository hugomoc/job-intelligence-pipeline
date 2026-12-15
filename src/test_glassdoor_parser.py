import json
import os
from email import message_from_bytes
from email.message import EmailMessage
from pathlib import Path

from bs4 import BeautifulSoup

from src.connectors.yahoo_imap import extract_email_content, extract_links, read_messages
from src.ingest_all import PARSERS
from src.parsers.glassdoor import (
    find_listing_range,
    normalize_lines,
    parse_card_anchors,
    parse_glassdoor_email,
    parse_listing_text,
)


GLASSDOOR_FOLDER = "jobs/Glassdoor"
JOB_LINK = (
    "https://www.glassdoor.com/partner/jobListing.htm?"
    "jobListingId={job_id}"
)
SUPER_MATCH_LINK = (
    "https://www.glassdoor.com/recruiter/link/matches?"
    "matchId=abc&jobListingId={job_id}"
)


DIGEST_TEXT = """
Your job listings for
Data Engineer
San Diego, CA
Road Scholar
Senior Analyst, Direct Mail Acquisition
San Diego, CA
Acme Data
4.2 ★
Data Engineer
Remote
$100K - $130K a year
See more jobs
"""


def test_text_cards_are_never_paired_with_links_by_position() -> None:
    # Two listed jobs and two job links: equal counts are not proof that the
    # first link belongs to the first card, so without card anchors nothing
    # is associated and the email fails loudly.
    for links in (
        [JOB_LINK.format(job_id="1001"), JOB_LINK.format(job_id="1002")],
        [JOB_LINK.format(job_id="1001"), JOB_LINK.format(job_id="1002"), JOB_LINK.format(job_id="1003")],
    ):
        try:
            parse_glassdoor_email(text=DIGEST_TEXT, links=links)
        except ValueError as error:
            assert str(error) == "Glassdoor parser could not bind any of the 2 listed jobs to its own link."
        else:
            raise AssertionError("text cards must not be paired with links by position")
        # Links that sit outside the cards bind nothing either.
        html = "".join(f'<p><a href="{link}">View job</a></p>' for link in links)
        try:
            parse_glassdoor_email(text=DIGEST_TEXT, links=links, html=html)
        except ValueError as error:
            assert "could not bind any of the 2 listed jobs" in str(error)
        else:
            raise AssertionError("links outside the cards must not be associated")


SUPER_MATCH_TEXT = """
New roles to put on your radar
Hugo, your top job matches are in
You matched with
new roles
at Liquidity Services, California Coast Credit Union, Tech2i and 5 more.
Great fit for the Data Engineer role at Liquidity Services, Inc.
Liquidity Services
Data Engineer
United States
$136K – $153K/yr (Employer est.)
84%
Excellent
Job match
3.8
★
Company
rating
Review 9 new matches
"""


def super_match_html(featured_id: str, review_href: str, whole_card: bool = True) -> str:
    featured = SUPER_MATCH_LINK.format(job_id=featured_id)
    card = "<div>United States</div><div>$136K – $153K/yr (Employer est.)</div>"
    head = "<div>Liquidity Services</div><div>Data Engineer</div>"
    anchor = f'<a href="{featured}">{head}{card}</a>' if whole_card else f'<a href="{featured}">{head}</a>{card}'
    return anchor + f'<div>84%</div><div>Excellent</div><a href="{review_href}">Review 9 new matches</a>'


def test_parse_glassdoor_super_match_email() -> None:
    review = "https://www.glassdoor.com/recruiter/link/matches"
    for whole_card in (True, False):
        jobs = parse_glassdoor_email(
            text=SUPER_MATCH_TEXT,
            links=[review, SUPER_MATCH_LINK.format(job_id="2001")],
            html=super_match_html("2001", review, whole_card),
        )

        assert len(jobs) == 1
        assert jobs[0]["company_name"] == "Liquidity Services"
        assert jobs[0]["title"] == "Data Engineer"
        assert jobs[0]["location"] == "United States"
        assert jobs[0]["salary_text"] == "$136K – $153K/yr (Employer est.)"
        assert jobs[0]["source_job_id"] == "2001"
        assert jobs[0]["apply_url"] == SUPER_MATCH_LINK.format(job_id="2001")


def test_super_match_featured_job_needs_its_own_enclosing_link() -> None:
    other = SUPER_MATCH_LINK.format(job_id="2002")
    cases = {
        # The only jobListingId link is not the featured card's anchor.
        "link outside the card": (
            [other],
            super_match_html("2001", other).replace(SUPER_MATCH_LINK.format(job_id="2001"), "#"),
        ),
        # Two different IDs both enclose the featured company and title.
        "two enclosing ids": (
            [SUPER_MATCH_LINK.format(job_id="2001"), other],
            super_match_html("2001", "#", False) + super_match_html("2002", "#", False),
        ),
        "no html": ([SUPER_MATCH_LINK.format(job_id="2001")], None),
    }
    for label, (links, html) in cases.items():
        try:
            parse_glassdoor_email(text=SUPER_MATCH_TEXT, links=links, html=html)
        except ValueError as error:
            assert str(error) == "Glassdoor featured job could not be bound to its own link.", label
        else:
            raise AssertionError(label)


def test_glassdoor_digest_keeps_advertised_pay_and_card_associations() -> None:
    fixture = Path(__file__).resolve().parents[1] / "tests/fixtures/authentic_email_replay/glassdoor.html"
    message = EmailMessage()
    message.set_content(fixture.read_text(encoding="utf-8"), subtype="html", cte="quoted-printable")
    text, html = extract_email_content(message)
    jobs = parse_glassdoor_email(text, extract_links(html, text), html=html)
    assert len(jobs) == 11
    for anchor, job in zip(BeautifulSoup(html, "html.parser").select("a[href]"), jobs):
        company, *fields = anchor.stripped_strings
        title, location, salary = fields[-3:]
        assert (job["company_name"], job["title"], job["location"]) == (company, title, location)
        assert job["salary_text"] == salary
        assert job["apply_url"] == anchor["href"]
        assert job["source_job_id"] == anchor["href"].split("=")[1]
    assert sum("(Glassdoor est.)" in job["salary_text"] for job in jobs) == 3
    assert sum("(Employer est.)" in job["salary_text"] for job in jobs) == 8
    # Every card is bound through its own anchor: the text digest is read
    # card for card the same, and no link is assigned by position.
    assert parse_card_anchors(html) == jobs
    lines = normalize_lines(text)
    start, end = find_listing_range(lines)
    assert [(j["company_name"], j["title"], j["location"]) for j in parse_listing_text(lines[start:end])] == [
        (j["company_name"], j["title"], j["location"]) for j in jobs
    ]


LAYOUT_DIR = Path(__file__).resolve().parents[1] / "tests/fixtures/parser_layout_corrections"


def layout_message(name: str, replacements: tuple[tuple[str, str], ...] = ()) -> dict:
    html = (LAYOUT_DIR / name).read_text(encoding="utf-8")
    for old, new in replacements:
        assert old in html
        html = html.replace(old, new, 1)
    return html_message(html)


def html_message(html: str) -> dict:
    message = EmailMessage()
    message.set_content(html, subtype="html", cte="quoted-printable")
    text, html = extract_email_content(message_from_bytes(message.as_bytes()))
    return {"text": text, "html": html, "links": extract_links(html, text)}


def raises_value_error(message: dict) -> str:
    try:
        parse_glassdoor_email(message["text"], message["links"], html=message["html"])
    except ValueError as error:
        return str(error)
    raise AssertionError("expected ValueError")


def glassdoor_link(job_id: str) -> str:
    return f"https://www.glassdoor.com/partner/jobListing.htm?jobListingId={job_id}"


def test_card_layouts_without_listing_section_bind_each_card_to_its_anchor() -> None:
    message = layout_message("glassdoor_great_fit.html")
    # Before the correction this layout raised "listing section was not found".
    try:
        parse_glassdoor_email(message["text"], message["links"])
    except ValueError as error:
        assert str(error) == "Glassdoor listing section was not found."
    else:
        raise AssertionError("text-only parsing must still refuse this layout")
    jobs = PARSERS["glassdoor"](message)
    assert [(j["company_name"], j["title"], j["location"], j["salary_text"], j["source_job_id"]) for j in jobs] == [
        ("Macquarie Group", "Data Platform Engineer", "Houston, TX", "$92K - $141K (Glassdoor est.)", "1000000000001"),
        ("GuruSchools", "Expert Data Analytics Engineer", "Spring, TX", "$80 - $90 (Employer est.)", "1000000000002"),
        ("Confidential", "Cloud Data Architect (Part-Time)", "Remote", None, "1000000000003"),
        ("MANTECH", "Senior Data Engineer", "Tampa, FL", None, "1000000000004"),
        ("Jack Henry", "Business Intelligence Engineer III", "Kansas", "$80K - $105K (Glassdoor est.)", "1000000000005"),
        ("Google", "Senior Data Engineer, Merchant Shopping", "Mountain View, CA", "$156K - $226K (Employer est.)",
         "1000000000006"),
    ]
    assert all(j["apply_url"] == glassdoor_link(j["source_job_id"]) for j in jobs)
    assert all(j["source"] == "glassdoor" and j["description"] is None for j in jobs)


def test_count_mismatch_keeps_only_cards_that_carry_their_own_link() -> None:
    message = layout_message("glassdoor_digest_count_mismatch.html")
    # The text part reads "Lead Data QA Engineer, AI" as a location and so
    # finds one card more than there are links (the authentic email 718).
    try:
        parse_glassdoor_email(message["text"], message["links"])
    except ValueError as error:
        assert str(error) == "Glassdoor parser could not bind any of the 5 listed jobs to its own link."
    else:
        raise AssertionError("text-only parsing must still refuse the mismatch")
    jobs = PARSERS["glassdoor"](message)
    assert [(j["company_name"], j["title"], j["location"], j["source_job_id"]) for j in jobs] == [
        ("Capgemini", "Data Engineer L4", "Atlanta, GA", "1000000000011"),
        ("Truist", "Sr. Data Transmission Infrastructure Engineer", "Atlanta, GA", "1000000000012"),
        ("Intercontinental Exchange", "Lead Data QA Engineer, AI", "Atlanta, GA", "1000000000013"),
        ("Amazon Web Services", "Controls Engineer, Amazon Data Services, Inc", "Covington, GA", "1000000000014"),
    ]


def test_unlinked_unrecognised_or_ambiguous_cards_are_skipped() -> None:
    first = '<a href="https://www.glassdoor.com/partner/jobListing.htm?jobListingId=1000000000001">'
    second = '<a href="https://www.glassdoor.com/partner/jobListing.htm?jobListingId=1000000000002">'
    cases = {
        "unlinked": ((first, '<a name="card">'),),
        "foreign host": ((first, '<a href="https://www.glassdoor.com.example.net/partner/jobListing.htm?jobListingId=1000000000001">'),),
        "plain http": ((first, first.replace("https://", "http://")),),
        "non-numeric id": ((first, first.replace("1000000000001", "abc")),),
        "unknown badge": (("<div>$92K - $141K (Glassdoor est.)</div>", "<div>$92K - $141K (Glassdoor est.)</div><div>Promoted</div>"),),
        "missing location": (("<div>Houston, TX</div>", ""),),
    }
    for label, replacements in cases.items():
        ids = [j["source_job_id"] for j in PARSERS["glassdoor"](layout_message("glassdoor_great_fit.html", replacements))]
        assert ids == [f"100000000000{n}" for n in range(2, 7)], label
    # One jobListingId on two different cards identifies neither.
    ambiguous = PARSERS["glassdoor"](layout_message("glassdoor_great_fit.html", ((second, first),)))
    assert [j["source_job_id"] for j in ambiguous] == [f"100000000000{n}" for n in range(3, 7)]


def test_email_without_any_bound_card_still_fails_loudly() -> None:
    no_cards = layout_message("glassdoor_great_fit.html", tuple(
        (f"jobListingId=100000000000{n}\"><table>", f"jobListingId=bad{n}\"><table>") for n in range(1, 7)))
    assert raises_value_error(no_cards) == "Glassdoor listing section was not found."
    mismatch = layout_message("glassdoor_digest_count_mismatch.html", tuple(
        (f"jobListingId=10000000000{n}\"><table>", f"jobListingId=bad{n}\"><table>") for n in range(11, 15)))
    assert raises_value_error(mismatch) == "Glassdoor parser could not bind any of the 5 listed jobs to its own link."
    assert raises_value_error({"text": "Glassdoor weekly newsletter", "links": [], "html": None}) == (
        "Glassdoor listing section was not found."
    )


def card_ids(message: dict) -> list[str]:
    return [job["source_job_id"] for job in PARSERS["glassdoor"](message)]


def test_equal_counts_do_not_hide_a_shifted_positional_association() -> None:
    # Email 718 with one extra jobListingId link ahead of the cards (a hiring
    # banner): the text part still reads "Lead Data QA Engineer, AI" as a
    # location, so text jobs and job links now have equal counts, and
    # pairing them by position would give every card another card's link.
    banner = glassdoor_link("1000000000099")
    message = layout_message("glassdoor_digest_count_mismatch.html", (
        ("<p>Your job listings for", f'<p><a href="{banner}">Amazon is hiring</a></p><p>Your job listings for'),
    ))
    lines = normalize_lines(message["text"])
    start, end = find_listing_range(lines)
    text_jobs = parse_listing_text(lines[start:end])
    job_links = [link for link in message["links"] if "jobListingId=" in link]
    assert len(text_jobs) == len(job_links) == 5
    positional = [(job["title"], link.rsplit("=", 1)[1]) for job, link in zip(text_jobs, job_links)]
    # Positional pairing: two real cards get another card's link and a
    # fragment of a third card ("3.2 ★" as its title) gets a link of its own.
    assert positional[:3] == [
        ("Data Engineer L4", "1000000000099"),
        ("Sr. Data Transmission Infrastructure Engineer", "1000000000011"),
        ("3.2 ★", "1000000000012"),
    ]
    jobs = PARSERS["glassdoor"](message)
    assert [(j["title"], j["source_job_id"]) for j in jobs] == [
        ("Data Engineer L4", "1000000000011"),
        ("Sr. Data Transmission Infrastructure Engineer", "1000000000012"),
        ("Lead Data QA Engineer, AI", "1000000000013"),
        ("Controls Engineer, Amazon Data Services, Inc", "1000000000014"),
    ]
    assert all(j["apply_url"] == glassdoor_link(j["source_job_id"]) for j in jobs)
    assert jobs[2]["location"] == "Atlanta, GA" and jobs[2]["company_name"] == "Intercontinental Exchange"


def test_digest_cards_with_missing_or_shared_links_are_skipped() -> None:
    def digest_link(n: int) -> str:
        return f'<a href="{glassdoor_link(f"10000000000{n}")}">'
    unlinked = layout_message("glassdoor_digest_count_mismatch.html", ((digest_link(12), '<a name="card">'),))
    assert card_ids(unlinked) == ["1000000000011", "1000000000013", "1000000000014"]
    # One jobListingId on two different cards identifies neither.
    shared = layout_message("glassdoor_digest_count_mismatch.html", ((digest_link(13), digest_link(12)),))
    assert card_ids(shared) == ["1000000000011", "1000000000014"]
    # The same card repeated under the same ID is one job.
    repeated = layout_message("glassdoor_digest_count_mismatch.html", (
        ("<p>See more jobs</p>", '<a href="' + glassdoor_link("1000000000011") + '"><div>Capgemini</div>'
         "<div>4.3 ★</div><div>Data Engineer L4</div><div>Atlanta, GA</div>"
         "<div>$64 - $101 (Employer est.)</div><div>1d</div></a><p>See more jobs</p>"),
    ))
    assert card_ids(repeated) == [f"10000000000{n}" for n in range(11, 15)]


def card_email_html(email: dict) -> str:
    cards = "".join(
        f'<a href="{glassdoor_link(card["id"])}"><table><tr><td>'
        + "".join(f"<div>{part}</div>" for part in card["parts"])
        + "</td></tr></table></a>"
        for card in email["cards"]
    )
    head = "".join(f"<p>{line}</p>" for line in email["header"])
    foot = "".join(f"<p>{line}</p>" for line in email["footer"])
    return f"<!doctype html><html><body>{head}{cards}{foot}</body></html>"


def test_all_previously_failing_emails_and_working_digest_bind_every_card() -> None:
    fixture = json.loads((LAYOUT_DIR / "glassdoor_card_emails.json").read_text(encoding="utf-8"))
    labels = [email["label"] for email in fixture["emails"]]
    assert len(labels) == 10 and sum(label.startswith("op_") for label in labels) == 9
    for email in fixture["emails"]:
        message = html_message(card_email_html(email))
        jobs = PARSERS["glassdoor"](message)
        assert [[j["company_name"], j["title"], j["location"], j["salary_text"], j["source_job_id"]]
                for j in jobs] == email["expected"], email["label"]
        assert len(jobs) == len(email["cards"]), email["label"]
        assert all(j["apply_url"] == glassdoor_link(j["source_job_id"]) for j in jobs)
        # Without the card anchors there is no identity and nothing is paired.
        try:
            parse_glassdoor_email(message["text"], message["links"])
        except ValueError:
            pass
        else:
            raise AssertionError(email["label"])


def main() -> None:
    test_text_cards_are_never_paired_with_links_by_position()
    test_parse_glassdoor_super_match_email()
    test_super_match_featured_job_needs_its_own_enclosing_link()
    test_glassdoor_digest_keeps_advertised_pay_and_card_associations()
    test_card_layouts_without_listing_section_bind_each_card_to_its_anchor()
    test_count_mismatch_keeps_only_cards_that_carry_their_own_link()
    test_unlinked_unrecognised_or_ambiguous_cards_are_skipped()
    test_email_without_any_bound_card_still_fails_loudly()
    test_equal_counts_do_not_hide_a_shifted_positional_association()
    test_digest_cards_with_missing_or_shared_links_are_skipped()
    test_all_previously_failing_emails_and_working_digest_bind_every_card()

    if os.getenv("RUN_LIVE_EMAIL_TESTS") != "1":
        print("Glassdoor parser offline tests passed.")
        print("Skipping live Yahoo mailbox inspection.")
        return

    messages = read_messages(
        folder_name=GLASSDOOR_FOLDER,
        limit=1,
        unread_only=False,
    )

    if not messages:
        print("No Glassdoor emails found.")
        return

    message = messages[0]

    jobs = parse_glassdoor_email(
        text=message["text"],
        links=message["links"],
        html=message.get("html"),
    )

    print(f"Email subject: {message['subject']}")
    print(f"Jobs extracted: {len(jobs)}")

    for number, job in enumerate(jobs, start=1):
        print(f"\nJob {number}")
        print(f"Title: {job['title']}")
        print(f"Company: {job['company_name']}")
        print(f"Location: {job['location']}")
        print(
            f"Salary: "
            f"{job['salary_text'] or 'Not provided'}"
        )
        print(
            f"Source job ID: "
            f"{job['source_job_id'] or 'Not provided'}"
        )
        print(f"URL: {job['apply_url'][:150]}...")


if __name__ == "__main__":
    main()
