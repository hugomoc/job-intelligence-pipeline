"""Dice ingestion integration tests (Intake-2c-2).

Authentic sanitized digests (tests/fixtures/dice/) travel through the production interfaces: the
configured source, the Yahoo connector's read_messages (an offline IMAP stand-in serves MIME bytes
from a read-only folder), ingest_source, the DuckDB repository, the Jobs loader/display preparation,
status updates and the enrichment queue. Every database is disposable; network access fails the test.

Inputs that authentic fixtures cannot exercise are labelled AUTHENTIC-DERIVED (an in-memory change of
an authentic fixture) or SYNTHETIC. Mail headers are SYNTHETIC; no mailbox or credential is used.
"""

import copy
import json
import socket
from contextlib import contextmanager
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx

from src import database, ingest_all
from src.config_loader import load_sources
from src.connectors import yahoo_imap
from src.parsers import dice
from src.test_dice_parser import (
    DECEMBER_4, DECEMBER_4_IDS, DETAIL, NOVEMBER_30, NOVEMBER_30_IDS, SYNTHETIC_ID, authentic, html_only,
    mutate_html, with_repeated_card,
)

DEC4, NOV30 = "authentic_dice_digest_20261204", "authentic_dice_digest_20261130"
DATES = {DEC4: "Fri, 04 Dec 2026 11:36:52 +0000", NOV30: "Mon, 30 Nov 2026 11:36:29 +0000"}
DICE_FOLDER = "jobs/Dice"
TRACKER_HOST = "elinks.dice.com"
SYNTHETIC_DICE_URL = DETAIL + SYNTHETIC_ID                      # SYNTHETIC posting (not real)
# Trailing-dot (fully qualified) and mixed-case host spellings of the same third-party hosts (SYNTHETIC paths).
DICE_TRAILING_DOT_URLS = tuple(f"https://{host}/job-detail/{SYNTHETIC_ID}" for host in (
    "www.dice.com.", "dice.com.", "WWW.DICE.COM.", "Dice.Com."))
GLASSDOOR_TRAILING_DOT_URLS = ("https://www.glassdoor.com./job-listing/data-engineer-1001",
                               "https://WWW.GLASSDOOR.COM./job-listing/data-engineer-1001")
EMPLOYER_POSTING_URL = "https://careers.examplewidget.com/job/allen/data-engineer/12345"    # SYNTHETIC employer


def message_id(label: str) -> str:
    return f"<synthetic-{label}@example.invalid>"               # SYNTHETIC header value


def mime(text: str | None, html: str | None, label: str, date: str) -> bytes:
    """A multipart/alternative message as the mailbox would store it (SYNTHETIC headers)."""
    message = MIMEMultipart("alternative")
    message["Message-ID"] = message_id(label)
    message["Subject"] = "SYNTHETIC Dice job alert"
    message["From"] = "SYNTHETIC sender <alerts@example.invalid>"
    message["To"] = "SYNTHETIC recipient <recipient@example.invalid>"
    message["Date"] = date
    if text is not None:
        message.attach(MIMEText(text, "plain", "utf-8"))
    if html is not None:
        message.attach(MIMEText(html, "html", "utf-8"))
    return message.as_bytes()


def authentic_message(stem: str, label: str | None = None, date: str | None = None) -> bytes:
    fixture = authentic(stem)
    return mime(fixture["text"], fixture["html"], label or stem, date or DATES[stem])


def dice_source() -> dict:
    [source] = [s for s in load_sources() if s["source_id"] == "dice"]
    return source


# ------------------------------------------------------------------ offline harness
def refuse_network(*args, **kwargs):
    raise AssertionError("network access attempted")


@contextmanager
def no_network():
    with patch.object(socket.socket, "connect", refuse_network), \
            patch.object(socket, "create_connection", refuse_network), \
            patch.object(socket, "getaddrinfo", refuse_network):
        yield


@contextmanager
def disposable_database():
    """A temporary DuckDB file; the production database is never opened."""
    from src.enrich_jobs import initialize_enrichment_tables
    from src.repositories.recommendation_repository import initialize_job_eligibility_table
    from src.score_jobs_ai import initialize_ai_tables
    from src.test_recommendation_repository import create_review_supporting_tables
    old = database.DATA_DIR, database.DATABASE_PATH
    with TemporaryDirectory() as temp_dir:
        database.DATA_DIR = Path(temp_dir)
        database.DATABASE_PATH = Path(temp_dir) / "jobs.duckdb"
        try:
            database.initialize_database()
            create_review_supporting_tables()
            initialize_ai_tables()
            initialize_job_eligibility_table()
            initialize_enrichment_tables()
            yield
        finally:
            database.DATA_DIR, database.DATABASE_PATH = old


class Mailbox:
    """Offline stand-in for imaplib.IMAP4_SSL over in-memory folders (read-only select only)."""

    def __init__(self, folders: dict[str, list[bytes]], log: list):
        self.folders, self.log, self.folder = folders, log, None

    def __call__(self, host, port, timeout=None):
        self.log.append(("connect", host))
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def login(self, user, password):
        self.log.append(("login",))

    def select(self, folder, readonly=False):
        assert readonly is True, "Dice ingestion must open the folder read-only"
        self.folder = folder
        self.log.append(("select", folder))
        return ("OK", [b"0"]) if folder in self.folders else ("NO", [b""])

    def search(self, charset, criterion):
        count = len(self.folders[self.folder])
        return "OK", [" ".join(str(i) for i in range(1, count + 1)).encode()]

    def uid(self, command, *args):
        # P15: UID SEARCH/FETCH; in this stand-in UIDs equal sequence numbers.
        return self.search(*args) if command.upper() == "SEARCH" else self.fetch(*args)

    def fetch(self, number, parts):
        # P15: header-only inventory, then non-mutating BODY.PEEK[] downloads.
        assert parts in {yahoo_imap.HEADER_FETCH_ITEMS, yahoo_imap.BODY_FETCH_ITEMS}, parts
        self.log.append(("fetch", number, parts))
        # P15 revision 3: the answer names the UID it belongs to (here equal to the number).
        return "OK", [(number + b" (UID " + number + b" BODY[] {1})", self.folders[self.folder][int(number) - 1]),
                      b")"]


def ingest(messages: list[bytes], *, spy: list | None = None, log: list | None = None) -> tuple[int, int, int]:
    """Run the production ingest_source for the configured Dice source over offline messages."""
    log = [] if log is None else log
    credentials = []

    def fake_credentials(username_env, password_env):
        credentials.append((username_env, password_env))
        return "synthetic-user@example.invalid", "synthetic-not-a-secret"

    def recording_parser(**kwargs):
        if spy is not None:
            spy.append(copy.deepcopy(kwargs))
        return dice.parse_dice_email(**kwargs)

    with no_network(), patch.object(ingest_all, "load_dotenv"), \
            patch.object(yahoo_imap, "load_credentials", fake_credentials), \
            patch.object(yahoo_imap.imaplib, "IMAP4_SSL", Mailbox({DICE_FOLDER: messages}, log)), \
            patch.object(ingest_all, "parse_dice_email", recording_parser):
        result = ingest_all.ingest_source(dice_source())
    assert credentials in ([], [("YAHOO_EMAIL", "YAHOO_APP_PASSWORD")]), credentials   # primary account only
    assert ("select", DICE_FOLDER) in log or not messages
    return result


def query(sql: str, params=None) -> list[tuple]:
    with database.get_connection() as connection:
        return connection.execute(sql, params or []).fetchall()


RAW_COLUMNS = ("source", "source_job_id", "title", "company_name", "location", "salary_text", "description",
               "apply_url", "posted_age_text")


def stored_jobs() -> list[dict]:
    rows = query(f"SELECT {', '.join(RAW_COLUMNS)} FROM raw_jobs")
    return [dict(zip(RAW_COLUMNS, row)) for row in rows]


def all_stored_strings() -> list[str]:
    """Every string value in every table of the disposable database."""
    values = []
    with database.get_connection() as connection:
        tables = [row[0] for row in connection.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'").fetchall()]
        for table in tables:
            for row in connection.execute(f'SELECT * FROM "{table}"').fetchall():
                values += [value for value in row if isinstance(value, str)]
    return values


def sort_jobs(jobs):
    return sorted(jobs, key=lambda job: job["source_job_id"])


# ------------------------------------------------------------------ configuration and routing
def test_dice_is_configured_once_for_the_primary_account():
    sources = [s for s in load_sources() if s["source_id"] == "dice"]
    assert len(sources) == 1
    [source] = sources
    assert source["mailbox_folder"] == DICE_FOLDER and source.get("enabled", True) is True
    assert "username_env" not in source and "password_env" not in source        # primary account only
    assert ingest_all.PARSERS["dice"] is ingest_all.parse_dice_message
    from src import parsers
    assert parsers.parse_dice_email is dice.parse_dice_email and "parse_dice_email" in parsers.__all__


def test_dice_adapter_passes_the_connector_fields_to_the_parser():
    fixture = authentic(DEC4)
    message = {"text": fixture["text"], "html": fixture["html"],
               "links": yahoo_imap.extract_links(fixture["html"], fixture["text"]), "subject": "SYNTHETIC"}
    assert ingest_all.parse_dice_message(message) == DECEMBER_4
    assert ingest_all.parse_dice_message({"text": fixture["text"]}) == DECEMBER_4     # no HTML part
    assert ingest_all.parse_dice_message({"html": fixture["html"]}) == []              # HTML only


# ------------------------------------------------------------------ persistence
def test_authentic_digests_persist_through_the_configured_source():
    with disposable_database():
        spy = []
        assert ingest([authentic_message(DEC4), authentic_message(NOV30)], spy=spy) == (10, 0, 0)
        # The parser received each message's intact plain-text alternative and its HTML.
        assert sorted(call["text"] for call in spy) == sorted(authentic(s)["text"].strip() for s in (DEC4, NOV30))
        assert all(call["html"] and call["links"] for call in spy)
        jobs = stored_jobs()
        assert sort_jobs(jobs) == sort_jobs(DECEMBER_4 + NOVEMBER_30)   # every field exactly as advertised
        assert {job["source_job_id"] for job in jobs} == set(DECEMBER_4_IDS + NOVEMBER_30_IDS)
        assert all(job["apply_url"] == DETAIL + job["source_job_id"] for job in jobs)
        # Jobot is the advertised company; no hiring employer is inferred.
        assert sorted(job["title"] for job in jobs if job["company_name"] == "Jobot") == [
            "Bilingual (Mandarin) Senior Data Engineer", "Principal Systems Engineer"]
        rows = query("SELECT record_key, job_fingerprint, email_message_id, source_folder, source_job_id, "
                     "title, company_name, location, apply_url FROM raw_jobs")
        ids = {DEC4: DECEMBER_4_IDS, NOV30: NOVEMBER_30_IDS}
        for record_key, fingerprint, email_id, folder, posting_id, title, company, location, url in rows:
            stem = DEC4 if posting_id in ids[DEC4] else NOV30
            job = {"source": "dice", "title": title, "company_name": company, "location": location,
                   "apply_url": url}
            assert email_id == message_id(stem) and folder == DICE_FOLDER
            assert record_key == database.create_record_key(job, email_id)             # existing record key
            assert fingerprint == database.create_job_fingerprint(job)                 # existing fingerprint
        assert sorted(query("SELECT source, email_message_id, source_folder FROM processed_emails")) == sorted(
            [("dice", message_id(DEC4), DICE_FOLDER), ("dice", message_id(NOV30), DICE_FOLDER)])
        assert not [value for value in all_stored_strings() if TRACKER_HOST in value]


def test_reprocessing_is_idempotent_and_record_keys_are_stable():
    with disposable_database():
        messages = [authentic_message(DEC4), authentic_message(NOV30)]
        assert ingest(messages) == (10, 0, 0)
        before = sorted(query("SELECT * EXCLUDE (discovered_at) FROM raw_jobs"))
        assert ingest(messages) == (0, 0, 2)                    # processed markers skip both digests
        # Even without the markers, the same message re-inserts nothing: record keys are stable.
        query("DELETE FROM processed_emails")
        assert ingest(messages) == (0, 10, 0)
        assert sorted(query("SELECT * EXCLUDE (discovered_at) FROM raw_jobs")) == before
        assert query("SELECT count(*) FROM processed_emails") == [(2,)]


def test_unsupported_and_rejected_messages_stay_unmarked_without_partial_records():
    december = authentic(DEC4)
    # AUTHENTIC-DERIVED: one HTML card's company contradicts the plain text.
    contradictory = mutate_html(december["html"], lambda soup, tables: tables[2].find("strong").string.replace_with(
        "Contradictory Company"))
    # AUTHENTIC-DERIVED: unrelated plain text with the valid HTML (review finding 4).
    rejected = {
        "html_only": mime(None, html_only(DEC4), "html-only", DATES[DEC4]),
        "contradictory_multipart": mime(december["text"], contradictory, "contradictory", DATES[DEC4]),
        "unrelated_text": mime("SYNTHETIC unrelated text", december["html"], "unrelated", DATES[DEC4]),
        "repeated_id_conflict": mime(*with_repeated_card(DEC4, 1, DECEMBER_4_IDS[2]), "conflict", DATES[DEC4]),
    }
    assert contradictory != december["html"]
    for name, raw in rejected.items():
        with disposable_database():
            assert ingest([raw]) == (0, 0, 0), name
            assert query("SELECT count(*) FROM raw_jobs") == [(0,)], name
            assert query("SELECT count(*) FROM processed_emails") == [(0,)], name
    with disposable_database():                       # a rejected digest does not affect a valid one
        assert ingest([rejected["contradictory_multipart"], authentic_message(NOV30)]) == (5, 0, 0)
        assert sort_jobs(stored_jobs()) == sort_jobs(NOVEMBER_30)
        assert query("SELECT email_message_id FROM processed_emails") == [(message_id(NOV30),)]


def test_native_source_identity_is_the_existing_high_confidence_posting_identity():
    from src.repositories.recommendation_repository import build_posting_identity, normalize_duplicate_text
    for posting in DECEMBER_4 + NOVEMBER_30:
        identity = build_posting_identity("dice", posting["source_job_id"], posting["apply_url"], "record")
        # main normalizes the ID text (hyphens become spaces); each UUID stays distinct.
        assert (identity.identity, identity.identity_type, identity.confidence) == (
            "dice|" + normalize_duplicate_text(posting["source_job_id"]), "source_job_id", "high")


# ------------------------------------------------------------------ Dice direct URL trust boundary
def test_dice_job_detail_urls_are_third_party_postings():
    from src.enrichment.official_job_resolver import discovery_url_decision, is_aggregator_job
    from src.job_domains import is_third_party_url
    for url in (SYNTHETIC_DICE_URL, "https://dice.com/job-detail/" + SYNTHETIC_ID, "https://WWW.DICE.COM/jobs",
                "https://www.dice.com/company/SYNTHETIC", *DICE_TRAILING_DOT_URLS):
        assert is_third_party_url(url), url
    # The trailing-dot protection applies to every existing third-party domain, e.g. Glassdoor.
    for url in GLASSDOOR_TRAILING_DOT_URLS:
        assert is_third_party_url(url), url
    # Domain-label matching: hosts that merely contain "dice.com" (with or without a trailing dot) and
    # unrelated employer hosts are not third-party.
    for url in ("https://notdice.com/job-detail/1", "https://dice.com.example.invalid/job-detail/1",
                "https://www.dice.co/job-detail/1", "https://dice.community/jobs/1", "https://mydice.com/jobs/1",
                "https://example.invalid/?u=https://www.dice.com/job-detail/1", "https://notdice.com./job-detail/1",
                "https://dice.com.example.invalid./job-detail/1", "https://NOTDICE.COM./job-detail/1",
                EMPLOYER_POSTING_URL, EMPLOYER_POSTING_URL.replace(".com/", ".com./", 1)):
        assert not is_third_party_url(url), url
    assert is_aggregator_job({"source": "dice", "apply_url": SYNTHETIC_DICE_URL})
    assert discovery_url_decision(SYNTHETIC_DICE_URL, "Example Widget") == (False, "third_party_domain")


def test_dice_urls_cannot_establish_authoritative_employer_identity():
    from src import enrich_jobs
    from src.actionability import trusted_key
    from src.enrichment.verified_identity_recovery import supported_specific_posting_key
    from src.job_domains import posting_key_can_be_trusted
    from src.repositories.recommendation_repository import trusted_display_posting_key
    from src.verified_posting_identity import is_known_official_or_ats_url, verified_posting_key_from_url
    for url in (SYNTHETIC_DICE_URL, *DICE_TRAILING_DOT_URLS, *GLASSDOOR_TRAILING_DOT_URLS):
        # No trusted official key can be generated from the URL ...
        assert verified_posting_key_from_url(url) == "", url
        assert not is_known_official_or_ats_url(url), url
        assert supported_specific_posting_key(url, allow_employer=True) == "", url
        assert not posting_key_can_be_trusted("official-url:" + url), url
        job = {"source": "dice", "source_job_id": SYNTHETIC_ID, "apply_url": url,
               "title": "Data Engineer", "company_name": "Example Widget"}
        assert enrich_jobs.direct_source_url_verified_key(job) == "", url
        # ... and a forged "verified" record cannot supply one for grouping, status or reuse.
        forged = dict(job, official_job_url=url, official_url_status="FOUND_VERIFIED",
                      official_url_source="employer", verified_posting_key="official-url:" + url,
                      verified_posting_key_source="official_found_verified", verified_posting_key_trust="trusted")
        assert not enrich_jobs.stored_verified_key_is_trusted(forged), url
        assert enrich_jobs.authoritative_verified_key_for_job(forged) == "", url
        assert trusted_key(forged) == "" and trusted_display_posting_key(forged) is None, url
    # Control: a genuine employer posting still yields a trusted official key.
    employer_key = verified_posting_key_from_url(EMPLOYER_POSTING_URL)
    assert employer_key and posting_key_can_be_trusted(employer_key)
    # Native source identity is unaffected.
    from src.repositories.recommendation_repository import exact_posting_identity, normalize_duplicate_text
    assert exact_posting_identity("dice", SYNTHETIC_ID, SYNTHETIC_DICE_URL, "r") == (
        "dice|" + normalize_duplicate_text(SYNTHETIC_ID))


def employer_chain_pages(posting_url: str) -> dict[str, str]:
    """SYNTHETIC employer site whose published careers link points at a Dice company page."""
    corporate, company_page = "https://examplewidget.com/", "https://www.dice.com/company/SYNTHETIC-examplewidget"
    posting = {"@type": "JobPosting", "title": "Data Engineer", "hiringOrganization": {"name": "Example Widget"},
               "jobLocation": {"name": "Allen, Texas, United States"},
               "description": "Responsibilities include building SQL pipelines and data models. " * 40}
    organization = {"@type": "Organization", "name": "Example Widget", "url": corporate}
    return {
        corporate: f'<script type="application/ld+json">{json.dumps(organization)}</script>'
                   f'<a href="{company_page}">Careers</a>',
        company_page: f'<title>Example Widget Jobs | Dice</title><a href="{posting_url}">Data Engineer</a>',
        posting_url: f'<title>Data Engineer</title><script type="application/ld+json">{json.dumps(posting)}</script>',
    }


def mock_client(pages: dict[str, str], requests: list):
    def respond(request):
        requests.append(str(request.url))
        assert request.url.host != TRACKER_HOST, "personalized Dice tracker requested"
        body = pages.get(str(request.url))
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200 if body else 404, text=body or "", headers={"content-type": "text/html"})
    return httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True)


def test_employer_careers_link_to_dice_cannot_grant_employer_provenance():
    # Fail-first regression: dice.com was outside THIRD_PARTY_DOMAINS, so an employer page linking to a
    # Dice company page let a Dice job-detail URL resolve as FOUND_VERIFIED employer evidence with a
    # trusted "official-url:" verified posting key.
    from src import enrich_jobs
    from src.enrichment import employer_careers, official_job_resolver as resolver
    from src.enrichment.ats import ATS_DISCOVERY_CACHE
    employer_careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    job = {"title": "Data Engineer", "company_name": "Example Widget", "location": "Allen, TX",
           "source": "dice", "source_job_id": SYNTHETIC_ID, "apply_url": SYNTHETIC_DICE_URL}
    requests = []
    with no_network(), mock_client(employer_chain_pages(SYNTHETIC_DICE_URL), requests) as client, \
            patch.object(resolver, "search_candidates", return_value=[]), \
            patch.object(resolver, "discover_ats_candidates", return_value=[]):
        result = resolver.resolve_official_job(job, client)
    assert result.status != "FOUND_VERIFIED" and result.official_job_url is None
    assert enrich_jobs._official_resolution_verified_key_metadata(result) == (None, None, None, None)
    assert not [url for url in requests if "dice.com" in url]            # the Dice link is not a careers lead
    assert not job.get("employer_careers_provenance")


def test_independently_verified_employer_postings_keep_their_authoritative_identity():
    # Control: the same chain through the employer's own careers host still verifies.
    from src.enrichment import employer_careers, official_job_resolver as resolver
    from src.enrichment.ats import ATS_DISCOVERY_CACHE
    employer_careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    posting_url = EMPLOYER_POSTING_URL
    pages = employer_chain_pages(posting_url)
    pages = {url.replace("https://www.dice.com/company/SYNTHETIC-examplewidget", "https://careers.examplewidget.com/"):
             body.replace("https://www.dice.com/company/SYNTHETIC-examplewidget", "https://careers.examplewidget.com/")
             .replace("Example Widget Jobs | Dice", "Example Widget Careers") for url, body in pages.items()}
    job = {"title": "Data Engineer", "company_name": "Example Widget", "location": "Allen, TX",
           "source": "dice", "source_job_id": SYNTHETIC_ID, "apply_url": SYNTHETIC_DICE_URL}
    with no_network(), mock_client(pages, []) as client, \
            patch.object(resolver, "search_candidates", return_value=[]), \
            patch.object(resolver, "discover_ats_candidates", return_value=[]):
        result = resolver.resolve_official_job(job, client)
    from src import enrich_jobs
    from src.verified_posting_identity import verified_posting_key_from_url
    assert (result.status, result.official_job_url, result.official_url_source) == (
        "FOUND_VERIFIED", posting_url, "employer")
    key = verified_posting_key_from_url(posting_url)
    assert key and enrich_jobs._official_resolution_verified_key_metadata(result)[:2] == (
        key, "official_found_verified")


# ------------------------------------------------------------------ offline enrichment
DESCRIPTION = ("Responsibilities: design and build reliable SQL and Python data pipelines and dimensional "
               "models. Requirements: 5+ years of data engineering experience with cloud warehouses. ") * 12


def dice_posting_page(posting: dict, description: str = DESCRIPTION) -> str:
    """SYNTHETIC Dice job-detail page (structure only; no real page content)."""
    node = {"@type": "JobPosting", "title": posting["title"], "hiringOrganization": {"name": posting["company_name"]},
            "jobLocation": {"name": posting["location"]}, "description": description}
    return f'<title>{posting["title"]}</title><script type="application/ld+json">{json.dumps(node)}</script>'


def run_enrichment(pages: dict, requests: list) -> list[dict]:
    """The automatic enrichment path: queue selection from the database, then the batch processor."""
    from src import enrich_jobs
    from src.enrichment import employer_careers, official_job_resolver as resolver
    from src.enrichment.ats import ATS_DISCOVERY_CACHE
    employer_careers.CAREERS_CACHE.clear()
    ATS_DISCOVERY_CACHE.clear()
    with no_network(), mock_client(pages, requests) as client, \
            patch.object(resolver, "search_candidates", return_value=[]), \
            patch.object(resolver, "discover_ats_candidates", return_value=[]), \
            patch("time.sleep"):
        jobs = enrich_jobs.load_jobs_to_enrich(limit=50, minimum_words=40, source="dice",
                                               retry_failed=False, force=False)
        enrich_jobs.process_enrichment_batch(jobs, client)
    return jobs


def attempts() -> dict[str, dict]:
    with database.get_connection() as connection:
        cursor = connection.execute("SELECT * FROM job_enrichment_attempts")
        names = [d[0] for d in cursor.description]
        return {row[0]: dict(zip(names, row)) for row in cursor.fetchall()}


def test_enrichment_fetches_only_canonical_dice_urls_and_never_trackers():
    with disposable_database():
        assert ingest([authentic_message(DEC4), authentic_message(NOV30)]) == (10, 0, 0)
        requests = []
        jobs = run_enrichment({}, requests)                       # every Dice page unavailable (404)
        assert jobs and {job["source"] for job in jobs} == {"dice"}
        dice_requests = [url for url in requests if "dice.com" in url]
        assert dice_requests and set(dice_requests) <= {DETAIL + i for i in DECEMBER_4_IDS + NOVEMBER_30_IDS}
        assert not [url for url in requests if TRACKER_HOST in url]
        assert not [value for value in all_stored_strings() if TRACKER_HOST in value]


def test_complete_dice_description_is_retained_without_employer_verification():
    with disposable_database():
        assert ingest([authentic_message(DEC4)]) == (5, 0, 0)
        pages = {posting["apply_url"]: dice_posting_page(posting) for posting in DECEMBER_4}
        requests = []
        run_enrichment(pages, requests)
        stored = dict(query("SELECT source_job_id, description FROM raw_jobs"))
        assert all(stored[i] and "data pipelines" in stored[i] for i in DECEMBER_4_IDS)   # description kept
        for attempt in attempts().values():
            assert attempt["status"] == "enriched"
            assert attempt["official_url_status"] != "FOUND_VERIFIED"
            assert not attempt["verified_posting_key"] and not attempt["verified_posting_key_trust"]
        assert sort_jobs([{k: v for k, v in job.items() if k != "description"} for job in stored_jobs()]) == \
            sort_jobs([{k: v for k, v in job.items() if k != "description"} for job in DECEMBER_4])  # apply_url intact


def test_failed_partial_or_blocked_dice_retrieval_creates_no_employer_evidence():
    posting = DECEMBER_4[0]
    cases = {
        "missing": {},
        "blocked": {posting["apply_url"]: httpx.Response(403, text="Access denied")},
        "server_error": {posting["apply_url"]: httpx.Response(503, text="")},
        "partial": {posting["apply_url"]: dice_posting_page(posting, "Short teaser only.")},
    }
    for name, pages in cases.items():
        with disposable_database():
            assert ingest([authentic_message(DEC4)]) == (5, 0, 0)
            run_enrichment(pages, [])
            [description] = query("SELECT description FROM raw_jobs WHERE source_job_id = ?", [posting["source_job_id"]])
            assert description[0] in (None, ""), name
            for attempt in attempts().values():
                assert attempt["official_url_status"] != "FOUND_VERIFIED", name
                assert not attempt["verified_posting_key"], name
            # Without a complete description, the existing third-party eligibility rule withholds scoring.
            from src.repositories import recommendation_repository as repo
            from src.ui.job_visibility import is_assessment_eligible_job
            [(record_key,)] = query("SELECT record_key FROM raw_jobs WHERE source_job_id = ?", [posting["source_job_id"]])
            [job] = [j for j in repo.load_all_jobs(resume_hash="") if j["record_key"] == record_key]
            assert repo.description_state(job) != "FULL_JD" and not is_assessment_eligible_job(job), name


# ------------------------------------------------------------------ cross-email behaviour on main (measured)
REPEAT_DATE = "Sat, 05 Dec 2026 11:36:52 +0000"


def repeated_digest() -> bytes:
    """AUTHENTIC-DERIVED: the 2026-12-04 digest delivered again as a later, separate email."""
    return authentic_message(DEC4, "repeat-20261205", REPEAT_DATE)


def single_card_with_new_id(index: int) -> bytes:
    """SYNTHETIC posting ID on an otherwise authentic card: a separate plain-text-only email with identical
    title, company and location but a different native ID."""
    from src.test_dice_parser import text_blocks
    lines, blocks = text_blocks(authentic(DEC4)["text"])
    start, end = blocks[index]
    text = "\n".join(line.replace(DECEMBER_4_IDS[index], SYNTHETIC_ID) for line in lines[start:end + 1]) + "\n"
    return mime(text, None, "synthetic-sibling", REPEAT_DATE)


def exact_key(posting_id: str) -> str:
    from src.repositories.recommendation_repository import exact_posting_identity
    return exact_posting_identity("dice", posting_id, DETAIL + posting_id, "")


def jobs_cards() -> list[dict]:
    """The Jobs tab's display snapshot (loader, then display preparation)."""
    from src.repositories import recommendation_repository as repo
    return repo.prepare_job_display(repo.load_all_jobs(resume_hash="", for_session_snapshot=True))


def measure() -> dict:
    """Main's existing interfaces: raw rows, exact identities, Jobs display snapshot and enrichment queue."""
    from src import enrich_jobs
    from src.repositories import recommendation_repository as repo
    from src.ui.job_visibility import REVIEW_FILTER_ALL_RELEVANT, filter_jobs_by_review_filter
    with database.get_connection() as connection:
        repo.register_exact_posting_identity_function(connection)
        [(raw, keys, exact, fingerprints)] = connection.execute(
            "SELECT count(*), count(DISTINCT record_key), count(DISTINCT exact_posting_identity(source, "
            "source_job_id, apply_url, record_key)), count(DISTINCT job_fingerprint) FROM raw_jobs").fetchall()
        statuses = repo.automatic_statuses(connection)
    cards = jobs_cards()
    new_cards = [job for job in cards if job.get("application_status", "new") == "new"]   # default Status: New
    with no_network():
        queue = enrich_jobs.load_jobs_to_enrich(limit=100, minimum_words=40, source="dice", retry_failed=False,
                                                force=False)
    return {"raw": raw, "record_keys": keys, "exact_groups": exact, "fingerprints": fingerprints,
            "cards": len(cards), "new_cards": len(new_cards),
            "default_view": len(filter_jobs_by_review_filter(new_cards, REVIEW_FILTER_ALL_RELEVANT)),
            "statuses": sorted(statuses.values()), "queue": len(queue)}


def record_key_for(posting_id: str, label: str) -> str:
    [(key,)] = query("SELECT record_key FROM raw_jobs WHERE source_job_id = ? AND email_message_id = ?",
                     [posting_id, message_id(label)])
    return key


def test_same_native_id_in_separate_digests_is_one_card_with_separate_observations():
    with disposable_database():
        assert ingest([authentic_message(DEC4)]) == (5, 0, 0)
        before = measure()
        assert ingest([repeated_digest()]) == (5, 0, 0)
        after = measure()
    # Grouping, not filtering: the default New + "All relevant" view hides low-fit titles in both states.
    assert before == {"raw": 5, "record_keys": 5, "exact_groups": 5, "fingerprints": 5, "cards": 5, "new_cards": 5,
                      "default_view": 2, "statuses": ["new"] * 5, "queue": 5}
    assert after == {"raw": 10, "record_keys": 10, "exact_groups": 5, "fingerprints": 5, "cards": 5, "new_cards": 5,
                     "default_view": 2, "statuses": ["new"] * 10, "queue": 5}


def test_different_native_ids_with_identical_fields_stay_separate_cards():
    with disposable_database():
        assert ingest([authentic_message(DEC4)]) == (5, 0, 0)
        assert ingest([single_card_with_new_id(1)]) == (1, 0, 0)
        # Separate postings: separate exact identities and cards, even though the fingerprint matches.
        assert measure() == {"raw": 6, "record_keys": 6, "exact_groups": 6, "fingerprints": 5, "cards": 6,
                             "new_cards": 6, "default_view": 2, "statuses": ["new"] * 6, "queue": 6}
        # Distinct exact postings remain independently eligible despite identical fingerprints.
        pages = {posting["apply_url"]: dice_posting_page(posting) for posting in DECEMBER_4}
        pages[SYNTHETIC_DICE_URL] = dice_posting_page(DECEMBER_4[1])
        first, second = [], []
        run_enrichment(pages, first)
        run_enrichment(pages, second)
        pair = {DECEMBER_4[1]["apply_url"], SYNTHETIC_DICE_URL}
        assert pair <= set(first) and not (pair & set(second))
        assert all(description and "data pipelines" in description
                   for (description,) in query("SELECT description FROM raw_jobs"))


def test_repeated_native_id_inherits_the_existing_exact_posting_status():
    from src.repositories import recommendation_repository as repo
    for status in ("applied", "removed", "new"):
        hidden = 0 if status == "new" else 1                           # the default view is Status: New
        with disposable_database():
            assert ingest([authentic_message(DEC4)]) == (5, 0, 0)
            repo.update_application_status(record_key_for(DECEMBER_4_IDS[0], DEC4), status)
            before = measure()
            assert ingest([repeated_digest()]) == (5, 0, 0)
            after = measure()
            later = record_key_for(DECEMBER_4_IDS[0], "repeat-20261205")
            with database.get_connection() as connection:
                assert repo.automatic_statuses(connection)[later] == status, status
            posting_cards = [job for job in jobs_cards() if job["exact_posting_key"] == exact_key(DECEMBER_4_IDS[0])]
            assert [job.get("application_status", "new") for job in posting_cards] == [status], status
            assert (before["cards"], before["new_cards"]) == (5, 5 - hidden), status
            assert (after["raw"], after["exact_groups"], after["cards"], after["new_cards"]) == (
                10, 5, 5, 5 - hidden), status
            # Safely handled exact postings are excluded from automatic enrichment.
            assert (before["queue"], after["queue"]) == (5 - hidden, 5 - hidden), status


def test_removed_posting_does_not_hide_a_different_native_id_with_identical_fields():
    from src.repositories import recommendation_repository as repo
    with disposable_database():
        assert ingest([authentic_message(DEC4)]) == (5, 0, 0)
        repo.update_application_status(record_key_for(DECEMBER_4_IDS[1], DEC4), "removed")
        assert ingest([single_card_with_new_id(1)]) == (1, 0, 0)
        cards = jobs_cards()
        [sibling] = [job for job in cards if job["exact_posting_key"] == exact_key(SYNTHETIC_ID)]
        # A separate New card with the existing "similar job previously removed" hint; status is not inherited.
        assert sibling.get("application_status", "new") == "new" and sibling.get("similar_job_previously_removed")
        assert len(cards) == 6


def main() -> None:
    tests = [value for name, value in globals().items() if name.startswith("test_") and callable(value)]
    for test in tests:
        test()
    print(f"Dice ingestion integration tests passed ({len(tests)} tests).")


if __name__ == "__main__":
    main()
