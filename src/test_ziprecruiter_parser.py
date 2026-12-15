from email import message_from_bytes
from pathlib import Path
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from src.connectors.yahoo_imap import extract_email_content, extract_links
from src.database import create_job_fingerprint, create_record_key
from src.parsers.ziprecruiter import extract_digest_cards, parse_ziprecruiter_email
from src.repositories.recommendation_repository import association_source_identity


FIXTURE = Path(__file__).resolve().parents[1] / "tests/fixtures/authentic_email_replay/ziprecruiter.html"
SANITIZED_ZIPRECRUITER_HTML = """
<html>
  <body>
    <a href="https://www.ziprecruiter.com/jobs">Logo</a>
    <p>I recently found a Inventory Analyst job at Volt for you!</p>
    <a href="https://www.ziprecruiter.com/km/replay-posting-1?tsid=1">
      Inventory Analyst
    </a>
    <ul>
      <li>Volt</li>
      <li>San Diego, CA</li>
      <li>$39 / hr</li>
      <li>Full-Time</li>
      <li>Medical, Vision, Dental, Life, Retirement</li>
      <li>New</li>
    </ul>
    <a href="https://www.ziprecruiter.com/km/apply-redirect?safe=2">
      1-Click Apply
    </a>
    <a href="https://www.ziprecruiter.com/ekm/replay-detail">
      View Details
    </a>
    <a href="https://www.ziprecruiter.com/km/more-jobs?safe=3">
      View More Jobs
    </a>
    <a href="https://www.ziprecruiter.com/privacy">Privacy Policy</a>
    <a href="https://www.ziprecruiter.com/unsubscribe">Unsubscribe</a>
  </body>
</html>
"""


def test_single_recommendation_extraction() -> None:
    jobs = parse_ziprecruiter_email(
        html=SANITIZED_ZIPRECRUITER_HTML,
        text="",
        links=[],
    )

    assert len(jobs) == 1

    job = jobs[0]
    assert job["title"] == "Inventory Analyst"
    assert job["company_name"] == "Volt"
    assert job["location"] == "San Diego, CA"
    assert job["salary_text"] == "$39 / hr"
    assert job["posted_age_text"] == "New"
    assert job["source_job_id"] is None
    assert job["description"] is None
    assert job["apply_url"] == "https://www.ziprecruiter.com/km/replay-posting-1"


def test_fingerprint_fallback_is_stable() -> None:
    job = parse_ziprecruiter_email(
        html=SANITIZED_ZIPRECRUITER_HTML,
        text="",
        links=[],
    )[0]

    rotated_html = SANITIZED_ZIPRECRUITER_HTML.replace("?tsid=1", "?auth_token=fake&contact_id=2")
    rotated = parse_ziprecruiter_email(html=rotated_html)[0]
    assert create_job_fingerprint(job) == create_job_fingerprint(rotated)
    assert create_record_key(job, "same-message") == create_record_key(rotated, "same-message")
    assert create_record_key(job, "same-message") != create_record_key(rotated, "different-message")
    key = create_record_key(job, "same-message")
    new_token = parse_ziprecruiter_email(
        html=SANITIZED_ZIPRECRUITER_HTML.replace("replay-posting-1", "replay-posting-2")
    )[0]
    later_key = create_record_key(new_token, "different-message")
    assert create_job_fingerprint(job) == create_job_fingerprint(new_token)
    assert key != later_key
    assert association_source_identity("ziprecruiter", None, job["apply_url"], key) == f"ziprecruiter|record:{key}"
    assert association_source_identity("ziprecruiter", None, new_token["apply_url"], later_key) == (
        f"ziprecruiter|record:{later_key}"
    )


def test_malformed_candidate_fails_safely() -> None:
    jobs = parse_ziprecruiter_email(
        html="""
        <a href="https://www.ziprecruiter.com/km/title-redirect?safe=1">
          Inventory Analyst
        </a>
        <a href="https://www.ziprecruiter.com/km/apply-redirect?safe=2">
          1-Click Apply
        </a>
        """,
        text="",
        links=[],
    )

    assert jobs == []


def test_footer_links_are_excluded() -> None:
    job = parse_ziprecruiter_email(
        html=SANITIZED_ZIPRECRUITER_HTML,
        text="",
        links=[],
    )[0]

    assert "privacy" not in job["apply_url"]
    assert "unsubscribe" not in job["apply_url"]
    assert "more-jobs" not in job["apply_url"]


def test_legacy_fixture_chooses_title_instead_of_apply_when_available() -> None:
    fixture_path = Path("tests/fixtures/ziprecruiter_job_alert.eml")

    if not fixture_path.exists():
        return

    message = message_from_bytes(fixture_path.read_bytes())
    text, html = extract_email_content(message)
    jobs = parse_ziprecruiter_email(
        text=text,
        html=html,
        links=extract_links(html, text),
    )

    assert len(jobs) == 1
    job = jobs[0]
    soup = BeautifulSoup(html, "html.parser")
    title = next(a for a in soup.select("a[href]") if a.get_text(" ", strip=True) == job["title"])
    apply = next(a for a in soup.select("a[href]") if a.get_text(" ", strip=True).casefold() == "1-click apply")
    url = urlsplit(job["apply_url"])
    assert url.path == urlsplit(title["href"]).path
    assert url.path != urlsplit(apply["href"]).path
    assert not url.query


def test_current_digest_binds_all_card_fields_and_stores_only_title_paths() -> None:
    html = FIXTURE.read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")
    cards = extract_digest_cards(soup.select("div.no-inline--inset-card"))
    assert len(cards) == 26
    assert all(len(card["title_urls"]) == 1 for card in cards)
    assert sum(bool(card["action_urls"]) for card in cards) == 16
    assert sum(bool(card["detail_urls"]) for card in cards) == 10
    assert sum(card["salary_text"] is None for card in cards) == 5
    onsite = cards[1]
    assert onsite["title"] == "Senior Data & Analytics Engineer"
    assert onsite["company_name"] == "WD-40 Company"
    assert onsite["location"] == "San Diego, CA (On-site)"
    assert onsite["salary_text"] == "$115K - $145K/yr"
    assert "/ekm/" in onsite["title_urls"][0]
    assert "/ekm/" in onsite["detail_urls"][0]
    remote = cards[9]
    assert remote["company_name"] == "Platinum Resource Group"
    assert remote["location"] == "Newport Beach, CA (Remote)"
    assert remote["salary_text"] == "$90.07 - $95.07/hr"
    assert all("/km/" in url for url in remote["action_urls"])
    assert set(remote["title_urls"]).isdisjoint(remote["action_urls"])
    jobs = parse_ziprecruiter_email(html=html, links=extract_links(html, ""))
    assert len(jobs) == 26
    assert [j["apply_url"] for j in jobs] == [card["title_urls"][0] for card in cards]
    assert all(job["source_job_id"] is None for job in jobs)


def test_current_digest_accepts_campaign_v2_link_and_prefers_title_to_details() -> None:
    soup = BeautifulSoup(FIXTURE.read_text(encoding="utf-8"), "html.parser")
    tags = soup.select("div.no-inline--inset-card")
    urls = ["https://www.ziprecruiter.com/jobs/v2/replay-one",
            "https://www.ziprecruiter.com/jobs/v2/replay-two"]
    tags[1].select_one(".no-inline--job-title-link-a")["href"] = urls[0] + "?utm_source=alert&tsid=1"
    tags[1].select_one(".no-inline--button-a-white")["href"] = urls[1]
    jobs = parse_ziprecruiter_email(html=str(soup))
    assert len(jobs) == 26
    assert jobs[1]["company_name"] == "WD-40 Company" and jobs[1]["apply_url"] == urls[0]
    assert parse_ziprecruiter_email(html='<a href="' + urls[0] + '">View more jobs</a>') == []


def test_one_unsafe_or_malformed_card_is_skipped_without_discarding_the_others() -> None:
    html = FIXTURE.read_text(encoding="utf-8")
    baseline = parse_ziprecruiter_email(html=html)
    assert len(baseline) == 26
    for failure in ("same path as apply", "lookalike", "unsupported v2 query", "missing fields",
                    "missing location", "missing title", "orphaned card"):
        soup = BeautifulSoup(html, "html.parser")
        card = soup.select("div.no-inline--inset-card")[2]
        title = card.select_one(".no-inline--job-title-link-a")
        if failure == "same path as apply":
            card.select_one(".no-inline--button-a-white")["href"] = title["href"] + "?auth_token=fake"
        elif failure == "lookalike":
            title["href"] = "https://notziprecruiter.com/km/example"
        elif failure == "unsupported v2 query":
            title["href"] = "https://www.ziprecruiter.com/jobs/v2/example?apply=true"
        elif failure == "missing fields":
            card.select_one("p").decompose()
        elif failure == "missing location":
            # The authentic case: "Company" alone instead of "Company • City, ST".
            details = next(p for p in card.find_all("p") if " • " in p.get_text(" ", strip=True))
            details.string = details.get_text(" ", strip=True).split(" • ")[0]
        elif failure == "missing title":
            title.decompose()
        else:
            del card["class"]
        assert parse_ziprecruiter_email(html=str(soup)) == baseline[:2] + baseline[3:], failure


def test_a_link_shared_by_different_cards_identifies_neither() -> None:
    html = FIXTURE.read_text(encoding="utf-8")
    baseline = parse_ziprecruiter_email(html=html)
    soup = BeautifulSoup(html, "html.parser")
    titles = soup.select(".no-inline--job-title-link-a")
    titles[4]["href"] = titles[3]["href"]
    assert parse_ziprecruiter_email(html=str(soup)) == baseline[:3] + baseline[5:]
    # The same card shown twice under one link is one job.
    soup = BeautifulSoup(html, "html.parser")
    cards = soup.select("div.no-inline--inset-card")
    cards[-1].insert_after(BeautifulSoup(str(cards[0]), "html.parser"))
    assert parse_ziprecruiter_email(html=str(soup)) == baseline


def test_jobs_like_digest_cards_outside_inset_containers() -> None:
    # "Jobs like ..." digests use the same card markup without the inset class.
    soup = BeautifulSoup(FIXTURE.read_text(encoding="utf-8"), "html.parser")
    for card in soup.select("div.no-inline--inset-card"):
        card["class"] = [name for name in card["class"] if name != "no-inline--inset-card"]
        assert "no-inline--two-col-jc" in card["class"]
    assert parse_ziprecruiter_email(html=str(soup)) == parse_ziprecruiter_email(html=FIXTURE.read_text(encoding="utf-8"))
    # A title link outside every card container identifies no card.
    stray = soup.new_tag("a", href="https://www.ziprecruiter.com/ekm/stray-title", **{"class": "no-inline--job-title-link-a"})
    stray.string = "Stray Data Engineer"
    soup.body.insert(0, stray)
    assert len(parse_ziprecruiter_email(html=str(soup))) == 26


SINGLE_CARD_HTML = """
<html><body>
<p>Hi Example,</p>
<p>Here's a NEW job at Workada. I wanted to get it in front of you before the competition.</p>
<div class="block rounded-xl">
  <a href="https://www.ziprecruiter.com/ekm/example-title">Data Analyst (Tableau &amp; Power BI)</a>
  <p>Workada</p>
  <p>San Diego, CA • On-site +1</p>
  <p>$70K - $90K/yr</p>
  <p>Full-time</p>
  <p>New</p>
  <a class="no-inline--button-a-primary" href="https://www.ziprecruiter.com/km/example-apply">1-Click Apply</a>
  <a class="no-inline--button-a-white" href="https://www.ziprecruiter.com/ekm/example-details">View Details</a>
</div>
<a href="https://www.ziprecruiter.com/km/example-more">View More Jobs</a>
<p class="no-inline--footer"><a href="https://www.ziprecruiter.com/ekm/example-privacy">Privacy Policy</a> |
<a href="https://www.ziprecruiter.com/ekm/example-unsubscribe">Unsubscribe</a></p>
</body></html>
"""


def test_single_job_card_without_intro_sentence() -> None:
    assert parse_ziprecruiter_email(html=SINGLE_CARD_HTML) == [{
        "source": "ziprecruiter",
        "source_job_id": None,
        "title": "Data Analyst (Tableau & Power BI)",
        "company_name": "Workada",
        "location": "San Diego, CA (On-site +1)",
        "salary_text": "$70K - $90K/yr",
        "description": None,
        "apply_url": "https://www.ziprecruiter.com/ekm/example-title",
        "posted_age_text": "New",
    }]
    plain = parse_ziprecruiter_email(html=SINGLE_CARD_HTML.replace("San Diego, CA • On-site +1", "San Diego, CA"))
    assert [job["location"] for job in plain] == ["San Diego, CA"]
    cases = {
        # The location requirement is kept: company and buttons only.
        "no location": SINGLE_CARD_HTML.replace("<p>San Diego, CA • On-site +1</p>", ""),
        "remote without a place": SINGLE_CARD_HTML.replace("San Diego, CA • On-site +1", "Remote"),
        # The title link is also the 1-Click Apply link.
        "title is the apply link": SINGLE_CARD_HTML.replace("km/example-apply", "ekm/example-title"),
        "two different cards": SINGLE_CARD_HTML.replace("</div>", "</div>" + SINGLE_CARD_HTML.split("<body>")[1].split(
            "</div>")[0].split('<div class="block rounded-xl">')[1].replace("Data Analyst", "Data Engineer").replace(
            "example-title", "example-title-2") + "</div>", 1),
        "one title, two links": SINGLE_CARD_HTML.replace("</div>", '<a href="https://www.ziprecruiter.com/ekm/other">'
                                                          "Data Analyst (Tableau &amp; Power BI)</a></div>", 1),
        "lookalike host": SINGLE_CARD_HTML.replace("https://www.ziprecruiter.com/ekm/example-title",
                                                   "https://www.ziprecruiter.com.example/ekm/example-title"),
    }
    for label, html in cases.items():
        assert html != SINGLE_CARD_HTML, label
        assert parse_ziprecruiter_email(html=html) == [], label


def main() -> None:
    test_single_recommendation_extraction()
    test_fingerprint_fallback_is_stable()
    test_malformed_candidate_fails_safely()
    test_footer_links_are_excluded()
    test_legacy_fixture_chooses_title_instead_of_apply_when_available()
    test_current_digest_binds_all_card_fields_and_stores_only_title_paths()
    test_current_digest_accepts_campaign_v2_link_and_prefers_title_to_details()
    test_one_unsafe_or_malformed_card_is_skipped_without_discarding_the_others()
    test_a_link_shared_by_different_cards_identifies_neither()
    test_jobs_like_digest_cards_outside_inset_containers()
    test_single_job_card_without_intro_sentence()
    print("ZipRecruiter parser tests passed.")


if __name__ == "__main__":
    main()
