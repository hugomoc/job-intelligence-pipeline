from src.parsers.jobleads import parse_jobleads_email


def test_jobleads_marketing_email_is_ignored() -> None:
    jobs = parse_jobleads_email(
        text="""
        Hugo: Your request for a resume review
        This headhunter might be missing from your network.
        Message from the Founder and Managing Director of JobLeads.
        """
    )

    assert jobs == []


# --------------------------------------------------------------------------
# Intake-2a. Authentic sanitized fixtures: tests/fixtures/jobleads/README.md
# --------------------------------------------------------------------------
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "jobleads"
POSTING = "https://www.jobleads.com/us/job/"
COMMENTED_DIGEST = FIXTURES.parent / "p1a_email_replay/jobleads_digest.html"


def authentic(stem: str) -> dict[str, str]:
    return {
        "html": (FIXTURES / f"{stem}.html").read_text(encoding="utf-8"),
        "text": (FIXTURES / f"{stem}.txt").read_text(encoding="utf-8"),
    }


def parse(fixture: dict[str, str]) -> list[dict]:
    return parse_jobleads_email(text=fixture["text"], html=fixture["html"], links=[])


def card(title, company, location, salary, slug, native_id):
    return {
        "source": "jobleads",
        "source_job_id": native_id,
        "title": title,
        "company_name": company,
        "location": location,
        "salary_text": salary,
        "description": None,
        "apply_url": f"{POSTING}{slug}--{native_id}",
        "posted_age_text": None,
    }


def test_authentic_commented_html_digest_uses_visible_card_fields_and_exact_ids() -> None:
    html = COMMENTED_DIGEST.read_text(encoding="utf-8")
    rows = [
        ("Senior Data Engineer, AI-Ready Analytics Platform", "Radancy",
         "New York, NY (On-site)", "USD 135,000 - 185,000"),
        ("AI Analytics Platform Engineer — Remote (Enterprise)", "Chord Commerce, Inc",
         "New York, NY (Remote)", "USD 150,000 - 200,000"),
        ("Remote Forward-Deployed Data Engineer for Analytics", "CloudBigD",
         "Jersey City, NJ (Remote)", "USD 98,000 - 139,000"),
        ("AI-Driven Data Platform Engineer (Remote)", "Danone",
         "City of White Plains, NY (Hybrid)", "USD 106,000 - 185,000"),
        ("Senior Data Engineer: Build Scalable Data Pipelines", "Elise A.I. Technologies Corp.",
         "New York, NY (On-site)", "USD 240,000 - 300,000"),
    ]
    assert parse_jobleads_email(html=html) == [
        card(*fields, f"p1a-example-{index:02d}", f"f00d{index:020x}")
        for index, fields in enumerate(rows, 1)
    ]


def test_commented_card_missing_fields_does_not_get_them_from_other_rows_or_cards() -> None:
    from bs4 import BeautifulSoup, Comment

    html = COMMENTED_DIGEST.read_text(encoding="utf-8")
    for role in ("Job Title", "Company Name"):
        soup = BeautifulSoup(html, "html.parser")
        marker = soup.find(string=lambda value: isinstance(value, Comment) and value.strip() == role)
        marker.find_next_sibling("tr").decompose()
        jobs = parse_jobleads_email(html=str(soup))
        if role == "Job Title":
            assert jobs == []
        else:
            assert len(jobs) == 5
            assert jobs[0]["title"] == "Senior Data Engineer, AI-Ready Analytics Platform"
            assert jobs[0]["company_name"] == ""
            assert jobs[1]["company_name"] == "Chord Commerce, Inc"


def test_authentic_multi_job_digest_binds_each_card() -> None:
    jobs = parse(authentic("authentic_jobleads_digest_20261203"))

    assert jobs == [
        card("Senior Analytics Engineer, AI & DX Analytics (Remote)", "Square", "New York, NY (On-site)",
             "USD 164,000 - 245,000", "senior-analytics-engineer-ai-dx-analytics-remote--new-york",
             "e574fa0b8c2c74c36b24c4fc9f40ef174"),
        card("Senior C++ Engineer - AI Data Pipelines & Tooling (Remote)", "Alignerr Corp.", "New York, NY (Remote)",
             "USD 96,000 - 138,000", "senior-c-engineer-ai-data-pipelines-tooling-remote--new-york",
             "e3da6fd4c3ace0340a518ea3db46849aa"),
        card("Data Engineer - IoT Pipelines & Analytics (Remote)", "Samsara", "New York, NY (Remote)",
             "USD 99,000 - 167,000", "data-engineer-iot-pipelines-analytics-remote--new-york",
             "efbcd0930af189c6c6b2461bcd1f998d1"),
        card("Senior Data Engineer: AI-Powered Pipelines & Tech Leadership", "Code and Theory, LLC",
             "New York, NY (On-site)", "USD 120,000 - 160,000",
             "senior-data-engineer-ai-powered-pipelines-tech-leadership--new-york",
             "ed5f6a01338dd544562274cff496cda8a"),
        card("Senior Analytics Engineer — Data Pipelines & AI", "New York Life Insurance Co.",
             "New York, NY (Hybrid)", "USD 124,000 - 177,000",
             "senior-analytics-engineer-data-pipelines-ai--new-york", "e62601d175d2d7e64290ee8f897f721fa"),
    ]


def test_authentic_digest_keeps_generic_company_label_unknown_and_multiple_locations() -> None:
    jobs = parse(authentic("authentic_jobleads_digest_generic_company_20261112"))

    assert [(job["title"], job["company_name"], job["location"], job["salary_text"]) for job in jobs] == [
        ("Senior Data Engineer: End-to-End Pipelines Leader (Remote US)", "Dataspace",
         "Chicago, IL; New York, NY (Remote)", "USD 160,000 - 200,000"),
        ("NYC-Based AI Data Engineer: Pipelines & ML Ops", "S&P Global Inc.", "New York, NY (Hybrid)",
         "USD 90,000 - 150,000"),
        # "Remote Jobs" is a generic label, not an advertised employer: unknown.
        ("Senior Data Analyst - AI Analytics Leader (Remote)", "", "City of White Plains, NY (Remote)",
         "USD 100,000 - 150,000"),
        ("AI Data Delivery Lead — Remote/Hybrid", "Toloka", "New York, NY (On-site)", "USD 150,000 - 220,000"),
        ("Data Engineer – Scale Enterprise Analytics Pipelines", "Next Zen AI Strategix",
         "Jersey City, NJ (Hybrid)", "USD 90,000 - 150,000"),
    ]
    assert [job["source_job_id"] for job in jobs] == [
        "ec818482b4f870f6d7e529d742b5b0171", "e70a077428ad6dbb32897400dc1823e26",
        "e3467dfa517294a8173ac7670193d1dae", "e3b8b0ff1ba001d3b4045321c2465719b",
        "e58ab6edb9a940f1463f16eba802094ab",
    ]
    assert all(job["apply_url"].endswith("--" + job["source_job_id"]) for job in jobs)


def test_authentic_marketing_email_is_rejected() -> None:
    assert parse(authentic("authentic_jobleads_marketing_20261122")) == []


def test_digest_interstitial_and_footer_links_are_not_cards() -> None:
    # The authentic digest contains a résumé-review interstitial between cards
    # and "View all results" / help / social links; none becomes a job.
    jobs = parse(authentic("authentic_jobleads_digest_20261203"))
    assert len(jobs) == 5
    assert all(job["apply_url"].startswith(POSTING) for job in jobs)


def test_plain_text_alternative_alone_is_not_parsed() -> None:
    # The authentic text part omits the advertised employer; cards are parsed
    # only from the HTML part, where title and company are bound per card.
    fixture = authentic("authentic_jobleads_digest_20261203")
    assert parse_jobleads_email(text=fixture["text"], html=None, links=[]) == []


# --------------------------------------------------------------------------
# SYNTHETIC edge-case fixtures (not authentic): mirror the authentic card
# structure (header strings, then "•" detail rows, then a "View job" link).
# --------------------------------------------------------------------------
def synthetic_card(title=None, company=None, rows=("Austin, TX | Hybrid", "USD 100,000 - 120,000 | Full-time"),
                   href=f"{POSTING}data-engineer--austin--0a1b2c3d4e5f", extra_links=()):
    header = "".join(f"<tr><td><div>{value}</div></td></tr>" for value in (title, company) if value is not None)
    details = "".join(f"<tr><td><table><tr><td><div>•</div></td><td><div>{row}</div></td></tr></table></td></tr>"
                      for row in rows)
    link = f"<tr><td><a href='{href}'>View job</a></td></tr>" if href else ""
    more = "".join(f"<tr><td><a href='{extra}'>View job</a></td></tr>" for extra in extra_links)
    return f"<tr><td><table class='card'>{header}{details}{link}{more}</table></td></tr>"


def synthetic_email(*cards: str) -> str:
    return f"<html><body><table class='digest'>{''.join(cards)}</table></body></html>"


def test_synthetic_missing_company_and_location_stay_unknown() -> None:
    html = synthetic_email(
        synthetic_card("Data Engineer", None, href=f"{POSTING}data-engineer--austin--0a1b2c3d4e5f"),
        synthetic_card("Analytics Engineer", "Acme Corp", rows=("USD 90,000 - 99,000 | Full-time",),
                       href=f"{POSTING}analytics-engineer--remote--1a2b3c4d5e6f"),
    )
    jobs = parse_jobleads_email(html=html)
    assert [(job["title"], job["company_name"], job["location"]) for job in jobs] == [
        ("Data Engineer", "", "Austin, TX (Hybrid)"),
        ("Analytics Engineer", "Acme Corp", None),
    ]


def test_synthetic_malformed_neighbors_do_not_leak_fields() -> None:
    orphan = synthetic_card("Orphan Title Without Link", "Orphan Co", href=None)         # no posting link
    data_engineer = synthetic_card("Data Engineer", "Acme Corp", href=f"{POSTING}data-engineer--austin--0a1b2c3d4e5f")
    untitled = synthetic_card(None, None, href=f"{POSTING}untitled--austin--2a2b2c2d2e2f")  # no title: unbindable
    bi_analyst = synthetic_card("BI Analyst", "Beta LLC", rows=("Denver, CO | Remote",),
                                href=f"{POSTING}bi-analyst--denver--3a3b3c3d3e3f")
    # A validated posting that cannot be bound leaves the whole email unparsed (it stays unmarked).
    assert parse_jobleads_email(html=synthetic_email(orphan, data_engineer, untitled, bi_analyst)) == []
    # Without it, the valid cards keep their own fields and the link-less neighbour leaks nothing.
    jobs = parse_jobleads_email(html=synthetic_email(orphan, data_engineer, bi_analyst))
    assert [(job["title"], job["company_name"], job["location"], job["source_job_id"]) for job in jobs] == [
        ("Data Engineer", "Acme Corp", "Austin, TX (Hybrid)", "0a1b2c3d4e5f"),
        ("BI Analyst", "Beta LLC", "Denver, CO (Remote)", "3a3b3c3d3e3f"),
    ]


def test_synthetic_single_card_with_linkless_neighbor_does_not_absorb_it() -> None:
    # Only one linked card in the whole email: its container must not grow to
    # swallow an adjacent card that has no posting link.
    html = synthetic_email(
        synthetic_card("Orphan Title Without Link", "Orphan Co", rows=("Boston, MA | Remote",), href=None),
        synthetic_card("Data Engineer", "Acme Corp", href=f"{POSTING}data-engineer--austin--0a1b2c3d4e5f"),
    )
    jobs = parse_jobleads_email(html=html)
    assert [(job["title"], job["company_name"], job["location"]) for job in jobs] == [
        ("Data Engineer", "Acme Corp", "Austin, TX (Hybrid)"),
    ]


def test_synthetic_posting_card_without_detail_rows_does_not_take_neighbor_fields() -> None:
    html = synthetic_email(
        synthetic_card("Orphan Title Without Link", "Orphan Co", rows=("Boston, MA | Remote",), href=None),
        synthetic_card("Data Engineer", "Acme Corp", rows=(), href=f"{POSTING}data-engineer--austin--0a1b2c3d4e5f"),
    )
    assert parse_jobleads_email(html=html) == []


def test_synthetic_posting_card_without_title_does_not_take_neighbor_fields() -> None:
    html = synthetic_email(
        synthetic_card("Orphan Title Without Link", "Orphan Co", href=None),
        synthetic_card(None, None, href=f"{POSTING}data-engineer--austin--0a1b2c3d4e5f"),
    )
    assert parse_jobleads_email(html=html) == []


def test_authentic_digest_with_one_unbindable_posting_yields_nothing() -> None:
    # Derived in memory from the authentic digest: the third card loses its "•" detail
    # markers, so its posting cannot be bound. No partial result (four jobs) is returned.
    from bs4 import BeautifulSoup
    fixture = authentic("authentic_jobleads_digest_20261203")
    soup = BeautifulSoup(fixture["html"], "html.parser")
    third = [a for a in soup.find_all("a", href=True) if a["href"].startswith(POSTING)][2]
    for bullet in third.find_parent("table").find_all(string=lambda value: value.strip() == "•"):
        bullet.replace_with("")
    assert parse_jobleads_email(text=fixture["text"], html=str(soup), links=[]) == []


def test_synthetic_duplicate_links_yield_one_job_per_posting() -> None:
    url = f"{POSTING}data-engineer--austin--0a1b2c3d4e5f"
    html = synthetic_email(
        synthetic_card("Data Engineer", "Acme Corp", href=url, extra_links=(url + "?utm_source=email",)),
        synthetic_card("Data Engineer", "Acme Corp", href=url + "?utm_campaign=repeat"),   # repeated card
    )
    jobs = parse_jobleads_email(html=html)
    assert len(jobs) == 1
    assert jobs[0]["apply_url"] == url and jobs[0]["source_job_id"] == "0a1b2c3d4e5f"
    # An unbindable link outside the card, then the card's own link: the posting still binds, once.
    outside = (f"<tr><td><table class='banner'><tr><td><a href='{url}?utm_source=banner'>View job</a>"
               "</td></tr></table></td></tr>")
    jobs = parse_jobleads_email(html=synthetic_email(outside, synthetic_card("Data Engineer", "Acme Corp", href=url)))
    assert [(job["title"], job["company_name"], job["apply_url"], job["source_job_id"]) for job in jobs] == [
        ("Data Engineer", "Acme Corp", url, "0a1b2c3d4e5f"),
    ]


def test_synthetic_tracking_query_is_removed_and_identity_is_stable() -> None:
    url = f"{POSTING}data-engineer--austin--0a1b2c3d4e5f"
    first = parse_jobleads_email(html=synthetic_email(synthetic_card("Data Engineer", "Acme Corp",
                                                                     href=url + "?uid=x&utm_source=a")))
    second = parse_jobleads_email(html=synthetic_email(synthetic_card("Data Engineer", "Acme Corp",
                                                                      href=url + "?utm_source=b#top")))
    assert first[0]["apply_url"] == second[0]["apply_url"] == url
    assert first[0]["source_job_id"] == second[0]["source_job_id"] == "0a1b2c3d4e5f"


def test_synthetic_container_with_two_postings_is_not_bound() -> None:
    # One card container holding two different postings is ambiguous: no fields are guessed.
    html = synthetic_email(synthetic_card("Data Engineer", "Acme Corp",
                                          extra_links=(f"{POSTING}other-role--austin--9a9b9c9d9e9f",)))
    assert parse_jobleads_email(html=html) == []


def test_synthetic_non_posting_jobleads_links_are_ignored() -> None:
    html = synthetic_email(
        synthetic_card("Search results", None, href="https://www.jobleads.com/us/jobs"),
        synthetic_card("Your matches", None, href="https://www.jobleads.com/search/jobs?q=data"),
        synthetic_card("Lookalike", "Acme Corp", href="https://www.jobleads.com.evil.example/us/job/x--y--0a1b2c3d4e5f"),
        synthetic_card("No native id", "Acme Corp", href=f"{POSTING}data-engineer--austin"),
    )
    assert parse_jobleads_email(html=html) == []


# SYNTHETIC single "top pick" stand-in (not authentic, not the real layout).
# The single top-pick layout is NOT supported: no authentic sanitized fixture
# exists. This stand-in only reproduces the two features recorded for it by the
# December 4 audit and the top-pick retrieval diagnostics: one posting, and
# visible card text (employer, personalized header) inside links. A card whose
# fields sit in link text is not the evidenced digest layout and must not be bound.
def synthetic_top_pick(employer_href: str) -> str:
    return ("<html><body><table class='top-pick'>"
            "<tr><td><div>Your top pick for today</div></td></tr>"
            "<tr><td><div>Data Engineer</div></td></tr>"
            f"<tr><td><a href='{employer_href}'>Acme Corp</a></td></tr>"
            "<tr><td><table><tr><td><div>•</div></td><td><div>Austin, TX | Hybrid</div></td></tr></table></td></tr>"
            f"<tr><td><a href='{POSTING}data-engineer--austin--0a1b2c3d4e5f'>View job</a></td></tr>"
            "</table></body></html>")


def test_synthetic_top_pick_with_linked_card_text_is_not_parsed() -> None:
    for employer_href in (f"{POSTING}data-engineer--austin--0a1b2c3d4e5f",   # employer links to the posting
                          "https://www.jobleads.com/us/company/acme-corp"):  # employer links elsewhere
        assert parse_jobleads_email(html=synthetic_top_pick(employer_href)) == []


def test_unsupported_top_pick_email_stays_unmarked_and_eligible() -> None:
    import os
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from src import database, ingest_all

    digest = authentic("authentic_jobleads_digest_20261203")
    messages = [
        {"subject": "New jobs", "date": "Thu, 03 Dec 2026 17:40:39 +0000", "folder": "jobs/Jobleads",
         "email_message_id": "<synthetic-digest@test>", "text": digest["text"], "html": digest["html"], "links": []},
        {"subject": "Top pick", "date": "Fri, 04 Dec 2026 20:25:23 +0000", "folder": "jobs/Jobleads",
         "email_message_id": "<synthetic-top-pick@test>", "text": "",
         "html": synthetic_top_pick(f"{POSTING}data-engineer--austin--0a1b2c3d4e5f"), "links": []},
    ]
    source = {"source_id": "jobleads", "source_name": "JobLeads", "mailbox_folder": "jobs/Jobleads"}
    with TemporaryDirectory() as directory:
        path = Path(directory) / "jobs.duckdb"
        with patch.object(database, "DATABASE_PATH", path), patch.object(database, "DATA_DIR", Path(directory)), \
                patch.dict(os.environ, {"JOB_INTELLIGENCE_DB_PATH": str(path)}), \
                patch.object(ingest_all, "read_messages", return_value=messages):
            assert ingest_all.ingest_source(source) == (5, 0, 0)      # only the digest's cards
            assert database.is_email_processed("jobleads", messages[0])
            assert not database.is_email_processed("jobleads", messages[1])
            # A later run skips only the digest; the top pick is read and parsed again (still eligible).
            assert ingest_all.ingest_source(source) == (0, 0, 1)
            assert not database.is_email_processed("jobleads", messages[1])


def test_ingestion_marks_job_emails_and_leaves_non_job_emails_unmarked() -> None:
    import os
    from tempfile import TemporaryDirectory
    from unittest.mock import patch
    from src import database, ingest_all

    digest = authentic("authentic_jobleads_digest_20261203")
    marketing = authentic("authentic_jobleads_marketing_20261122")
    messages = [
        {"subject": "New jobs", "date": "Thu, 03 Dec 2026 17:40:39 +0000", "folder": "jobs/Jobleads",
         "email_message_id": "<synthetic-digest@test>", "text": digest["text"], "html": digest["html"], "links": []},
        {"subject": "A short read", "date": "Sun, 22 Nov 2026 17:44:27 +0000", "folder": "jobs/Jobleads",
         "email_message_id": "<synthetic-marketing@test>", "text": marketing["text"], "html": marketing["html"],
         "links": []},
    ]
    source = {"source_id": "jobleads", "source_name": "JobLeads", "mailbox_folder": "jobs/Jobleads"}
    with TemporaryDirectory() as directory:
        path = Path(directory) / "jobs.duckdb"
        with patch.object(database, "DATABASE_PATH", path), patch.object(database, "DATA_DIR", Path(directory)), \
                patch.dict(os.environ, {"JOB_INTELLIGENCE_DB_PATH": str(path)}), \
                patch.object(ingest_all, "read_messages", return_value=messages):
            inserted, duplicates, skipped = ingest_all.ingest_source(source)
            assert (inserted, duplicates, skipped) == (5, 0, 0)
            assert database.is_email_processed("jobleads", messages[0])
            assert not database.is_email_processed("jobleads", messages[1])   # empty result stays unmarked
            # Re-running skips the processed digest and still leaves the non-job email unmarked.
            assert ingest_all.ingest_source(source) == (0, 0, 1)
            assert not database.is_email_processed("jobleads", messages[1])


def main() -> None:
    test_jobleads_marketing_email_is_ignored()
    test_authentic_commented_html_digest_uses_visible_card_fields_and_exact_ids()
    test_commented_card_missing_fields_does_not_get_them_from_other_rows_or_cards()
    test_authentic_multi_job_digest_binds_each_card()
    test_authentic_digest_keeps_generic_company_label_unknown_and_multiple_locations()
    test_authentic_marketing_email_is_rejected()
    test_digest_interstitial_and_footer_links_are_not_cards()
    test_plain_text_alternative_alone_is_not_parsed()
    test_synthetic_missing_company_and_location_stay_unknown()
    test_synthetic_malformed_neighbors_do_not_leak_fields()
    test_synthetic_single_card_with_linkless_neighbor_does_not_absorb_it()
    test_synthetic_posting_card_without_detail_rows_does_not_take_neighbor_fields()
    test_synthetic_posting_card_without_title_does_not_take_neighbor_fields()
    test_authentic_digest_with_one_unbindable_posting_yields_nothing()
    test_synthetic_duplicate_links_yield_one_job_per_posting()
    test_synthetic_tracking_query_is_removed_and_identity_is_stable()
    test_synthetic_container_with_two_postings_is_not_bound()
    test_synthetic_non_posting_jobleads_links_are_ignored()
    test_synthetic_top_pick_with_linked_card_text_is_not_parsed()
    test_unsupported_top_pick_email_stays_unmarked_and_eligible()
    test_ingestion_marks_job_emails_and_leaves_non_job_emails_unmarked()
    print("JobLeads parser tests passed.")


if __name__ == "__main__":
    main()
