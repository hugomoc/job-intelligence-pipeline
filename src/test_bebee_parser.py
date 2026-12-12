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
    print("Bebee parser tests passed.")


if __name__ == "__main__":
    main()
