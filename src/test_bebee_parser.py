from email import message_from_bytes
from email.message import EmailMessage
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src import database
from src.connectors.yahoo_imap import extract_email_content, extract_links
from src.ingest_all import PARSERS
from src.parsers.bebee import parse_bebee_email


SAMPLE_TEXT = """
Hi Hugo,
Your alert: Looker Developer (LookML and Reports)
There are 20 new openings matching your profile today. Here's the strongest fit.
1. Microsoft Power Applications Developer | Active Secret Clearance | San Diego, CA — ARES Enterprise · San Diego
https://bebee.com/us/jobs/microsoft-power-applications-developer-active-secret-clearance-san-diego-ca-ares-enterprise-san-dieg--ss-us-14gyc23
2. Software Developer — KMS Software LLC · San Diego · $48,000-$60,000 /year
https://bebee.com/us/jobs/software-developer-kms-software-llc-san-diego--recooty-01JXWXNCQ4WWBDT5Y4JD1T8XFV
See all jobs: https://bebee.com/us/jobs?q=looker
"""
FIXTURE_DIR = Path(__file__).resolve().parents[1] / "tests/fixtures/p1a_email_replay"
FEATURED_DIGEST = (FIXTURE_DIR / "bebee_digest.txt").read_text(encoding="utf-8")


def parse_sanitized_digest(source: str, filename: str) -> list[dict]:
    message = EmailMessage()
    contents = (FIXTURE_DIR / filename).read_text(encoding="utf-8")
    if filename.endswith(".txt"):
        message.set_content(contents, cte="quoted-printable")
        message.add_alternative(
            '<a href="https://bebee.com/api/t/c/synthetic-tracker">Apply now</a>',
            subtype="html",
            cte="quoted-printable",
        )
    else:
        message.set_content("Open the site to see your recommendations.", cte="quoted-printable")
        message.add_alternative(contents, subtype="html", cte="quoted-printable")
    text, html = extract_email_content(message_from_bytes(message.as_bytes()))
    return PARSERS[source]({"text": text, "html": html, "links": extract_links(html, text)})


def test_bebee_digest_jobs_are_extracted() -> None:
    jobs = parse_bebee_email(text=SAMPLE_TEXT)

    assert len(jobs) == 2
    assert jobs[0]["source"] == "bebee"
    assert jobs[0]["title"] == (
        "Microsoft Power Applications Developer | Active Secret Clearance | San Diego, CA"
    )
    assert jobs[0]["company_name"] == "ARES Enterprise"
    assert jobs[0]["location"] == "San Diego"
    assert jobs[1]["company_name"] == "KMS Software LLC"
    assert jobs[1]["salary_text"] == "$48,000-$60,000 /year"


def test_authentic_bullets_bind_fields_to_public_links_and_deduplicate_featured() -> None:
    lines = FEATURED_DIGEST.splitlines()
    jobs = parse_sanitized_digest("bebee", "bebee_digest.txt")
    expected = []
    for index, line in enumerate(lines):
        if line.startswith("* "):
            heading, location = line[2:].rsplit(" · ", 1)
            title, company = heading.rsplit(" — ", 1)
            url = lines[index + 1].removeprefix("View role: ")
            expected.append((title, company, location, url))
    assert len(jobs) == len(expected) == 20
    assert [(j["title"], j["company_name"], j["location"], j["apply_url"]) for j in jobs] == expected
    assert [j["source_job_id"] for j in jobs] == [f"p1a-example-{n:02d}" for n in range(1, 21)]
    assert all(j["salary_text"] is None for j in jobs)
    featured_url = next(line.split(": ", 1)[1] for line in lines if line.startswith("View role and apply: "))
    assert sum(j["apply_url"] == featured_url for j in jobs) == 1
    assert sum(" — " in j["title"] for j in jobs) == 2


def test_repeated_featured_separate_location_and_match_badge_bind_to_recommendation() -> None:
    compact = "Medical Analytics Data Engineer — Pfizer Inc. · San Diego"
    split = ("Medical Analytics Data Engineer — Pfizer Inc. (100% match)\n"
             "San Diego\nWed, Dec 10\nApplicants: 1")
    text = FEATURED_DIGEST.replace(compact, split, 1)
    jobs = parse_bebee_email(text=text)
    assert jobs == parse_bebee_email(text=FEATURED_DIGEST)
    assert len(jobs) == 20


def test_distinct_featured_keeps_independently_bound_public_view_link() -> None:
    text = FEATURED_DIGEST.replace(
        "Medical Analytics Data Engineer — Pfizer Inc. · San Diego",
        "Platform Engineer — Example Employer · Denver",
        1,
    ).replace(
        "View role and apply: https://bebee.com/us/jobs/p1a-example-01",
        "View role: https://bebee.com/us/jobs/distinct-featured\n"
        "View role and apply: https://bebee.com/api/t/c/synthetic-tracker",
        1,
    )
    jobs = parse_bebee_email(text=text)
    assert len(jobs) == 21
    featured = next(job for job in jobs if job["source_job_id"] == "distinct-featured")
    assert (featured["title"], featured["company_name"], featured["location"], featured["apply_url"]) == (
        "Platform Engineer", "Example Employer", "Denver", "https://bebee.com/us/jobs/distinct-featured",
    )
    with TemporaryDirectory() as temp_dir, patch.object(database, "DATABASE_PATH", Path(temp_dir) / "replay.duckdb"):
        metadata = {"email_message_id": "<p1a-distinct-featured@example.invalid>"}
        assert database.insert_jobs(jobs, metadata) == (21, 0)
        assert database.insert_jobs(parse_bebee_email(text=text), metadata) == (0, 21)


def test_distinct_featured_apply_only_link_keeps_digest_unparsed() -> None:
    text = FEATURED_DIGEST.replace("p1a-example-01", "distinct-featured", 1)
    assert parse_bebee_email(text=text) == []


def test_missing_or_unsafe_featured_link_keeps_digest_unparsed() -> None:
    public = "View role and apply: https://bebee.com/us/jobs/p1a-example-01"
    for invalid in (
        "",
        "View role and apply:",
        "View role and apply: https://bebee.com/api/t/c/synthetic-tracker",
        "View role and apply: https://notbebee.com/us/jobs/p1a-example-01",
        public + "?apply=true",
    ):
        assert parse_bebee_email(text=FEATURED_DIGEST.replace(public, invalid, 1)) == []


def test_conflicting_featured_identity_or_metadata_keeps_digest_unparsed() -> None:
    first = "Medical Analytics Data Engineer — Pfizer Inc. · San Diego"
    for changed in (
        "Unrelated Role — Pfizer Inc. · San Diego",
        "Medical Analytics Data Engineer — Another Employer · San Diego",
        "Medical Analytics Data Engineer — Pfizer Inc. · Seattle",
    ):
        assert parse_bebee_email(text=FEATURED_DIGEST.replace(first, changed, 1)) == []
    contradictory = FEATURED_DIGEST.replace(
        "View role and apply: https://bebee.com/us/jobs/p1a-example-01",
        "View role: https://bebee.com/us/jobs/p1a-example-01\n"
        "View role and apply: https://bebee.com/us/jobs/p1a-example-02",
        1,
    )
    assert parse_bebee_email(text=contradictory) == []


def test_details_dash_does_not_shift_title_employer_or_location() -> None:
    link = "View role: https://bebee.com/us/jobs/example-a"
    for title in ("Data Engineer", "Data Engineer — Analytics — Platform"):
        job, = parse_bebee_email(
            text=f"1 more role\n* {title} — Acme · San Diego — Hybrid · Full-time · $100,000 /year\n{link}",
        )
        assert (job["title"], job["company_name"], job["location"], job["salary_text"]) == (
            title, "Acme", "San Diego", "$100,000 /year",
        )


def test_ambiguous_details_are_rejected_without_guessing_at_location() -> None:
    for details in ("San Diego — Hybrid — Remote", "San Diego — Unknown Mode", "— Hybrid · Full-time"):
        text = f"1 more role\n* Data Engineer — Acme · {details}\nView role: https://bebee.com/us/jobs/example-a"
        assert parse_bebee_email(text=text) == []


def test_bulleted_digest_rejects_bad_or_unbound_cards_and_keeps_exact_repeats_once() -> None:
    first = "* Analytics Engineer — Example Employer · Austin\nView role: https://bebee.com/us/jobs/example-a"
    other = "* Senior Data Engineer — Another Employer · Denver\nView role: https://bebee.com/us/jobs/example-b"
    good = "2 more roles\n" + first + "\n" + other
    assert len(parse_bebee_email(text=good)) == 2
    assert len(parse_bebee_email(text="2 more roles\n" + first + "\n" + first)) == 1
    assert parse_bebee_email(text=good.replace("example-b", "example-a")) == []
    for invalid in (
        other.replace("Senior Data Engineer", ""),
        other.replace("Another Employer", ""),
        other.replace("Denver", ""),
        other.replace("https://bebee.com/us/jobs/example-b", "https://bebee.com/api/t/c/synthetic-tracker"),
        other.replace("https://bebee.com/", "https://notbebee.com/"),
        other.replace("example-b", "example-b?apply=true"),
        other.replace("View role:", "View role and apply:"),
        other.split("\n")[0],
    ):
        assert parse_bebee_email(text="2 more roles\n" + first + "\n" + invalid) == []


def test_p1a_same_email_replay_keeps_exact_record_keys_and_historical_fields() -> None:
    with TemporaryDirectory() as temp_dir, patch.object(database, "DATABASE_PATH", Path(temp_dir) / "replay.duckdb"):
        for source, filename, count in (
            ("bebee", "bebee_digest.txt", 20),
            ("jobleads", "jobleads_digest.html", 5),
            ("jobright", "jobright_digest.html", 10),
        ):
            jobs = parse_sanitized_digest(source, filename)
            assert len(jobs) == count
            message_id = f"<p1a-{source}@example.invalid>"
            metadata = {"email_message_id": message_id}
            keys = {database.create_record_key(job, message_id) for job in jobs}
            assert len(keys) == count
            if source == "jobleads":
                # A historical malformed title/employer still has the same
                # URL and occurrence key. Ingest must not overwrite it.
                historical = dict(jobs[0], title="Top section: Title, Company, Location/Chips", company_name="")
                assert database.create_record_key(historical, message_id) in keys
                assert database.insert_jobs([historical], metadata) == (1, 0)
                assert database.insert_jobs(jobs, metadata) == (count - 1, 1)
            else:
                assert database.insert_jobs(jobs, metadata) == (count, 0)
            assert database.insert_jobs(parse_sanitized_digest(source, filename), metadata) == (0, count)
            with database.get_connection() as connection:
                rows = connection.execute(
                    "SELECT record_key, title, company_name FROM raw_jobs WHERE email_message_id = ?",
                    [message_id],
                ).fetchall()
                assert {row[0] for row in rows} == keys
                if source == "jobleads":
                    assert (database.create_record_key(historical, message_id),
                            historical["title"], historical["company_name"]) in rows


LAYOUT_DIR = Path(__file__).resolve().parents[1] / "tests/fixtures/parser_layout_corrections"


def layout_text(name: str) -> str:
    return (LAYOUT_DIR / name).read_text(encoding="utf-8")


def card_fields(jobs: list[dict]) -> list[tuple]:
    return [(j["title"], j["company_name"], j["location"], j["salary_text"], j["apply_url"]) for j in jobs]


def test_sponsored_block_inside_recommendations_is_skipped() -> None:
    text = layout_text("bebee_sponsored_block.txt")
    jobs = parse_bebee_email(text=text)
    assert len(jobs) == 18
    assert [j["source_job_id"] for j in jobs] == [f"example-{n:02d}" for n in range(1, 19)]
    assert card_fields(jobs)[:2] == [
        ("Analytics Engineer II", "Art of Problem Solving", "San Diego", None, "https://bebee.com/us/jobs/example-01"),
        ("Senior Analytics Engineer - Finance", "Shield AI", "San Diego", None, "https://bebee.com/us/jobs/example-02"),
    ]
    assert not any("Premium" in j["title"] or "advertise" in j["apply_url"] for j in jobs)
    # Without the advertising block the same digest gives the same records.
    plain = "\n".join(line for line in text.splitlines()
                      if not line.startswith("[Sponsored]") and "Try Premium:" not in line)
    assert parse_bebee_email(text=plain) == jobs


def test_sponsored_line_without_advertising_link_keeps_digest_unparsed() -> None:
    text = layout_text("bebee_sponsored_block.txt")
    advert = "  Try Premium: https://bebee.com/api/advertise/email/click"
    assert advert in text
    for replacement in (
        "  View role: https://bebee.com/us/jobs/example-99",
        "  Try Premium: https://notbebee.com/api/advertise/email/click",
        "  Try Premium: https://bebee.com/api/t/c/synthetic-tracker",
        "",
    ):
        assert parse_bebee_email(text=text.replace(advert, replacement, 1)) == []


def test_numbered_opportunities_bind_each_item_to_its_own_link() -> None:
    text = layout_text("bebee_numbered_opportunities.txt")
    jobs = parse_bebee_email(text=text)
    assert len(jobs) == 20
    assert [j["source_job_id"] for j in jobs] == [f"example-{n:02d}" for n in range(1, 21)]
    assert card_fields(jobs)[0] == (
        "Data Engineer, Finance (R6329)", "Shield AI", "San Diego", None, "https://bebee.com/us/jobs/example-01",
    )
    assert all(j["location"] == "San Diego" and j["company_name"] for j in jobs)


def test_numbered_item_salary_and_parenthesised_employer() -> None:
    text = (
        "We found 2 new opportunities matching your profile:\n"
        "1. Senior Business Intelligence Analyst — Exol (Remote) [$120,750-$177,100 /year]\n"
        "   https://bebee.com/us/jobs/example-a\n"
        "2. Analytics Engineer — Stealth Startup (Health Tech) (New York)\n"
        "   https://bebee.com/us/jobs/example-b\n"
    )
    assert card_fields(parse_bebee_email(text=text)) == [
        ("Senior Business Intelligence Analyst", "Exol", "Remote", "$120,750-$177,100 /year",
         "https://bebee.com/us/jobs/example-a"),
        ("Analytics Engineer", "Stealth Startup (Health Tech)", "New York", None,
         "https://bebee.com/us/jobs/example-b"),
    ]
    assert parse_bebee_email(text=text.replace("[$120,750-$177,100 /year]", "[Top pick]")) == []


def test_list_layouts_reject_unbound_inconsistent_or_unlocated_items() -> None:
    text = layout_text("bebee_numbered_opportunities.txt")
    for invalid in (
        text.replace("We found 20 new", "We found 21 new", 1),
        text.replace("https://bebee.com/us/jobs/example-05", "https://bebee.com/us/jobs/example-05?apply=true", 1),
        text.replace("https://bebee.com/us/jobs/example-05", "https://bebee.com/api/t/c/synthetic-tracker", 1),
        text.replace("   https://bebee.com/us/jobs/example-05\n", "", 1),
        text.replace("5. Staff Engineer", "6. Staff Engineer", 1),
        text.replace("https://bebee.com/us/jobs/example-06", "https://bebee.com/us/jobs/example-05", 1),
        # A location-less item cannot be told apart from an employer suffix.
        text.replace("Overstory (San Diego)", "Overstory", 1),
        text.replace("10. Staff Data Engineer — Overstory (San Diego)", "- Staff Data Engineer — Overstory · San Diego", 1),
    ):
        assert parse_bebee_email(text=invalid) == []


def test_posted_on_bebee_and_recruiter_pick_lists() -> None:
    posted = parse_bebee_email(text=layout_text("bebee_posted_on_bebee.txt"))
    assert card_fields(posted)[0] == (
        "Analytics Engineer", "Stripe, Inc.", "New York", None, "https://bebee.com/us/jobs/example-01",
    )
    assert len(posted) == 5
    four_parts = layout_text("bebee_posted_on_bebee.txt").replace(
        "Stripe, Inc. · New York", "Stripe, Inc. · New York · Hybrid", 1)
    assert parse_bebee_email(text=four_parts) == []

    picks = parse_bebee_email(text=layout_text("bebee_recruiter_picks.txt"))
    assert [(j["title"], j["company_name"], j["location"], j["salary_text"]) for j in picks] == [
        ("Reports & Visualization Developer - Looker", "InfoVision Inc.", "Dallas-Fort Worth Metroplex",
         "$105,000-$185,000 /year"),
        ("Looker SME", "HCL Technologies", "SECAUCUS, New Jersey", "$115,000-$170,000 /year"),
        ("LookML Developer", "NLB Services", "US", "$124,800-$135,200 /year"),
        ("Looker Developer", "Rootshell Enterprise Technologies", "Sunnyvale, California", "$115,000-$180,000 /year"),
        ("Looker Developer", "BV Teck", "Jersey City, NJ", "$9,583-$13,750 /month"),
    ]
    # The "Discover Premium" link after the list is not a card.
    assert len({j["apply_url"] for j in picks}) == 5


def test_companies_hiring_and_roles_today_headings() -> None:
    hiring = layout_text("bebee_companies_hiring.txt")
    jobs = parse_bebee_email(text=hiring)
    # The featured role names neither employer nor location in the text, so
    # it is not emitted; the four listed companies are.
    assert [(j["company_name"], j["location"], j["source_job_id"]) for j in jobs] == [
        ("Softworld, a Kelly Company", "Village of Westbury", "example-02"),
        ("Apex Systems", "Livonia", "example-03"),
        ("Stealth Startup (Health Tech)", "New York", "example-04"),
        ("Industrial Electric Mfg.", "Remote", "example-05"),
    ]
    assert parse_bebee_email(text="Featured role\n" + hiring) == []
    assert parse_bebee_email(text=hiring.replace(
        "View role and apply: https://bebee.com/us/jobs/example-01",
        "View role and apply: https://bebee.com/api/t/c/synthetic-tracker", 1)) == []
    # The relaxed prelude applies only to the "companies hiring" heading.
    assert parse_bebee_email(text=hiring.replace("4 more companies hiring", "4 more roles", 1)) == []

    today = parse_bebee_email(text=layout_text("bebee_roles_today.txt"))
    assert len(today) == 5
    assert (today[1]["title"], today[1]["location"], today[1]["salary_text"]) == (
        "BUSINESS INTELLIGENCE DEVELOPER - BUSINESS INTELLIGENCE", "Wausau, Wisconsin", "$59,000-$105,000 /year",
    )


def test_sign_in_email_is_not_a_job_alert() -> None:
    text = ("Sign in to your account\nClick the button below to sign in to your BeBee account.\n"
            "https://bebee.com/auth/magic-link/callback\nThis link expires in 15 minutes.\n")
    assert parse_bebee_email(text=text) == []


def main() -> None:
    test_bebee_digest_jobs_are_extracted()
    test_authentic_bullets_bind_fields_to_public_links_and_deduplicate_featured()
    test_repeated_featured_separate_location_and_match_badge_bind_to_recommendation()
    test_distinct_featured_keeps_independently_bound_public_view_link()
    test_distinct_featured_apply_only_link_keeps_digest_unparsed()
    test_missing_or_unsafe_featured_link_keeps_digest_unparsed()
    test_conflicting_featured_identity_or_metadata_keeps_digest_unparsed()
    test_details_dash_does_not_shift_title_employer_or_location()
    test_ambiguous_details_are_rejected_without_guessing_at_location()
    test_bulleted_digest_rejects_bad_or_unbound_cards_and_keeps_exact_repeats_once()
    test_p1a_same_email_replay_keeps_exact_record_keys_and_historical_fields()
    test_sponsored_block_inside_recommendations_is_skipped()
    test_sponsored_line_without_advertising_link_keeps_digest_unparsed()
    test_numbered_opportunities_bind_each_item_to_its_own_link()
    test_numbered_item_salary_and_parenthesised_employer()
    test_list_layouts_reject_unbound_inconsistent_or_unlocated_items()
    test_posted_on_bebee_and_recruiter_pick_lists()
    test_companies_hiring_and_roles_today_headings()
    test_sign_in_email_is_not_a_job_alert()
    print("Bebee parser tests passed.")


if __name__ == "__main__":
    main()
