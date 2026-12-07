"""Levels.fyi job-alert parser tests (Intake-2b).

Authentic sanitized fixtures: tests/fixtures/levels/README.md. Every other
input below is SYNTHETIC and labelled as such; synthetic cards copy only the
evidenced card structure (a posting link wrapping a ``salary-row`` table).
"""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import quote

from bs4 import BeautifulSoup

from src.parsers import levels
from src.parsers.builtin import parse_builtin_email

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "levels"
POSTING = "https://www.levels.fyi/jobs?jobId="


def authentic(stem: str) -> dict[str, str]:
    return {
        "html": (FIXTURES / f"{stem}.html").read_text(encoding="utf-8"),
        "text": (FIXTURES / f"{stem}.txt").read_text(encoding="utf-8"),
    }


def parse(fixture: dict[str, str]) -> list[dict]:
    return levels.parse_levels_email(text=fixture["text"], html=fixture["html"], links=[])


def job(title, company, location, salary, job_id):
    return {
        "source": "levels",
        "source_job_id": job_id,
        "title": title,
        "company_name": company,
        "location": location,
        "salary_text": salary,
        "description": None,
        "apply_url": POSTING + job_id,
        "posted_age_text": None,
    }


DECEMBER_1 = [
    job("Data Analytics Engineer", "Rent the Runway", "Brooklyn, NY (Rent the Runway HQ)", "$100,000 - $119,000",
        "06cja3n1zwbx7"),
    job("Staff Analytics Engineer", "Zocdoc", "New York, New York, United States", "$194,156 - $298,000",
        "042ipsdvvcyts"),
    job("Sr Cloud Solution Architect - Analytics", "Microsoft", "United States", "$143,400 - $363,600",
        "3nr9o573radcx"),
    job("Software Engineer II", "Microsoft", "United States", "$637,100 - $737,200", "3eb6l6n2wdqyi"),
    job("Cloud Solution Architect - Modernization", "Microsoft", "United States", "$114,413 - $363,600",
        "2jsfdtecq6rjw"),
    job("Data Engineer", "Intuitive", "Sunnyvale, CA", "$221,100 - $437,900", "2975jflyalwcr"),
    job("Data Engineer", "Harnham", "Chicago, IL", "$150,000", "36frg9ut2ibrb"),
    job("Data Engineer", "Harnham", "Chicago, IL", "$150,000 - $180,000", "3vz9s0p0bb31h"),
    job("Data Engineer", "Harnham", "Chicago, IL", "$150,000 - $180,000", "092y4fbdwceng"),
    job("Data Engineer", "Experis", "San Jose, CA", "$150,000", "26et2xgpoje8v"),
    job("Senior Business Intelligence Analyst", "Symbotic", "United States", "$120,750 - $177,100", "1ch9nwyuhp2qf"),
    job("Business Intelligence Analyst", "Five Star Bank", "Warsaw, NY", None, "296qvhpovzk7e"),
    job("Business Intelligence Analyst", "Five Star Bank", "Rochester, NY", None, "3lywrnk6zf1j9"),
    job("Business Intelligence Analyst", "Five Star Bank", "Buffalo, NY", None, "072hw76kkag4p"),
    job("Senior Business Intelligence Developer", "Steris", "Mentor, OH", "$81,750 - $110,000", "0dxdhj4rdibtc"),
]

NOVEMBER_10 = [
    job("DSX Electrical Engineer", "Nvidia", "Santa Clara, CA", "$250,000", "2jwi5c31lvd64"),
    job("DSX Energy Engineer", "Nvidia", "Santa Clara, CA", "$250,000", "1r33hg7fphy1h"),
    job("Principal Data Scientist - Product Analytics - XBOX Growth", "Microsoft", "United States",
        "$303,000 - $419,200", "0byvds8kp21qa"),
    job("Senior Software Engineer", "Microsoft", "Redmond, WA", "$695,200 - $796,000", "2008owr86r1rp"),
    job("Senior Software Engineering Manager", "Microsoft", "Redmond, WA", "$256,600 - $795,000", "1hf68dyz2pobd"),
    job("Business Intelligence Analyst", "Arconic", "Norcross, GA", None, "0tduibedepvwz"),
    job("Business Strategy Lead - Hybrid Cloud", "Microsoft", "Redmond, WA", "$137,600 - $222,600", "24ajswwai19iz"),
    job("Frontier Tools Architect", "Microsoft", "United States", "$134,113 - $367,600", "34ze14d4itq8g"),
    job("Principal Security Research Manager", "Microsoft", "United States", "$256,812 - $373,012", "3h4nwjm24k92l"),
    job("Business Intelligence Developer", "Crown Equipment", "New Bremen, OH", None, "3eu73dt389y5j"),
    job("Business Intelligence Developer", "Insight Global", "United States", "$98,600", "25vt17ygwjrnf"),
    job("Developer II - Business Intelligence", "HonorHealth", "Phoenix, AZ", None, "0b8ya2i4o5zgy"),
    job("Business Intelligence Analyst / Developer", "Prudent Consulting", "Greensboro, NC", None, "1iq5wmd5j5nua"),
    job("Principal Technical Program Manager", "Microsoft", "United States", "$295,000 - $411,200", "3626a7byr2okp"),
    job("Digital Community Support Manager", "Microsoft", "United States", "$194,000 - $310,200", "2z97swgd8l3nl"),
    job("Software Development Engineer, Data and Analytics", "Amazon", "United States", "$274,000 - $365,000",
        "1dpbe6la39dbo"),
    job("Analytics Engineer", "Proven Recruiting", "Katy, TX", None, "0welodb2tzmu6"),
]

# Postings shown as two separate cards (one per alert section) in the authentic digests.
REPEATED = {
    "authentic_levels_digest_20261201": {"0dxdhj4rdibtc", "1ch9nwyuhp2qf", "296qvhpovzk7e", "3lywrnk6zf1j9",
                                         "072hw76kkag4p"},
    "authentic_levels_digest_20261110": {"0byvds8kp21qa", "3eu73dt389y5j", "0tduibedepvwz"},
}


# ------------------------------------------------------------------ authentic fixtures
def test_authentic_december_digest_yields_15_jobs_with_exact_fields() -> None:
    assert parse(authentic("authentic_levels_digest_20261201")) == DECEMBER_1


def test_authentic_november_digest_yields_17_jobs_with_exact_fields() -> None:
    assert parse(authentic("authentic_levels_digest_20261110")) == NOVEMBER_10


def test_authentic_digests_have_32_distinct_postings_and_24_salaries() -> None:
    jobs = parse(authentic("authentic_levels_digest_20261201")) + parse(authentic("authentic_levels_digest_20261110"))
    assert len(jobs) == 32
    assert len({j["source_job_id"] for j in jobs}) == 32      # no posting shared across the two emails
    assert sum(1 for j in jobs if j["salary_text"]) == 24


def anchors_by_posting(html: str) -> dict[str, list]:
    found: dict[str, list] = {}
    for anchor in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        posting = levels.canonical_posting(anchor["href"])
        if posting:
            found.setdefault(posting[1], []).append(anchor)
    return found


def test_authentic_repeated_cards_yield_one_job_per_posting() -> None:
    for stem, repeated in REPEATED.items():
        fixture = authentic(stem)
        by_posting = anchors_by_posting(fixture["html"])
        assert {job_id for job_id, anchors in by_posting.items() if len(anchors) > 1} == repeated
        for job_id in repeated:      # each repeated posting: two SEPARATE cards
            cards = [anchor.select(".salary-row") for anchor in by_posting[job_id]]
            assert len(cards) == 2 and all(len(c) == 1 for c in cards) and cards[0][0] is not cards[1][0]
        ids = [j["source_job_id"] for j in parse(fixture)]
        assert len(ids) == len(set(ids)) == len(by_posting) and repeated <= set(ids)


def test_authentic_same_title_and_company_with_different_ids_stay_independent() -> None:
    jobs = parse(authentic("authentic_levels_digest_20261201"))
    harnham = [j for j in jobs if (j["title"], j["company_name"]) == ("Data Engineer", "Harnham")]
    five_star = [j for j in jobs if j["company_name"] == "Five Star Bank"]
    assert len(harnham) == 3 and len({j["source_job_id"] for j in harnham}) == 3
    assert [j["salary_text"] for j in harnham] == ["$150,000", "$150,000 - $180,000", "$150,000 - $180,000"]
    assert len(five_star) == 3 and len({j["source_job_id"] for j in five_star}) == 3
    assert [j["location"] for j in five_star] == ["Warsaw, NY", "Rochester, NY", "Buffalo, NY"]


def mutated(stem: str, job_id: str, occurrence: int, edit) -> dict[str, str]:
    """The authentic fixture with ONE card of one posting edited (in memory)."""
    fixture = authentic(stem)
    soup = BeautifulSoup(fixture["html"], "html.parser")
    anchors = [a for a in soup.find_all("a", href=True) if a["href"] == POSTING + job_id]
    edit(anchors[occurrence])
    return {"html": str(soup), "text": fixture["text"]}


def set_text(selector: str, value: str):
    def edit(anchor) -> None:
        anchor.select_one(selector).string = value
    return edit


def test_authentic_conflicting_repeated_cards_reject_the_email() -> None:
    stem, steris = "authentic_levels_digest_20261201", "0dxdhj4rdibtc"
    assert parse(mutated(stem, steris, 1, lambda a: None)) == DECEMBER_1      # unedited control
    for selector, value in ((".salary-column-header span", "$81,750 - $120,000"),
                            (".truncatedTitle", "Business Intelligence Developer"),
                            (".company-name.text-center", "Steris Corp"),
                            (".location-subtext", "Cleveland, OH")):
        assert parse(mutated(stem, steris, 1, set_text(selector, value))) == [], selector


def test_authentic_repeated_card_missing_a_field_is_not_combined() -> None:
    # The second card lacks the salary the first card shows: complementary fields are not merged.
    stem, steris = "authentic_levels_digest_20261201", "0dxdhj4rdibtc"
    assert parse(mutated(stem, steris, 1, lambda a: a.select_one(".salary-column-header").decompose())) == []


def test_authentic_repeated_cards_compare_normalized_whitespace() -> None:
    stem, steris = "authentic_levels_digest_20261201", "0dxdhj4rdibtc"
    spaced = set_text(".truncatedTitle", "  Senior Business Intelligence   Developer ")
    assert parse(mutated(stem, steris, 1, spaced)) == DECEMBER_1


def test_authentic_digest_with_one_unbindable_posting_yields_nothing() -> None:
    # Intuitive (a posting with a single card) loses its title: no defensible job for that posting.
    stem = "authentic_levels_digest_20261201"
    assert parse(mutated(stem, "2975jflyalwcr", 0, lambda a: a.select_one(".truncatedTitle").decompose())) == []


def test_authentic_repeated_posting_with_one_malformed_card_rejects_the_email() -> None:
    # Every physical job card must bind, even when another card of the same posting is valid.
    stem, steris = "authentic_levels_digest_20261201", "0dxdhj4rdibtc"

    def untitled(anchor) -> None:
        anchor.select_one(".truncatedTitle").decompose()

    def untitled_and_conflicting(anchor) -> None:
        untitled(anchor)
        for selector, value in ((".company-name.text-center", "Other Co"), (".location-subtext", "Elsewhere"),
                                (".salary-column-header span", "$1")):
            set_text(selector, value)(anchor)

    def two_titles(anchor) -> None:
        title = anchor.select_one(".truncatedTitle")
        title.insert_after(BeautifulSoup('<p class="truncatedTitle">Other title</p>', "html.parser"))

    for edit in (untitled, untitled_and_conflicting, two_titles):
        assert parse(mutated(stem, steris, 1, edit)) == [], edit.__name__


def test_authentic_product_update_yields_no_jobs() -> None:
    assert parse(authentic("authentic_levels_product_update_20261116")) == []


def test_plain_text_alternative_alone_is_not_parsed() -> None:
    fixture = authentic("authentic_levels_digest_20261201")
    assert levels.parse_levels_email(text=fixture["text"], html=None, links=[]) == []


# ------------------------------------------------------------------ SYNTHETIC inputs
def etk(destination: str, safe: str = ":=") -> str:
    """SYNTHETIC etk.levels.fyi /CL0/ wrapper. safe=":=" keeps "=" literal in the encoded destination
    (the authentic shape); safe="" encodes it fully."""
    return f"https://etk.levels.fyi/CL0/{quote(destination, safe=safe)}/1/0100018c-aaaa-bbbb-000000/Xy9z=123"


def card(href: str, title: str | None = "Data Engineer", company: str | None = "Acme Corp",
         location: str | None = "Austin, TX", salary: str | None = "$150,000 - $180,000",
         apply_link: str | None = None) -> str:
    """SYNTHETIC card with the authentic structure: the posting link wraps a salary-row table."""
    details = '<p class="margin0 company-name"></p>'
    details += f'<p class="margin0 company-name text-center">{company}</p>' if company is not None else ""
    details += f'<span class="location-subtext margin0">{location}</span>' if location is not None else ""
    middle = f'<p class="salary-column-value margin0 truncatedTitle">{title}</p>' if title is not None else ""
    middle += (f'<div class="salary-column-header"><span class="margin0">{salary}</span></div>'
               if salary is not None else "")
    apply = f'<a href="{apply_link}">Apply</a>' if apply_link else '<p class="margin0">Apply</p>'
    return (f'<a href="{href}"><table class="row-content stack salary-row" role="presentation"><tbody><tr>'
            f'<td class="column column-1"><div class="logo-container"></div>{details}</td>'
            f'<td class="column column-3">{middle}</td>'
            f'<td class="column column-3"><div class="salary-column-value total-comp-value applyNow">{apply}</div>'
            "</td></tr></tbody></table></a>")


def digest(*cards: str, extra: str = "") -> str:
    return ('<html><body><h1 class="section-header">[saved search redacted]</h1>'
            + "".join(cards) + extra + '<a href="https://www.levels.fyi/">See all jobs</a></body></html>')


A, B = "a1b2c3d4e5f6g", "h7i8j9k0l1m2n"
DIRECT_A = f"https://www.levels.fyi/jobs?utm_source=job_alert&utm_medium=email&jobId={A}"


def synthetic_parse(html: str) -> list[dict]:
    return levels.parse_levels_email(text="", html=html, links=[])


def test_synthetic_repeated_links_within_one_card_yield_one_job() -> None:
    wrapped_and_inner = card(etk(DIRECT_A), apply_link=POSTING + A)           # inner link inside the card
    inner_only = ('<table class="row-content stack salary-row"><tbody><tr><td>'
                  f'<a href="{DIRECT_A}"><p class="margin0 company-name">Acme Corp</p></a>'
                  '<span class="location-subtext">Austin, TX</span>'
                  '<p class="truncatedTitle">Data Engineer</p></td>'
                  f'<td><a href="{etk(DIRECT_A)}">Apply</a></td></tr></tbody></table>')
    for html in (digest(wrapped_and_inner), digest(inner_only)):
        assert synthetic_parse(html) == [job("Data Engineer", "Acme Corp", "Austin, TX",
                                             "$150,000 - $180,000" if "salary-column-header" in html else None, A)]


def test_synthetic_outside_link_followed_by_valid_card_binds_the_card() -> None:
    outside = f'<p><a href="{etk(DIRECT_A)}">See this job</a></p>'          # no card: cannot bind
    expected = [job("Data Engineer", "Acme Corp", "Austin, TX", "$150,000 - $180,000", A)]
    assert synthetic_parse(digest(outside + card(etk(DIRECT_A)))) == expected        # outside link first
    assert synthetic_parse(digest(card(etk(DIRECT_A)), extra=outside)) == expected


def test_synthetic_unbindable_distinct_posting_rejects_the_digest() -> None:
    outside_b = f'<p><a href="{POSTING + B}">Another job</a></p>'           # posting B has no card at all
    assert synthetic_parse(digest(card(etk(DIRECT_A)), extra=outside_b)) == []


def test_synthetic_link_outside_a_card_never_takes_fields_from_its_container() -> None:
    banner = ('<table><tr><td><p class="truncatedTitle">Featured roles</p><span class="location-subtext">Anywhere'
              f'</span><a href="{POSTING + B}">See job</a></td></tr></table>')    # B has no card of its own
    assert synthetic_parse(digest(card(POSTING + A), extra=banner)) == []


def test_synthetic_missing_optional_fields_stay_unknown() -> None:
    assert synthetic_parse(digest(card(POSTING + A, company=None, location=None, salary=None))) == \
        [job("Data Engineer", "", None, None, A)]


def test_synthetic_malformed_neighbors_do_not_leak_fields() -> None:
    sparse = card(POSTING + A, company=None, location=None, salary=None)
    full = card(POSTING + B, title="BI Analyst", company="Beta LLC", location="Remote", salary="$120,000")
    assert synthetic_parse(digest(sparse, full)) == [job("Data Engineer", "", None, None, A),
                                                     job("BI Analyst", "Beta LLC", "Remote", "$120,000", B)]
    untitled = card(POSTING + A, title=None)
    assert synthetic_parse(digest(untitled, full)) == []          # A cannot bind; B's title is never borrowed
    two_titles = card(POSTING + A).replace('truncatedTitle">Data Engineer</p>',
                                           'truncatedTitle">Data Engineer</p><p class="truncatedTitle">Other</p>')
    assert two_titles.count("truncatedTitle") == 2
    assert synthetic_parse(digest(two_titles, full)) == []


def test_synthetic_card_holding_two_postings_is_not_bound() -> None:
    mixed = card(POSTING + A, apply_link=POSTING + B)
    assert synthetic_parse(digest(mixed)) == []


def test_synthetic_card_without_a_validated_posting_rejects_the_email() -> None:
    for href in ("https://www.levels.fyi/jobs?jobId=", f"https://www.levels.fyi/jobs?jobId={A}&jobId={B}",
                 f"https://levels.fyi.evil.test/jobs?jobId={A}", "https://click.tracker.test/r?u=" + quote(DIRECT_A)):
        assert synthetic_parse(digest(card(POSTING + B), card(href))) == [], href


def test_synthetic_direct_and_encoded_links_share_one_identity() -> None:
    forms = (DIRECT_A, f"https://levels.fyi/jobs/?jobId={A}#top", f"https://www.levels.fyi/jobs?jobId={A}&jobId={A}",
             etk(DIRECT_A), etk(DIRECT_A, safe=""), etk(quote(DIRECT_A, safe="")),
             "https://ETK.levels.fyi/CL0/" + quote(DIRECT_A, safe=":=") + "/1/x/y=1")
    for href in forms:
        assert levels.canonical_posting(href) == (POSTING + A, A), href
    assert synthetic_parse(digest(*(card(href) for href in forms))) == \
        [job("Data Engineer", "Acme Corp", "Austin, TX", "$150,000 - $180,000", A)]


def test_synthetic_literal_equals_wrapper_with_job_id_last_keeps_only_the_job_id() -> None:
    href = etk(f"https://www.levels.fyi/jobs?utm_source=job_alert&sub=Zz9&jobId={A}")
    assert "jobId=" + A + "/1/" in href          # "=" literal; the wrapper suffix follows the jobId
    assert levels.canonical_posting(href) == (POSTING + A, A)


def test_synthetic_lookalikes_malformed_destinations_and_conflicts_are_rejected() -> None:
    for href in (f"https://levels.fyi.evil.test/jobs?jobId={A}", f"https://evil-levels.fyi/jobs?jobId={A}",
                 f"https://www.levels.fyi@evil.test/jobs?jobId={A}",
                 f"https://etk.levels.fyi.evil.test/CL0/{quote(DIRECT_A, safe=':=')}/1/x/y=1",
                 f"https://click.tracker.test/CL0/{quote(DIRECT_A, safe=':=')}/1/x/y=1",
                 "https://www.levels.fyi/jobs?jobId=", "https://www.levels.fyi/jobs?jobId=ab",
                 "https://www.levels.fyi/jobs?jobId=a1b2c3%24d4e5", f"https://www.levels.fyi/jobs/{A}?jobId={A}",
                 f"https://www.levels.fyi/jobs?jobid={A}", f"https://www.levels.fyi/jobs?jobId={A}&jobId={B}",
                 f"ftp://www.levels.fyi/jobs?jobId={A}", f"https://www.levels.fyi:8443/jobs?jobId={A}",
                 "https://etk.levels.fyi/CL0/not-a-url/1/x/y=1", f"https://etk.levels.fyi/XX9/{quote(DIRECT_A)}/1/x",
                 etk(etk(DIRECT_A)), etk(f"https://evil.test/jobs?jobId={A}"),
                 # invalid OUTER wrappers around a valid destination
                 etk(DIRECT_A).replace("https://", "ftp://", 1), etk(DIRECT_A).replace("https://", "https://u:p@", 1),
                 etk(DIRECT_A).replace("etk.levels.fyi/", "etk.levels.fyi:8443/", 1),
                 etk(DIRECT_A).replace("https:", "", 1)):
        assert levels.canonical_posting(href) is None, href


def test_synthetic_postings_outside_the_html_must_have_bound_cards() -> None:
    html = digest(card(etk(DIRECT_A)))
    expected = [job("Data Engineer", "Acme Corp", "Austin, TX", "$150,000 - $180,000", A)]
    assert levels.parse_levels_email(text=f"Apply: {POSTING + B}\n", html=html, links=[]) == []        # text only
    assert levels.parse_levels_email(text="", html=html, links=[etk(POSTING + B)]) == []             # links only
    # Positive control: matching IDs (direct, wrapped, repeated) are harmless duplicate references.
    assert levels.parse_levels_email(text=f"Apply: {POSTING + A}\nApply: {DIRECT_A}\n", html=html,
                                     links=[etk(DIRECT_A), POSTING + A, "https://www.levels.fyi/"]) == expected


def test_synthetic_non_job_levels_messages_yield_nothing() -> None:
    sign_in = ("<html><body><p>Your Levels.fyi sign-in code is</p><p>000000</p>"
               '<a href="https://www.levels.fyi/login?token=SYNTHETIC">Sign in</a></body></html>')
    salary = ('<html><body><h1>Your salary report</h1><a href="https://www.levels.fyi/comp">View</a>'
              "<p>Company A</p><p>Remote</p><p>Remote</p><p>US</p><p>$150,000</p></body></html>")
    for html in (sign_in, salary):
        assert synthetic_parse(html) == []
        assert levels.parse_levels_email(text="Sign in: https://www.levels.fyi/login", html=html,
                                         links=["https://www.levels.fyi/login"]) == []


# ------------------------------------------------------------------ legacy Built In compatibility
BUILTIN_TEXT = """
Find top Jobs at Built In
Coinbase
Software Engineer, Data Platform Team
Remote
USA
$152,405-$179,300
Coinbase
Staff Analytics Engineer, Compliance Data
Remote
USA
$207,485-$244,100
Get More Recommendations
"""
BUILTIN_LINKS = ["https://builtin.com/job/software-engineer-data-platform-team/10571814",
                 "https://builtin.com/job/staff-analytics-engineer-compliance-data/10570366"]


def test_builtin_alert_in_the_levels_folder_keeps_builtin_behavior() -> None:
    expected = parse_builtin_email(text=BUILTIN_TEXT, html=None, links=BUILTIN_LINKS)
    assert len(expected) == 2 and expected[0]["source"] == "builtin"
    assert levels.parse_levels_email(text=BUILTIN_TEXT, html=None, links=BUILTIN_LINKS) == expected


def test_recognized_levels_message_never_falls_back_to_builtin() -> None:
    fake = [{"source": "builtin", "title": "should never appear"}]
    failing = digest(card(POSTING + A, title=None))
    with patch.object(levels, "parse_builtin_email", return_value=fake) as builtin:
        for html in (failing, authentic("authentic_levels_product_update_20261116")["html"]):
            assert levels.parse_levels_email(text=BUILTIN_TEXT, html=html, links=BUILTIN_LINKS) == []
        assert levels.parse_levels_email(text="", html=None, links=[POSTING + A]) == []
        builtin.assert_not_called()


# ------------------------------------------------------------------ ingestion (disposable database)
def message(subject: str, date: str, key: str, fixture: dict[str, str]) -> dict:
    return {"subject": subject, "date": date, "folder": "jobs/Levels", "email_message_id": f"<synthetic-{key}@test>",
            "text": fixture["text"], "html": fixture["html"], "links": []}


def test_ingestion_marks_digests_and_leaves_rejected_messages_unmarked() -> None:
    from src import database, ingest_all

    rejected = mutated("authentic_levels_digest_20261201", "2975jflyalwcr", 0,
                       lambda a: a.select_one(".truncatedTitle").decompose())
    messages = [
        message("Jobs digest", "Tue, 01 Dec 2026 19:21:13 +0000", "dec", authentic("authentic_levels_digest_20261201")),
        message("Jobs digest", "Tue, 10 Nov 2026 19:00:48 +0000", "nov", authentic("authentic_levels_digest_20261110")),
        message("Product", "Mon, 16 Nov 2026 18:52:23 +0000", "product",
                authentic("authentic_levels_product_update_20261116")),
        message("Jobs digest", "Wed, 02 Dec 2026 19:00:00 +0000", "unbindable", rejected),
    ]
    source = {"source_id": "levels", "source_name": "Levels", "mailbox_folder": "jobs/Levels"}
    with TemporaryDirectory() as directory:
        path = Path(directory) / "jobs.duckdb"
        with patch.object(database, "DATABASE_PATH", path), patch.object(database, "DATA_DIR", Path(directory)), \
                patch.dict(os.environ, {"JOB_INTELLIGENCE_DB_PATH": str(path),
                                        "JOB_INTELLIGENCE_FORBID_DEFAULT_DB": "1"}), \
                patch.object(ingest_all, "read_messages", return_value=messages):
            assert ingest_all.ingest_source(source) == (32, 0, 0)
            assert [database.is_email_processed("levels", m) for m in messages] == [True, True, False, False]
            with database.get_connection() as connection:
                rows = connection.execute(
                    "SELECT source, source_job_id, apply_url FROM raw_jobs ORDER BY source_job_id").fetchall()
            assert len(rows) == 32 and {r[0] for r in rows} == {"levels"}
            assert len({r[1] for r in rows}) == 32 and all(r[2] == POSTING + r[1] for r in rows)
            # A repeated run skips the two marked digests and re-reads the rejected messages (still eligible).
            assert ingest_all.ingest_source(source) == (0, 0, 2)
            assert [database.is_email_processed("levels", m) for m in messages] == [True, True, False, False]
            # Re-inserting the same digest's jobs for the same email is idempotent.
            assert database.insert_jobs(parse(authentic("authentic_levels_digest_20261201")), messages[0]) == (0, 15)


def main() -> None:
    tests = [value for name, value in globals().items() if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"Levels parser tests passed ({len(tests)} tests).")


if __name__ == "__main__":
    main()
