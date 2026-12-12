"""Additional JobRight card-boundary and posting URL checks."""

import pytest

from src.test_jobright_card_binding import (
    FIRST_ID,
    FIXTURES,
    FIRST_URL,
    SECOND_BINDING,
    SECOND_ID,
    SECOND_URL,
    THIRD_ID,
    THIRD_URL,
    bindings,
    card,
    good_second_card,
    parse_message,
)


def first_card(url=FIRST_URL, apply_url=None):
    return card(
        title="Analytics Engineer",
        company="Harbor Analytics",
        location="Remote",
        title_url=url,
        apply_url=apply_url or url,
    )


FIRST = ("jobright", FIRST_ID, "Analytics Engineer", "Harbor Analytics", "Remote", FIRST_URL)
LEGACY_CARD = """Redwood Systems, LLC
Technology · Private
Business Intelligence Developer
$100K/yr - $120K/yr
Denver, CO
2 days ago ·
APPLY NOW
"""


@pytest.mark.parametrize("host", ["fakejobright.ai", "jobright.ai.example.org"])
def test_lookalike_hosts_cannot_create_a_jobright_posting(host):
    url = f"https://{host}/jobs/info/{FIRST_ID}"
    assert bindings(parse_message(html=first_card(url) + good_second_card())) == [SECOND_BINDING]


@pytest.mark.parametrize("host", ["jobright.ai", "www.jobright.ai"])
def test_supported_hosts_keep_a_concrete_posting_identity(host):
    url = f"https://{host}/jobs/info/{FIRST_ID}/"
    assert bindings(parse_message(html=first_card(url))) == [(*FIRST[:-1], url)]


@pytest.mark.parametrize("path", ["/jobs/info/", "/jobs/info/not-a-posting", f"/jobs/info/{FIRST_ID}/details"])
def test_malformed_or_extended_path_cannot_create_a_posting(path):
    assert parse_message(html=first_card(f"https://jobright.ai{path}")) == []


def test_href_variants_preserve_one_native_id_and_the_selected_card_url():
    title_url = f"{FIRST_URL}?sample=title"
    apply_url = f"{FIRST_URL}?sample=apply"
    html = first_card(title_url, apply_url) + first_card(f"{FIRST_URL}?sample=repeat")
    assert bindings(parse_message(html=html)) == [(*FIRST[:-1], title_url)]


def test_conflicting_repeated_title_quarantines_the_id_without_affecting_other_cards():
    contradictory = card(
        title="Database Administrator",
        company="Harbor Analytics",
        location="Remote",
        title_url=FIRST_URL,
        apply_url=FIRST_URL,
    )
    assert bindings(parse_message(html=first_card() + contradictory + good_second_card())) == [SECOND_BINDING]


def test_rejected_html_card_cannot_be_resurrected_by_a_valid_text_segment():
    text = f"{SECOND_URL}\n{LEGACY_CARD}"
    html = card(
        title="Business Intelligence Developer",
        company="",
        location="Denver, CO",
        title_url=SECOND_URL,
        apply_url=SECOND_URL,
    )
    assert parse_message(text=text, html=html) == []


@pytest.mark.parametrize(
    "text",
    [
        f"{FIRST_URL}\n{SECOND_URL}\n{LEGACY_CARD}",
        f"{SECOND_URL}\n{LEGACY_CARD}\n{LEGACY_CARD.replace('Redwood Systems, LLC', 'Cedar Systems')}",
    ],
    ids=["extra-link", "missing-link"],
)
def test_ambiguous_legacy_segment_and_url_counts_are_declined(text):
    assert parse_message(text=text) == []


def test_incomplete_legacy_middle_segment_keeps_later_url_assignment():
    text = f"""{FIRST_URL}
{SECOND_URL}
{THIRD_URL}
Harbor Analytics
Big Data · Private
Analytics Engineer
Remote
APPLY NOW

APPLY NOW

{LEGACY_CARD}
"""
    assert bindings(parse_message(text=text)) == [
        FIRST,
        ("jobright", THIRD_ID, "Business Intelligence Developer", "Redwood Systems, LLC", "Denver, CO", THIRD_URL),
    ]


def test_legacy_preserves_salary_age_city_and_link():
    job, = parse_message(text=f"{SECOND_URL}\n{LEGACY_CARD}")
    assert bindings([job]) == [SECOND_BINDING]
    assert (job["salary_text"], job["posted_age_text"]) == ("$100K/yr - $120K/yr", "2 days ago ·")


def test_same_role_with_distinct_ids_stays_independent():
    html = first_card() + first_card(THIRD_URL)
    assert bindings(parse_message(html=html)) == [
        FIRST,
        ("jobright", THIRD_ID, "Analytics Engineer", "Harbor Analytics", "Remote", THIRD_URL),
    ]


def test_two_local_apply_links_with_url_variants_keep_one_row():
    html = first_card().replace(
        "</table>",
        f'<tr><td><a href="{FIRST_URL}?sample=alternate">APPLY NOW</a></td></tr></table>',
    )
    assert bindings(parse_message(html=html)) == [FIRST]


def test_invalid_middle_legacy_url_cannot_shift_the_last_card():
    text = f"""{FIRST_URL}
https://fakejobright.ai/jobs/info/{SECOND_ID}
{THIRD_URL}
Harbor Analytics
Big Data · Private
Analytics Engineer
Remote
APPLY NOW

{LEGACY_CARD}

{LEGACY_CARD.replace("Business Intelligence Developer", "Reporting Engineer")}
"""
    assert bindings(parse_message(text=text)) == [
        FIRST,
        ("jobright", THIRD_ID, "Reporting Engineer", "Redwood Systems, LLC", "Denver, CO", THIRD_URL),
    ]


def test_explicit_work_arrangement_and_city_remain_available_to_ingestion():
    html = first_card().replace("<td>Remote</td>", "<td>Seattle, WA</td></tr><tr><td>Hybrid</td>")
    job, = parse_message(html=html)
    assert job["location"] == "Seattle, WA (Hybrid)"
    assert job["work_arrangement"] == "Hybrid"


def test_authentic_digest_keeps_all_ten_card_bindings_and_explicit_pay():
    html = (FIXTURES / "p1a_email_replay/jobright_digest.html").read_text(encoding="utf-8")
    jobs = parse_message(html=html)
    rows = [
        ("Data Analyst III, MedEcon", "Centene Corporation", "Remote", None),
        ("Data Engineer, Senior", "VARITE INC", "Remote", "$65/hr - $68/hr"),
        ("Analytics Engineer", "Arkatechture", "Remote", "$90K/yr - $95K/yr"),
        ("Senior Operations Data Analyst Ops", "Paylocity", "Remote", "$80K/yr - $114K/yr"),
        ("Data Engineer I", "Mercury Insurance", "Remote", "$84K/yr - $162K/yr"),
        ("Senior Data Engineer", "Aquia", "Remote", "$125K/yr - $160K/yr"),
        ("Data Engineer", "Saviance", "Massachusetts State", None),
        ("Associate Data Engineer", "Optum", "Remote", "$60K/yr - $107K/yr"),
        ("Data Engineer", "Benzinga", "Remote", None),
        ("Business Analyst", "Microsoft", "Remote", "$48/hr - $54/hr"),
    ]
    assert [(j["title"], j["company_name"], j["location"], j["salary_text"]) for j in jobs] == rows
    assert [j["source_job_id"] for j in jobs] == [f"f00d{n:020x}" for n in range(1, 11)]
    assert all(j["apply_url"] == f'https://jobright.ai/jobs/info/{j["source_job_id"]}' for j in jobs)
    assert [j["work_arrangement"] for j in jobs] == [
        "Remote" if row[2] == "Remote" else None for row in rows
    ]
    # Other state-like text still fails this card's location check. The
    # surrounding cards retain their full records and source URLs.
    for invalid in ("", "Massachusetts Statewide", "California State"):
        assert parse_message(html=html.replace("Massachusetts State", invalid)) == jobs[:6] + jobs[7:]


@pytest.mark.parametrize(
    ("fixture", "rows"),
    [
        (
            "combined_badges",
            [
                ("100000000000000000000001", "Data Platform Engineer", "Alder & Flint, LLC",
                 "Westport, CT", "$145K/yr - $175K/yr", "17 minutes ago ·", None),
                ("100000000000000000000002", "ETL and BI Reporting Lead", "Fictional Coast Systems, Inc.",
                 "Remote", None, "38 minutes ago ·", "Remote"),
            ],
        ),
        (
            "split_badges",
            [
                ("200000000000000000000001", "GCP Data Engineer", "Alder & Flint, LLC",
                 "Irving, TX", "$80K/yr - $86K/yr", "39 minutes ago ·", None),
                ("200000000000000000000002", "Senior Data Engineer", "Fictional Coast Systems, Inc.",
                 "Chicago, IL", "$128K/yr - $152K/yr", "43 minutes ago ·", None),
            ],
        ),
    ],
)
def test_sanitized_authentic_jobright_card_fields(fixture, rows):
    html = (FIXTURES / f"jobright_authentic_{fixture}.html").read_text()
    jobs = parse_message(html=html)
    expected = [
        {"source": "jobright", "source_job_id": native_id, "title": title,
         "company_name": company, "location": location, "salary_text": salary,
         "posted_age_text": age, "work_arrangement": work_arrangement,
         "apply_url": f"https://jobright.ai/jobs/info/{native_id}", "description": None}
        for native_id, title, company, location, salary, age, work_arrangement in rows
    ]
    assert jobs == expected


@pytest.mark.parametrize(
    ("fixture", "native_id", "title", "location"),
    [
        ("combined_badges", "100000000000000000000002", "ETL and BI Reporting Lead", "Remote"),
        ("split_badges", "200000000000000000000002", "Senior Data Engineer", "Chicago, IL"),
    ],
)
def test_missing_company_in_authentic_card_keeps_only_its_valid_neighbor(fixture, native_id, title, location):
    original = (FIXTURES / f"jobright_authentic_{fixture}.html").read_text()
    company = "<p>Alder &amp; Flint, LLC</p>"
    assert original.count(company) == 1
    html = original.replace(company, "", 1)
    assert bindings(parse_message(html=html)) == [
        ("jobright", native_id, title, "Fictional Coast Systems, Inc.", location,
         f"https://jobright.ai/jobs/info/{native_id}"),
    ]


def test_missing_legacy_company_does_not_turn_industry_into_advertiser():
    text = f"""{FIRST_URL}
{SECOND_URL}

Big Data · Growth Stage
Analytics Engineer
Remote
APPLY NOW

{LEGACY_CARD}
"""
    assert bindings(parse_message(text=text)) == [SECOND_BINDING]


def test_industry_words_in_a_separate_legacy_company_field_are_preserved():
    text = f"{SECOND_URL}\n{LEGACY_CARD.replace('Redwood Systems, LLC', 'Big Data Consulting, LLC')}"
    assert bindings(parse_message(text=text)) == [
        (*SECOND_BINDING[:3], "Big Data Consulting, LLC", *SECOND_BINDING[4:]),
    ]


def test_incomplete_neighboring_tables_with_same_id_cannot_make_one_card():
    html = f"""
    <table role="presentation">
      <tr><td>
        <table role="presentation">
          <tr><td>
            <table role="presentation">
              <tr><td>North Harbor Data, LLC</td></tr>
              <tr><td><a href="{FIRST_URL}">APPLY NOW</a></td></tr>
            </table>
          </td></tr>
          <tr><td>
            <table role="presentation">
              <tr><td><a href="{FIRST_URL}">Analytics Engineer</a></td></tr>
              <tr><td>Seattle, WA</td></tr>
            </table>
          </td></tr>
        </table>
      </td></tr>
      <tr><td>{good_second_card()}</td></tr>
    </table>
    """
    assert bindings(parse_message(html=html)) == [SECOND_BINDING]


@pytest.mark.parametrize("arrangements", [("Remote", "On-site"), ("On-site", "Remote")])
def test_conflicting_arrangements_cannot_be_resolved_by_card_order(arrangements):
    location = f"</td></tr><tr><td>".join(("Seattle, WA", *arrangements))
    html = first_card().replace("<td>Remote</td>", f"<td>{location}</td>")
    assert bindings(parse_message(html=html + good_second_card())) == [SECOND_BINDING]


@pytest.mark.parametrize("arrangement", ["Remote", "Hybrid"])
def test_explicit_city_and_one_arrangement_are_compatible(arrangement):
    location = f"Seattle, WA</td></tr><tr><td>{arrangement}"
    html = first_card().replace("<td>Remote</td>", f"<td>{location}</td>")
    job, = parse_message(html=html)
    assert bindings([job]) == [(*FIRST[:4], f"Seattle, WA ({arrangement})", FIRST_URL)]
    assert job["work_arrangement"] == arrangement


def test_conflicting_cities_within_one_card_are_held_out():
    html = first_card().replace("<td>Remote</td>", "<td>Seattle, WA</td></tr><tr><td>Boston, MA</td>")
    assert bindings(parse_message(html=html + good_second_card())) == [SECOND_BINDING]
