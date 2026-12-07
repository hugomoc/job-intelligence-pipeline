"""Dice job-alert parser tests (Intake-2c-1).

Authentic sanitized fixtures: tests/fixtures/dice/README.md. Inputs are passed through the
production connector functions (extract_email_content, extract_links), exactly as ingestion
would. Every other input is labelled AUTHENTIC-DERIVED (an in-memory mutation of an authentic
fixture) or SYNTHETIC; synthetic markup copies only the evidenced structure.
"""

import copy
import socket
from email import message_from_bytes
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from unittest.mock import patch

from bs4 import BeautifulSoup

from src.connectors.yahoo_imap import extract_email_content, extract_links
from src.parsers import dice

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "dice"
DETAIL = "https://www.dice.com/job-detail/"
SYNTHETIC_ID = "0f1e2d3c-4b5a-4978-8796-a5b4c3d2e1f0"        # SYNTHETIC posting ID (not real)
SYNTHETIC_ID_2 = "1a2b3c4d-5e6f-4a7b-8c9d-0e1f2a3b4c5d"      # SYNTHETIC posting ID (not real)

# Posting IDs exactly as they appear on each card's job-detail line in the authentic plain text.
DECEMBER_4_IDS = [
    "dca3f6fd-f7f2-4187-8d13-37cb44b7fb96",
    "932146db-c70f-4011-a8da-6d34b9a90ef1",
    "361b6521-cd9a-4583-8f02-f7ad59f973b9",
    "25d76a8d-66a8-45d5-a7c0-042f9376b33e",
    "878419d7-72ec-4714-a840-9d2cb8468eff",
]
NOVEMBER_30_IDS = [
    "1109cd9a-03ed-4e27-a1db-04c9afee0477",
    "2456c8f0-3a68-47da-9821-41b2aa5cc7f0",
    "0ae92594-3eed-426c-add9-5ab2454fc80a",
    "ba84f2d5-6891-4deb-95a9-901e38b7ccb8",
    "5b7f15e4-68e1-445c-bb2c-4cec2e7d54ec",
]


def job(title, company, location, posted, posting_id):
    return {
        "source": "dice",
        "source_job_id": posting_id,
        "title": title,
        "company_name": company,
        "location": location,
        "salary_text": None,
        "description": None,
        "apply_url": DETAIL + posting_id,
        "posted_age_text": posted,
    }


DECEMBER_4 = [
    job("Senior MEDHOST Reporting & Analytics Consultant", "Pyramid Consulting, Inc.", "Remote",
        "Posted: 12-03-2026", DECEMBER_4_IDS[0]),
    job("Azure Data Architecture", "Thinking Minds Inc.", "Florida, USA", "Posted: 12-03-2026", DECEMBER_4_IDS[1]),
    job("Analytics Engineering", "Thinking Minds Inc.", "Wisconsin, USA", "Posted: 12-03-2026", DECEMBER_4_IDS[2]),
    job("Staff Data & Analytics Engineer", "Yoh - A Day & Zimmerman Company", "San Diego, California, USA",
        "Posted: 12-03-2026", DECEMBER_4_IDS[3]),
    job("Data Quality & Analytics Engineer", "Protos IT", "Remote", "Posted: 12-03-2026", DECEMBER_4_IDS[4]),
]
NOVEMBER_30 = [
    job("Knowledge Graph / Neo4j - Agentic AI Architect", "United IT Solutions",
        "Remote or Cambridge, Massachusetts, USA", "Posted: 11-29-2026", NOVEMBER_30_IDS[0]),
    job("Associate Engineer-Electrical, Black & Veatch Corporation, Chicago, IL", "Black & Veatch",
        "Chicago, Illinois, USA", "Posted: 11-29-2026", NOVEMBER_30_IDS[1]),
    # The advertised company is Jobot (a recruiter); its hiring clients are not inferred.
    job("Principal Systems Engineer", "Jobot", "Gaithersburg, Maryland, USA", "Posted: 11-29-2026",
        NOVEMBER_30_IDS[2]),
    job("Bilingual (Mandarin) Senior Data Engineer", "Jobot", "Montebello, California, USA", "Posted: 11-29-2026",
        NOVEMBER_30_IDS[3]),
    # The title wraps across two plain-text lines in the authentic email.
    job("Senior Registered Engineer Instrument and Control, Black & Veatch Corporation, Rancho Cordova, CA",
        "Black & Veatch", "Rancho Cordova, California, USA", "Posted: 11-29-2026", NOVEMBER_30_IDS[4]),
]
STEMS = {"authentic_dice_digest_20261204": DECEMBER_4, "authentic_dice_digest_20261130": NOVEMBER_30}


def authentic(stem: str) -> dict[str, str]:
    return {"text": (FIXTURES / f"{stem}.txt").read_text(encoding="utf-8"),
            "html": (FIXTURES / f"{stem}.html").read_text(encoding="utf-8")}


def via_connector(text: str | None, html: str | None) -> dict:
    """The parser inputs ingestion would build from a multipart/alternative message."""
    message = MIMEMultipart("alternative")
    if text is not None:
        message.attach(MIMEText(text, "plain", "utf-8"))
    if html is not None:
        message.attach(MIMEText(html, "html", "utf-8"))
    plain, markup = extract_email_content(message_from_bytes(message.as_bytes()))
    return {"text": plain, "html": markup or None, "links": extract_links(markup, plain)}


def parse(text: str | None, html: str | None, extra_links: list[str] | None = None) -> list[dict]:
    inputs = via_connector(text, html)
    inputs["links"] += extra_links or []
    return dice.parse_dice_email(**inputs)


# ------------------------------------------------------------------ authentic-derived mutation helpers
def card_tables(soup) -> list:
    """Card tables of the authentic layout: the nearest table of each 'Posted:' line (test helper)."""
    return [node.find_parent("table") for node in soup.find_all(string=lambda s: s.strip().startswith("Posted:"))]


def mutate_html(html: str, edit) -> str:
    soup = BeautifulSoup(html, "html.parser")
    edit(soup, card_tables(soup))
    return str(soup)


def text_blocks(text: str) -> tuple[list[str], list[tuple[int, int]]]:
    """(lines, [(company-link line, Posted line)] per card) of the authentic plain text (test helper)."""
    lines = text.split("\n")
    blocks = []
    for index, line in enumerate(lines):
        if line.startswith("<" + DETAIL):
            start = max(i for i in range(index) if "dice.com/company/" in lines[i])
            end = min(i for i in range(index, len(lines)) if lines[i].startswith("Posted:"))
            blocks.append((start, end))
    return lines, blocks


def replace_line(text: str, old: str, new: str) -> str:
    lines = text.split("\n")
    assert lines.count(old) >= 1, old
    lines[lines.index(old)] = new
    return "\n".join(lines)


def set_anchor_text(soup, old: str, new: str) -> None:
    anchor = soup.find("a", string=lambda s: s is not None and s.strip() == old)
    anchor.string = new


# ------------------------------------------------------------------ authentic extraction
def test_authentic_digests_plain_text_first_exact_fields():
    for stem, expected in STEMS.items():
        assert parse(**authentic(stem)) == expected, stem


def test_authentic_direct_posting_urls_preferred_over_trackers():
    for stem, expected in STEMS.items():
        jobs = parse(**authentic(stem))
        assert [j["apply_url"] for j in jobs] == [DETAIL + j["source_job_id"] for j in expected]
        assert all("elinks" not in j["apply_url"] and "?" not in j["apply_url"] for j in jobs)
        assert len({j["source_job_id"] for j in jobs}) == 5
    assert not set(DECEMBER_4_IDS) & set(NOVEMBER_30_IDS)


def test_authentic_html_alternative_agrees_with_plain_text():
    for stem in STEMS:
        fixture = via_connector(**authentic(stem))
        text_cards = dice.plain_text_cards(fixture["text"])
        html_cards = dice.html_cards(fixture["html"])
        assert len(text_cards) == len(html_cards) == 5
        assert sorted(c.fields for c in text_cards) == sorted(c.fields for c in html_cards)
        # HTML cards carry exactly one card-local tracker (the title link) and no native IDs.
        assert all(len(c.links) == 1 and c.primary_link in c.links for c in html_cards)
        assert len({c.primary_link for c in html_cards}) == 5


def test_authentic_inputs_parse_identically_with_and_without_the_connector():
    for stem, expected in STEMS.items():
        fixture = authentic(stem)
        assert dice.parse_dice_email(text=fixture["text"], html=fixture["html"], links=[]) == expected


def test_plain_text_alone_parses_when_no_html_alternative_exists():
    for stem, expected in STEMS.items():
        assert parse(authentic(stem)["text"], None) == expected


# ------------------------------------------------------------------ cross-alternative consistency
def test_different_card_order_between_alternatives_is_accepted():
    # AUTHENTIC-DERIVED: the first HTML card moved after the last one; output keeps plain-text order.
    fixture = authentic("authentic_dice_digest_20261204")

    def move_first_last(soup, tables):
        moved = copy.copy(tables[0])
        tables[-1].insert_after(moved)
        tables[0].decompose()
    html = mutate_html(fixture["html"], move_first_last)
    assert parse(fixture["text"], html) == DECEMBER_4


def test_missing_or_additional_card_in_either_alternative_rejects_the_email():
    fixture = authentic("authentic_dice_digest_20261130")
    lines, blocks = text_blocks(fixture["text"])
    start, end = blocks[1]
    cases = {
        "card removed from HTML": (fixture["text"], mutate_html(fixture["html"], lambda s, t: t[1].decompose())),
        "card removed from plain text": ("\n".join(lines[:start] + lines[end + 1:]), fixture["html"]),
        "card duplicated in HTML only": (fixture["text"], mutate_html(
            fixture["html"], lambda s, t: t[2].insert_after(copy.copy(t[2])))),
        "SYNTHETIC extra plain-text card": ("\n".join(lines[:end + 1] + [""] + [
            line.replace(NOVEMBER_30_IDS[1], SYNTHETIC_ID) for line in lines[start:end + 1]] + lines[end + 1:]),
            fixture["html"]),
    }
    for name, (text, html) in cases.items():
        assert parse(text, html) == [], name


def test_contradictory_comparable_fields_reject_the_email():
    fixture = authentic("authentic_dice_digest_20261204")
    cases = {
        "HTML company changed": (fixture["text"], fixture["html"].replace(
            "<strong>Protos IT</strong>", "<strong>Protos ITS</strong>", 1)),
        "plain-text location changed": (replace_line(fixture["text"], "Wisconsin, USA", "Wisconsin"), fixture["html"]),
        "HTML posted date changed": (fixture["text"], mutate_html(
            fixture["html"], lambda s, t: t[0].find(string=lambda x: x.strip().startswith("Posted:")).replace_with(
                "Posted: 12-02-2026"))),
        "HTML title changed": (fixture["text"], mutate_html(
            fixture["html"], lambda s, t: set_anchor_text(s, "Azure Data Architecture", "Azure Data Architect"))),
    }
    for name, (text, html) in cases.items():
        assert parse(text, html) == [], name


def test_identical_field_tuples_with_distinct_native_ids_stay_separate():
    # AUTHENTIC-DERIVED: card 3 repeated in both alternatives, the copy carrying a SYNTHETIC posting ID.
    fixture = authentic("authentic_dice_digest_20261130")
    lines, blocks = text_blocks(fixture["text"])
    start, end = blocks[2]
    copy_block = [line.replace(NOVEMBER_30_IDS[2], SYNTHETIC_ID) for line in lines[start:end + 1]]
    text = "\n".join(lines[:end + 1] + [""] + copy_block + lines[end + 1:])
    html = mutate_html(fixture["html"], lambda s, t: t[2].insert_after(copy.copy(t[2])))
    jobs = parse(text, html)
    assert jobs == NOVEMBER_30[:3] + [dict(NOVEMBER_30[2], source_job_id=SYNTHETIC_ID,
                                           apply_url=DETAIL + SYNTHETIC_ID)] + NOVEMBER_30[3:]


def test_multiset_comparison_detects_duplicate_count_mismatch():
    # AUTHENTIC-DERIVED: plain text repeats card 3 (new SYNTHETIC ID) but the HTML holds it once, and
    # the HTML repeats card 3 twice while the plain text holds two copies (3 vs 2).
    fixture = authentic("authentic_dice_digest_20261130")
    lines, blocks = text_blocks(fixture["text"])
    start, end = blocks[2]
    copy_block = [line.replace(NOVEMBER_30_IDS[2], SYNTHETIC_ID) for line in lines[start:end + 1]]
    text_two = "\n".join(lines[:end + 1] + [""] + copy_block + lines[end + 1:])
    assert parse(text_two, fixture["html"]) == []

    def three_copies(soup, tables):
        tables[2].insert_after(copy.copy(tables[2]))
        tables[2].insert_after(copy.copy(tables[2]))
    assert parse(text_two, mutate_html(fixture["html"], three_copies)) == []


def test_html_present_but_unrecognized_rejects_recognized_plain_text():
    fixture = authentic("authentic_dice_digest_20261204")
    assert parse(fixture["text"], "<html><body><p>SYNTHETIC newsletter</p></body></html>") == []


# ------------------------------------------------------------------ posting identity
def test_malformed_or_contradictory_posting_identity_rejects_the_email():
    fixture = authentic("authentic_dice_digest_20261204")
    first = f"<{DETAIL}{DECEMBER_4_IDS[0]}>"
    bad_lines = {
        "uppercase ID": f"<{DETAIL}{DECEMBER_4_IDS[0].upper()}>",
        "short ID": f"<{DETAIL}{DECEMBER_4_IDS[0][:-1]}>",
        "lookalike host": f"<https://www.dice.com.evil.test/job-detail/{DECEMBER_4_IDS[0]}>",
        "plain http": f"<http://www.dice.com/job-detail/{DECEMBER_4_IDS[0]}>",
        "credentials": f"<https://user:pw@www.dice.com/job-detail/{DECEMBER_4_IDS[0]}>",
        "port": f"<https://www.dice.com:8443/job-detail/{DECEMBER_4_IDS[0]}>",
        "unsupported path": f"<https://www.dice.com/jobs/detail/{DECEMBER_4_IDS[0]}>",
        "two URLs on one line": f"<{DETAIL}{DECEMBER_4_IDS[0]}> <{DETAIL}{SYNTHETIC_ID}>",
        "same ID as another card": f"<{DETAIL}{DECEMBER_4_IDS[1]}>",
    }
    for name, line in bad_lines.items():
        assert parse(replace_line(fixture["text"], first, line), fixture["html"]) == [], name
    # Supplied links: an extra or malformed posting reference not bound to a plain-text card.
    assert parse(fixture["text"], fixture["html"], extra_links=[DETAIL + SYNTHETIC_ID]) == []
    assert parse(fixture["text"], fixture["html"], extra_links=[DETAIL + "not-a-posting-id"]) == []
    # A matching supplied link (with tracking query) is harmless.
    assert parse(fixture["text"], fixture["html"],
                 extra_links=[DETAIL + DECEMBER_4_IDS[2] + "?utm_source=alert"]) == DECEMBER_4


def test_tracking_query_on_the_direct_url_is_removed():
    fixture = authentic("authentic_dice_digest_20261204")
    first = f"<{DETAIL}{DECEMBER_4_IDS[0]}>"
    text = replace_line(fixture["text"], first, f"<{DETAIL}{DECEMBER_4_IDS[0]}?utm_source=jobalert&rid=SYNTHETIC>")
    assert parse(text, fixture["html"]) == DECEMBER_4


def test_repeated_native_id_with_identical_cards_yields_one_job():
    # AUTHENTIC-DERIVED: card 2 repeated (same ID) in both alternatives -> one job; conflicting copy -> [].
    fixture = authentic("authentic_dice_digest_20261204")
    lines, blocks = text_blocks(fixture["text"])
    start, end = blocks[1]
    text = "\n".join(lines[:end + 1] + [""] + lines[start:end + 1] + lines[end + 1:])
    html = mutate_html(fixture["html"], lambda s, t: t[1].insert_after(copy.copy(t[1])))
    assert parse(text, html) == DECEMBER_4
    conflicting = "\n".join(lines[:end + 1] + [""] + [l.replace("Florida, USA", "Georgia, USA")
                                                       for l in lines[start:end + 1]] + lines[end + 1:])
    html_conflicting = mutate_html(fixture["html"], lambda s, t: t[1].insert_after(BeautifulSoup(
        str(t[1]).replace("Florida, USA", "Georgia, USA"), "html.parser")))
    assert parse(conflicting, html_conflicting) == []


def test_no_positional_assignment_of_posting_ids():
    fixture = authentic("authentic_dice_digest_20261204")
    lines, blocks = text_blocks(fixture["text"])
    # The second card's posting line removed: its ID is never borrowed from a neighbour or by position.
    detail_line = next(i for i in range(*blocks[1]) if lines[i].startswith("<" + DETAIL))
    assert parse("\n".join(lines[:detail_line] + lines[detail_line + 1:]), fixture["html"]) == []
    # All posting lines moved below the cards: never assigned by order.
    details = [l for l in lines if l.startswith("<" + DETAIL)]
    moved = [l for l in lines if not l.startswith("<" + DETAIL)] + details
    assert parse("\n".join(moved), fixture["html"]) == []


def test_no_field_borrowing_across_plain_text_card_boundaries():
    fixture = authentic("authentic_dice_digest_20261204")
    # Location (then company) line removed from card 3: the card is malformed and is never completed
    # from card 2 or 4.
    assert parse(replace_line(fixture["text"], "Wisconsin, USA", ""), fixture["html"]) == []
    lines, blocks = text_blocks(fixture["text"])
    third_company = next(i for i in range(*blocks[2]) if lines[i] == "Thinking Minds Inc.")
    assert parse("\n".join(lines[:third_company] + lines[third_company + 1:]), fixture["html"]) == []
    # Stray text between two cards, or a second posted date inside a card, rejects the email.
    gap = blocks[1][1] + 1
    assert parse("\n".join(lines[:gap] + ["SYNTHETIC stray line"] + lines[gap:]), fixture["html"]) == []
    assert parse("\n".join(lines[:gap] + ["Posted: 12-03-2026"] + lines[gap:]), fixture["html"]) == []


def test_card_markers_outside_cards_reject_the_email():
    # AUTHENTIC-DERIVED + SYNTHETIC lines appended to the footer of the plain text: an extra company
    # link, an extra posted date or a malformed posting reference cannot be accounted for.
    fixture = authentic("authentic_dice_digest_20261204")
    for name, line in {"company link": "<https://www.dice.com/company/synthetic1>",
                       "posted date": "Posted: 12-03-2026",
                       "malformed posting reference": "<https://www.dice.com/job-detail/SYNTHETIC>"}.items():
        assert parse(fixture["text"] + "\n" + line + "\n", fixture["html"]) == [], name
        assert parse(line + "\n" + fixture["text"], fixture["html"]) == [], name
        # The plain text alone is checked, without relying on the supplied links.
        assert dice.parse_dice_email(text=fixture["text"] + "\n" + line + "\n", html=fixture["html"],
                                     links=[]) == [], name


def test_plain_text_field_lines_must_be_plain_text():
    # AUTHENTIC-DERIVED: a URL line where the location belongs (text only, so no HTML check applies).
    fixture = authentic("authentic_dice_digest_20261204")
    assert parse(replace_line(fixture["text"], "Wisconsin, USA", "<https://www.dice.com/jobs>"), None) == []


def test_wrapped_title_lines_are_joined_within_the_card():
    # AUTHENTIC-DERIVED: the authentic two-line title re-wrapped over four lines (text only).
    fixture = authentic("authentic_dice_digest_20261130")
    wrapped = fixture["text"].replace("Senior Registered Engineer Instrument and Control, Black & Veatch Corporation,",
                                      "Senior Registered Engineer\nInstrument and Control,\nBlack & Veatch Corporation,")
    assert wrapped != fixture["text"] and parse(wrapped, None) == NOVEMBER_30


def test_direct_posting_link_in_html_is_not_part_of_the_evidenced_layout():
    # SYNTHETIC direct posting link added to the HTML; links are not supplied, so only the HTML shows it.
    fixture = authentic("authentic_dice_digest_20261204")
    html = after_footer_link(fixture["html"], f"<a href=\"{DETAIL}{SYNTHETIC_ID}\">Featured</a>")
    assert dice.parse_dice_email(text=fixture["text"], html=fixture["html"], links=[]) == DECEMBER_4
    assert dice.parse_dice_email(text=fixture["text"], html=html, links=[]) == []


def test_nested_html_card_rejects_the_email():
    # AUTHENTIC-DERIVED, multipart: a copy of card 2 nested inside card 4's table.
    fixture = authentic("authentic_dice_digest_20261204")
    assert parse(fixture["text"], mutate_html(fixture["html"], lambda s, t: t[3].find("td").append(copy.copy(t[1])))) == []


def test_missing_company_in_the_plain_text_layout_is_not_guessed():
    # SYNTHETIC (no authentic card lacks a company): one field line between the posting URL and the
    # posted date cannot be identified as company or location from plain text, so the email is rejected.
    fixture = authentic("authentic_dice_digest_20261204")
    assert parse(replace_line(fixture["text"], "Protos IT", ""), None) == []


# ------------------------------------------------------------------ HTML: unsupported alone, consistency check only
def html_only(stem: str) -> str:
    return authentic(stem)["html"]


FOOTER_LINK = "View All Jobs</strong></span></a>"     # the authentic "View All Jobs" tracker link


def after_footer_link(html: str, markup: str) -> str:
    """AUTHENTIC-DERIVED: SYNTHETIC markup inserted right after the "View All Jobs" link (outside all cards)."""
    assert html.count(FOOTER_LINK) == 1
    return html.replace(FOOTER_LINK, FOOTER_LINK + markup)


def card_trackers(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    return [table.find("a", href=lambda h: h and "/a/sc/" in h)["href"] for table in card_tables(soup)]


def with_repeated_card(stem: str, index: int, posting_id: str, html_edit=None) -> tuple[str, str]:
    """AUTHENTIC-DERIVED: card `index` repeated in BOTH alternatives right after itself. The plain-text copy
    carries `posting_id`; the HTML copy is the same card, optionally rewritten by `html_edit`."""
    fixture = authentic(stem)
    lines, blocks = text_blocks(fixture["text"])
    start, end = blocks[index]
    original_id = (DECEMBER_4_IDS if stem.endswith("1204") else NOVEMBER_30_IDS)[index]
    copy_block = [line.replace(original_id, posting_id) for line in lines[start:end + 1]]
    text = "\n".join(lines[:end + 1] + [""] + copy_block + lines[end + 1:])

    def edit(soup, tables):
        markup = str(tables[index])
        tables[index].insert_after(BeautifulSoup(html_edit(markup) if html_edit else markup, "html.parser"))
    return text, mutate_html(fixture["html"], edit)


def test_html_only_messages_are_unsupported():
    # Replaces the HTML-only tracker fallback test: the supported contract emits jobs only from
    # plain-text card blocks, so authentic HTML without them yields nothing.
    for stem in STEMS:
        html = html_only(stem)
        derived = via_connector(None, html)
        assert "Posted:" in derived["text"] and DETAIL not in derived["text"]   # connector text from the HTML
        assert dice.parse_dice_email(**derived) == []
        assert dice.parse_dice_email(text="", html=html, links=[]) == []


def test_unrelated_or_unrecognized_plain_text_never_falls_back_to_html():
    # Replaces the HTML fallback identity test (review finding 4 and related inputs).
    fixture = authentic("authentic_dice_digest_20261204")
    assert parse("SYNTHETIC unrelated plain text.\nNothing here is a Dice card.\n", fixture["html"]) == []
    no_details = "\n".join(l for l in fixture["text"].split("\n") if not l.startswith("<" + DETAIL))
    assert parse(no_details, fixture["html"]) == []
    assert parse(None, fixture["html"], extra_links=[DETAIL + SYNTHETIC_ID]) == []


def test_review_findings_are_rejected():
    fixture = authentic("authentic_dice_digest_20261204")
    trackers = card_trackers(fixture["html"])
    # 1. HTML only, one card's Posted: line removed (previously 4 tracker jobs).
    missing_posted = mutate_html(fixture["html"], lambda s, t: t[2].find(
        string=lambda x: x.strip().startswith("Posted:")).replace_with(""))
    assert parse(None, missing_posted) == []
    # 2. Multipart, two contradictory HTML cards sharing one tracker (previously 5 jobs).
    assert parse(fixture["text"], fixture["html"].replace(trackers[2], trackers[1], 1)) == []
    # 3. Multipart, an outside link repeating card 1's title with card 2's tracker (previously 5 jobs).
    assert parse(fixture["text"], after_footer_link(
        fixture["html"], f"<a href=\"{trackers[1]}\">Senior MEDHOST Reporting &amp; Analytics Consultant</a>")) == []
    # 4. Unrelated nonempty plain text alongside valid HTML (previously 5 tracker jobs).
    assert parse("SYNTHETIC unrelated plain text.\n", fixture["html"]) == []


def test_apply_button_in_an_html_card_keeps_the_direct_posting_url():
    # AUTHENTIC-DERIVED + SYNTHETIC tracker, multipart: an Apply button with a DIFFERENT token placed before
    # and after the title link inside card 2 is part of the same card; jobs still use direct posting URLs.
    fixture = authentic("authentic_dice_digest_20261204")
    trackers = card_trackers(fixture["html"])

    def add(before: bool):
        def edit(soup, tables):
            anchor = soup.new_tag("a", href="https://elinks.dice.com/a/sc/SYNTHETIC-APPLY-1")
            anchor.string = "Apply Now"
            title = tables[1].find("a", href=trackers[1])
            title.insert_before(anchor) if before else tables[1].append(anchor)
        return edit
    for before in (True, False):
        assert parse(fixture["text"], mutate_html(fixture["html"], add(before))) == DECEMBER_4


def test_two_title_links_in_one_html_card_reject_the_email():
    fixture = authentic("authentic_dice_digest_20261204")

    def edit(soup, tables):
        anchor = soup.new_tag("a", href="https://elinks.dice.com/a/sc/SYNTHETIC-OTHER-1")
        anchor.string = "Another Role"
        tables[1].append(anchor)
    assert parse(fixture["text"], mutate_html(fixture["html"], edit)) == []


def test_repeated_html_trackers_are_checked_without_merging_occurrences():
    stem = "authentic_dice_digest_20261204"
    trackers = card_trackers(html_only(stem))
    repeated = dict(DECEMBER_4[1], source_job_id=SYNTHETIC_ID, apply_url=DETAIL + SYNTHETIC_ID)
    # Agreeing repeated HTML card (same tracker) with a distinct native ID in the plain text: both kept.
    assert parse(*with_repeated_card(stem, 1, SYNTHETIC_ID)) == DECEMBER_4[:2] + [repeated] + DECEMBER_4[2:]
    # Same fields, different tracker: also kept as separate observations.
    text, html = with_repeated_card(stem, 1, SYNTHETIC_ID, lambda m: m.replace(trackers[1], trackers[1] + "-SYNTHETIC"))
    assert parse(text, html) == DECEMBER_4[:2] + [repeated] + DECEMBER_4[2:]
    # A shared tracker with contradictory fields rejects the email even though the multisets agree.
    text, html = with_repeated_card(stem, 1, SYNTHETIC_ID, lambda m: m.replace("Florida, USA", "Georgia, USA"))
    text = text.split("\n")
    copy_location = len(text) - 1 - text[::-1].index("Florida, USA")
    text[copy_location] = "Georgia, USA"
    assert parse("\n".join(text), html) == []
    assert dice.html_cards(html) is None


def test_html_card_missing_company_or_location_disagrees_with_plain_text():
    # Replaces the HTML-only "unknown company/location" test: HTML is a consistency check only, so a card
    # whose HTML lacks a field the plain text shows makes the alternatives disagree.
    fixture = authentic("authentic_dice_digest_20261204")
    no_company = mutate_html(fixture["html"], lambda s, t: t[2].find("strong").decompose())
    no_location = mutate_html(fixture["html"], lambda s, t: t[2].find(string="Wisconsin, USA").replace_with(""))
    assert [c.company for c in dice.html_cards(no_company)][2] == ""
    assert [c.location for c in dice.html_cards(no_location)][2] is None
    assert parse(fixture["text"], no_company) == [] and parse(fixture["text"], no_location) == []


def test_malformed_html_card_rejects_the_email():
    fixture = authentic("authentic_dice_digest_20261204")
    text, html = fixture["text"], fixture["html"]
    trackers = card_trackers(html)
    cases = {
        "Posted: line removed": mutate_html(html, lambda s, t: t[3].find(
            string=lambda x: x.strip().startswith("Posted:")).replace_with("")),
        "stray Posted: line without a card": after_footer_link(html, "<table><tr><td><span>Posted: 12-03-2026"
                                                                     "</span></td></tr></table>"),
        "title link removed": mutate_html(html, lambda s, t: t[3].find("a", href=trackers[3]).decompose()),
        "lookalike tracker host": html.replace(trackers[3], trackers[3].replace(
            "elinks.dice.com", "elinks.dice.com.evil.test"), 1),
        "tracker with query": html.replace(trackers[3], trackers[3] + "?u=1", 1),
        "tracker with credentials": html.replace(trackers[3], trackers[3].replace("https://", "https://u:p@"), 1),
        "unsupported elinks path": html.replace(trackers[3], trackers[3].replace("/a/sc/", "/ls/click/"), 1),
        "second posted date in a card": mutate_html(html, lambda s, t: t[3].append(
            BeautifulSoup("<span>Posted: 12-03-2026</span>", "html.parser"))),
        "two company lines": mutate_html(html, lambda s, t: t[3].append(
            BeautifulSoup("<strong>SYNTHETIC Co</strong>", "html.parser"))),
        "unclassified extra text": mutate_html(html, lambda s, t: t[3].append(
            BeautifulSoup("<span>SYNTHETIC extra</span>", "html.parser"))),
        "malformed posted date": html.replace("Posted: 12-03-2026", "Posted: 12-03-2026 (SYNTHETIC)", 1),
        "nested card": mutate_html(html, lambda s, t: t[3].find("td").append(copy.copy(t[1]))),
    }
    for name, markup in cases.items():
        assert markup != html, name
        assert parse(text, markup) == [], name


def test_outside_links_and_non_job_trackers():
    stem = "authentic_dice_digest_20261204"
    fixture = authentic(stem)
    trackers = card_trackers(fixture["html"])
    # An outside duplicate using the card's own tracker is harmless.
    assert parse(fixture["text"], after_footer_link(
        fixture["html"], f"<a href=\"{trackers[0]}\">Senior MEDHOST Reporting &amp; Analytics Consultant</a>")) \
        == DECEMBER_4
    # A card title with an unknown tracker, or with another card's tracker, cannot be associated.
    for href in ("https://elinks.dice.com/a/sc/SYNTHETIC-9", trackers[0]):
        assert parse(fixture["text"], after_footer_link(
            fixture["html"], f"<a href=\"{href}\">Azure Data Architecture</a>")) == [], href
    # Two cards with the same title: the outside link must use a tracker of one of THOSE cards.
    text, html = with_repeated_card(stem, 2, SYNTHETIC_ID, lambda m: m.replace(trackers[2], trackers[2] + "-SYNTHETIC"))
    repeated = dict(DECEMBER_4[2], source_job_id=SYNTHETIC_ID, apply_url=DETAIL + SYNTHETIC_ID)
    expected = DECEMBER_4[:3] + [repeated] + DECEMBER_4[3:]
    assert parse(text, html) == expected
    for href, outcome in ((trackers[2] + "-SYNTHETIC", expected), (trackers[2], expected), (trackers[0], [])):
        assert parse(text, after_footer_link(html, f"<a href=\"{href}\">Analytics Engineering</a>")) == outcome
    # Extra non-job trackers (account, marketing) neither create jobs nor reject the email.
    extra = after_footer_link(fixture["html"], "<a href=\"https://elinks.dice.com/a/sc/SYNTHETIC-10\">Manage alerts</a>"
                                               "<a href=\"https://elinks.dice.com/a/sc/SYNTHETIC-11\"><img src=\"x\"></a>")
    assert parse(fixture["text"], extra) == DECEMBER_4


# ------------------------------------------------------------------ non-job and safety controls
def synthetic_message(body: str, text: str) -> tuple[str, str]:
    html = ("<html><body><a href=\"https://elinks.dice.com/a/sc/SYNTHETIC-1\"><img src=\"logo\"></a>"
            f"{body}<a href=\"https://elinks.dice.com/a/sc/SYNTHETIC-2\">Unsubscribe</a></body></html>")
    return text, html


def test_non_job_and_authentication_controls_yield_nothing():
    marketing = synthetic_message("<table><tr><td><a href=\"https://elinks.dice.com/a/sc/SYNTHETIC-3\">"
                                  "Read our career guide</a></td></tr></table>",
                                  "SYNTHETIC career tips\n<https://www.dice.com/career-advice>\n")
    authentication = synthetic_message("<p>Your Dice verification code is</p><p>482913</p>",
                                       "SYNTHETIC Your verification code is 482913\n")
    for name, (text, html) in {"marketing": marketing, "authentication": authentication}.items():
        assert parse(text, html) == [], name
        assert parse(None, html) == [], name
    assert dice.parse_dice_email() == [] and dice.parse_dice_email(text="", html="", links=[]) == []


def test_every_emitted_job_has_a_native_id_and_direct_posting_url():
    # Replaces the tracker-fallback "no artificial IDs" test: across every accepted input, each job has a
    # validated native ID, the canonical direct URL, and no tracker anywhere.
    stem = "authentic_dice_digest_20261204"
    accepted = [parse(**authentic(s)) for s in STEMS] + [parse(authentic(s)["text"], None) for s in STEMS]
    accepted.append(parse(*with_repeated_card(stem, 1, SYNTHETIC_ID)))
    accepted.append(parse(*with_repeated_card(stem, 1, DECEMBER_4_IDS[1])))
    jobs = [j for result in accepted for j in result]
    assert all(accepted) and len(jobs) == 10 + 10 + 6 + 5
    for posting in jobs:
        posting_id = posting["source_job_id"]
        assert dice.native_posting_id(posting["apply_url"]) == posting_id and posting["apply_url"] == DETAIL + posting_id
        assert not any("elinks" in str(value) for value in posting.values())
    assert len({j["source_job_id"] for result in accepted[:2] for j in result}) == 10
    for s in STEMS:
        assert parse(None, html_only(s)) == []


def test_tracker_url_validation():
    assert dice.is_tracker("https://elinks.dice.com/a/sc/REDACTED-1")
    assert dice.is_tracker("https://elinks.dice.com/a/sc/AbC_-9=/x1/y2")
    for bad in ("https://elinks.dice.com.evil.test/a/sc/abc", "https://evilelinks.dice.com/a/sc/abc",
                "https://u:p@elinks.dice.com/a/sc/abc", "https://elinks.dice.com:8443/a/sc/abc",
                "http://elinks.dice.com/a/sc/abc", "https://elinks.dice.com/a/sc/", "https://elinks.dice.com/a/sc/a b",
                "https://elinks.dice.com/a/sc/abc?x=1", "https://elinks.dice.com/a/sc/abc#x",
                "https://elinks.dice.com/ls/click?upn=abc", "elinks.dice.com/a/sc/abc", "https://[::1/a/sc/x"):
        assert not dice.is_tracker(bad), bad
    assert dice.native_posting_id(DETAIL + SYNTHETIC_ID + "?utm_source=x#frag") == SYNTHETIC_ID
    for bad in (DETAIL + SYNTHETIC_ID + "/", DETAIL + SYNTHETIC_ID.upper(), "https://dice.com/job-detail/" + SYNTHETIC_ID,
                DETAIL + SYNTHETIC_ID_2[:-2], "https://www.dice.com/job-detail/" + SYNTHETIC_ID + "/apply"):
        assert dice.native_posting_id(bad) is None, bad


def test_parsing_makes_no_network_requests():
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted")
    with patch.object(socket.socket, "connect", refuse), patch.object(socket, "create_connection", refuse), \
            patch.object(socket, "getaddrinfo", refuse):
        for stem, expected in STEMS.items():
            assert parse(**authentic(stem)) == expected
            assert parse(None, html_only(stem)) == []


def main() -> None:
    tests = [value for name, value in globals().items() if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"Dice parser tests passed ({len(tests)} tests).")


if __name__ == "__main__":
    main()
