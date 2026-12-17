"""P15: complete and efficient email ingestion.

Deterministic, offline: an in-memory IMAP server (both the old RFC822 protocol
and the new header-then-BODY.PEEK[] protocol), synthetic messages and scratch
databases. No live mailbox access, HTTP, paid search or AI calls.
"""
from __future__ import annotations

import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

from src import database, ingest_all
from src.connectors import yahoo_imap
from src.ingestion_observer import ParserDiagnostics

NOW = datetime.now(timezone.utc).replace(microsecond=0)
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


# ------------------------------------------------------------------ in-memory IMAP server
@dataclass
class Mail:
    mid: str                      # Message-ID header (without <>), or "" for none
    received: datetime            # INTERNALDATE
    body: str                     # parser directive, see FixtureParser
    uid: int = 0
    seen: bool = False
    subject: str = "Job alert"

    def raw(self, headers_only=False):
        message = EmailMessage()
        if self.mid:
            message["Message-ID"] = f"<{self.mid}@fixture.invalid>"
        message["Date"] = format_datetime(self.received)
        message["Subject"] = self.subject
        message["From"] = "alerts@fixture.invalid"
        message["To"] = "someone@fixture.invalid"
        message.set_content(self.body)
        data = message.as_bytes()
        return data.split(b"\n\n", 1)[0] + b"\n\n" if headers_only else data


def imap_date(value: datetime) -> str:
    return f"{value.day:2d}-{MONTHS[value.month - 1]}-{value.year} {value:%H:%M:%S} +0000"


@dataclass
class Server:
    folders: dict                                   # (account, folder) -> [Mail]
    log: list = field(default_factory=list)
    uidvalidity: dict = field(default_factory=dict)
    fail_select: set = field(default_factory=set)   # folders that cannot be opened
    fail_body: set = field(default_factory=set)     # mids whose body fetch returns NO
    abort_body: set = field(default_factory=set)    # mids whose body fetch loses the connection
    interrupt_body: set = field(default_factory=set)  # mids whose body fetch is interrupted
    arrive_on_first_body: list = field(default_factory=list)  # (key, Mail) appended mid-run
    fail_header: set = field(default_factory=set)   # mids whose header fetch returns NO
    fail_search: bool = False                       # relocation (HEADER) searches fail

    def __call__(self, host, port, timeout=None):
        return Session(self)

    def ops(self, kind):
        return [entry for entry in self.log if entry[0] == kind]


class Session:
    def __init__(self, server):
        self.server, self.account, self.key, self.snapshot = server, None, None, []
        self.untagged_responses = {}
        server.log.append(("connect",))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def login(self, user, password):
        self.account = user
        self.server.log.append(("login", user))

    def select(self, folder, readonly=False):
        assert readonly is True, "ingestion must select folders read-only"
        self.server.log.append(("select", self.account, folder))
        self.key = (self.account, folder)
        if folder in self.server.fail_select or self.key not in self.server.folders:
            return "NO", [b""]
        self.untagged_responses = {"UIDVALIDITY": [str(self.server.uidvalidity.get(self.key, 1)).encode()]}
        return "OK", [str(len(self.server.folders[self.key])).encode()]

    def search(self, charset, *criteria):
        criterion = " ".join(criteria)
        self.server.log.append(("search", self.key, criterion))
        mails = self.server.folders[self.key]
        self.snapshot = list(mails)
        numbers = list(range(1, len(mails) + 1))
        since = re.search(r"SINCE (\d{2})-(\w{3})-(\d{4})", criterion)
        if since:
            floor = datetime(int(since[3]), MONTHS.index(since[2]) + 1, int(since[1]), tzinfo=timezone.utc)
            numbers = [n for n in numbers if mails[n - 1].received >= floor]
        if "UNSEEN" in criterion:
            numbers = [n for n in numbers if not mails[n - 1].seen]
        return "OK", [" ".join(map(str, numbers)).encode()]

    def uid(self, command, *args):
        command = command.upper()
        mails = self.server.folders[self.key]
        if command == "SEARCH":
            criterion = " ".join(a for a in args if a is not None)
            self.server.log.append(("uid_search", self.key, criterion))
            matches = list(mails)
            header = re.search(r'HEADER Message-ID "(.*)"$', criterion)
            if header:
                wanted = header[1].replace('\\"', '"').replace("\\\\", "\\")
                matches = [m for m in matches if m.mid and f"<{m.mid}@fixture.invalid>" == wanted]
            since = re.search(r"SINCE (\d{2})-(\w{3})-(\d{4})", criterion)
            if since:
                floor = datetime(int(since[3]), MONTHS.index(since[2]) + 1, int(since[1]), tzinfo=timezone.utc)
                matches = [m for m in matches if m.received >= floor]
            before = re.search(r"BEFORE (\d{2})-(\w{3})-(\d{4})", criterion)
            if before:
                ceiling = datetime(int(before[3]), MONTHS.index(before[2]) + 1, int(before[1]), tzinfo=timezone.utc)
                matches = [m for m in matches if m.received < ceiling]
            if "UNSEEN" in criterion:
                matches = [m for m in matches if not m.seen]
            if self.server.fail_search and "HEADER" in criterion:
                return "NO", [b""]
            return "OK", [" ".join(str(m.uid) for m in matches).encode()]
        assert command == "FETCH", command
        uid, items = int(args[0]), args[1]
        found = [n for n, m in enumerate(mails, start=1) if m.uid == uid]
        if not found:
            self.server.log.append(("uid_fetch_absent", self.key, uid))
            return "OK", [None]
        self.snapshot = list(mails)
        if items == yahoo_imap.HEADER_FETCH_ITEMS and mails[found[0] - 1].mid in self.server.fail_header:
            self.server.log.append(("header_failed", self.key, mails[found[0] - 1].mid))
            return "NO", [None]
        status, data = self.fetch(str(found[0]).encode(), items)
        return status, data

    def fetch(self, number, items):
        mail = self.snapshot[int(number) - 1]
        if items == yahoo_imap.HEADER_FETCH_ITEMS:
            self.server.log.append(("header", self.key, mail.mid))
            meta = (f'{int(number)} (UID {mail.uid} INTERNALDATE "{imap_date(mail.received)}" '
                    f'BODY[HEADER.FIELDS (MESSAGE-ID DATE SUBJECT FROM TO)] {{1}}').encode()
            return "OK", [(meta, mail.raw(headers_only=True)), b")"]
        assert items in {"(RFC822)", yahoo_imap.BODY_FETCH_ITEMS}, items
        self.server.log.append(("body", self.key, mail.mid))
        if self.server.arrive_on_first_body:
            key, arrival = self.server.arrive_on_first_body.pop()
            self.server.folders[key].append(arrival)
        if mail.mid in self.server.interrupt_body:
            raise KeyboardInterrupt("simulated interruption before body retrieval completed")
        if mail.mid in self.server.abort_body:
            raise yahoo_imap.imaplib.IMAP4.abort("simulated lost connection")
        if mail.mid in self.server.fail_body:
            return "NO", [None]
        return "OK", [(f"{int(number)} (UID {mail.uid} BODY[] {{1}}".encode(), mail.raw()), b")"]

    def store(self, *args):  # pragma: no cover - must never be called
        raise AssertionError("ingestion must never change message flags")


def folder(account, name, mails):
    for uid, mail in enumerate(mails, start=1):
        mail.uid = mail.uid or uid
    return (account, name), mails


def mail(mid, days_ago, body, **extra):
    return Mail(mid=mid, received=NOW - timedelta(days=days_ago, minutes=extra.pop("minutes", 0)), body=body, **extra)


# ------------------------------------------------------------------ parser and environment
class FixtureParser:
    """JOBS:a,b -> postings; ZERO -> []; NONJOB -> [] classified non-job; BOOM -> exception."""

    def __init__(self, source):
        self.source, self.calls = source, []

    def __call__(self, message):
        self.calls.append(message["email_message_id"])
        text = message["text"]
        if "BOOM" in text:
            raise ValueError("synthetic parser failure")
        found = re.search(r"JOBS:([\w,]+)", text)
        if not found:
            return []
        return [dict(source=self.source, title="Data Engineer", company_name=f"Employer {key}",
                     location="Remote", source_job_id=key, apply_url=f"https://jobs.fixture.invalid/{key}")
                for key in found[1].split(",")]

    def observability_diagnostics(self, message, jobs):
        if not jobs and "NONJOB" in message.get("text", ""):
            return ParserDiagnostics("confirmed_non_job", 0, 0)
        return ParserDiagnostics()


def source(source_id, name, account_env="YAHOO_EMAIL", **extra):
    return dict(source_id=source_id, source_name=source_id, mailbox_folder=name, username_env=account_env,
                password_env="PASSWORD", **extra)


@contextmanager
def ingestion_env(server, parsers):
    with TemporaryDirectory() as directory, \
         patch.object(database, "DATA_DIR", Path(directory)), \
         patch.object(database, "DATABASE_PATH", Path(directory) / "jobs.duckdb"), \
         patch.object(yahoo_imap.imaplib, "IMAP4_SSL", server), \
         patch.object(yahoo_imap, "load_credentials",
                      lambda username_env, password_env: (username_env.lower() + "@fixture.invalid", "x")), \
         patch.object(ingest_all, "load_dotenv", lambda *a, **k: None), \
         patch.dict(ingest_all.PARSERS, parsers):
        database.initialize_database()
        yield


def run_all(sources):
    """One execution: counters and the attempted canonical keys are shared by its routes."""
    counters = ingest_all.new_ingestion_counters()
    attempted: set = set()
    results = [ingest_all.ingest_source(s, counters=counters, attempted_keys=attempted) for s in sources]
    return counters, results


def rows():
    with database.get_connection() as connection:
        return connection.execute("SELECT source, source_job_id, email_message_id FROM raw_jobs ORDER BY 1, 2, 3"
                                  ).fetchall()


def markers():
    with database.get_connection() as connection:
        return {row[0] for row in connection.execute("SELECT email_message_id FROM processed_emails").fetchall()}


def mark(source_id, mid, folder_name="jobs/Linkedin"):
    database.mark_email_processed(source=source_id, email_metadata=dict(
        email_message_id=f"<{mid}@fixture.invalid>", folder=folder_name, subject="Job alert"))


ACC = "yahoo_email@fixture.invalid"


# ------------------------------------------------------------------ 1, 2, 7, 17: folder coverage
def test_1_2_7_17_every_enabled_folder_is_covered_and_disabled_ones_are_untouched():
    linkedin = [mail(f"li{n}", 3, f"JOBS:li{n}") for n in range(3)]
    indeed = [mail(f"in{n}", 2, f"JOBS:in{n}") for n in range(2)]
    server = Server(dict([folder(ACC, "jobs/Linkedin", linkedin), folder(ACC, "jobs/Indeed", indeed),
                          folder(ACC, "jobs/Broken", [mail("br0", 1, "JOBS:br0")]),
                          folder(ACC, "jobs/Disabled", [mail("ds0", 1, "JOBS:ds0")])]),
                    fail_select={"jobs/Broken"})
    config = {"sources": [source("linkedin", "jobs/Linkedin"), source("indeed", "jobs/Indeed"),
                          source("glassdoor", "jobs/Broken"),
                          dict(source("bebee", "jobs/Disabled"), enabled=False)]}
    parsers = {s: FixtureParser(s) for s in ("linkedin", "indeed", "glassdoor", "bebee")}
    with ingestion_env(server, parsers), patch("src.config_loader.load_yaml", return_value=config):
        from src.config_loader import load_sources
        counters, results = run_all(load_sources())
        selected = {entry[2] for entry in server.ops("select")}
        assert selected == {"jobs/Linkedin", "jobs/Indeed", "jobs/Broken"}      # disabled never opened
        assert parsers["bebee"].calls == []
        assert len(rows()) == 5                                                 # both healthy folders complete
        assert counters["enabled_folders"] == 3 and counters["folders_inspected"] == 2
        assert counters["folders_failed"] == 1 and counters["markers_written"] == 5


# ------------------------------------------------------------------ 3, 4, 5, 21: processed state
def test_3_4_5_21_processed_state_is_independent_of_read_flags_and_avoids_body_downloads():
    mails = [mail("old_processed_unread", 5, "JOBS:a", seen=False),
             mail("new_read", 4, "JOBS:b", seen=True),
             mail("new_unread", 3, "JOBS:c", seen=False)]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]))
    parser = FixtureParser("linkedin")
    with ingestion_env(server, {"linkedin": parser}):
        mark("linkedin", "old_processed_unread")
        counters, results = run_all([source("linkedin", "jobs/Linkedin")])
        # The processed unread email was recognised from headers alone.
        assert [entry[2] for entry in server.ops("body")] == ["new_read", "new_unread"]
        assert parser.calls == ["<new_read@fixture.invalid>", "<new_unread@fixture.invalid>"]
        assert results == [(2, 0, 1)] and counters["previously_processed_skipped"] == 1
        # 21: a second run over the unchanged, fully processed inventory downloads and parses nothing.
        server.log.clear()
        parser.calls.clear()
        counters, results = run_all([source("linkedin", "jobs/Linkedin")])
        assert server.ops("body") == [] and parser.calls == []
        assert counters["metadata_fetches"] == 3 and counters["bodies_downloaded"] == 0
        assert results == [(0, 0, 3)]
        assert not any(entry[0] == "store" for entry in server.log)


# ------------------------------------------------------------------ 6, 8, 9: completeness and order
def test_6_8_9_more_than_the_old_limit_chronological_and_bounded():
    # 60 eligible messages, stored out of chronological order in the folder.
    mails = [mail(f"m{n:02d}", 10, f"JOBS:m{n:02d}", minutes=(n * 37) % 60 * 10 + n) for n in range(60)]
    arrival = mail("late_arrival", 0, "JOBS:late")
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]),
                    arrive_on_first_body=[((ACC, "jobs/Linkedin"), arrival)])
    parser = FixtureParser("linkedin")
    inventory = list(mails)                                    # before the mid-run arrival
    with ingestion_env(server, {"linkedin": parser}):
        counters, results = run_all([source("linkedin", "jobs/Linkedin")])
        assert results == [(60, 0, 0)] and counters["eligible_left_unprocessed"] == 0
        expected = [f"<{m.mid}@fixture.invalid>" for m in sorted(inventory, key=lambda m: m.received)]
        assert parser.calls == expected                        # oldest first
        assert "<late_arrival@fixture.invalid>" not in parser.calls   # finite inventory
        counters, results = run_all([source("linkedin", "jobs/Linkedin")])
        assert parser.calls[-1] == "<late_arrival@fixture.invalid>" and results == [(1, 0, 60)]


def test_lookback_window_bounds_the_daily_inventory():
    mails = [mail("inside", 13, "JOBS:inside"), mail("outside", 16, "JOBS:outside")]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]))
    parser = FixtureParser("linkedin")
    with ingestion_env(server, {"linkedin": parser}):
        counters, _ = run_all([source("linkedin", "jobs/Linkedin")])
        assert parser.calls == ["<inside@fixture.invalid>"]                     # historical mail is P19
        assert counters["eligible_discovered"] == 1
        run_all([source("linkedin", "jobs/Linkedin", lookback_days=20)])        # configurable window
        assert parser.calls[-1] == "<outside@fixture.invalid>"
    assert ingest_all.ingestion_lookback_days({}) == 14
    with patch.dict("os.environ", {ingest_all.LOOKBACK_DAYS_ENV: "30"}):
        assert ingest_all.ingestion_lookback_days({}) == 30
    with patch.dict("os.environ", {ingest_all.LOOKBACK_DAYS_ENV: "nonsense"}):
        assert ingest_all.ingestion_lookback_days({}) == 14


def test_the_old_read_limit_environment_variable_no_longer_constrains_daily_ingestion():
    mails = [mail(f"m{n}", 2, f"JOBS:m{n}") for n in range(5)]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]))
    with ingestion_env(server, {"linkedin": FixtureParser("linkedin")}), \
         patch.dict("os.environ", {"YAHOO_EMAIL_READ_LIMIT": "2"}):
        counters, results = run_all([source("linkedin", "jobs/Linkedin")])
        assert results == [(5, 0, 0)] and counters["folders_incomplete"] == 0


# ------------------------------------------------------------------ 10-13: completion semantics
def test_10_to_13_outcomes_are_distinguished_and_only_successes_are_marked():
    mails = [mail("positive", 6, "JOBS:p1"), mail("duplicate_only", 5, "JOBS:p1"),
             mail("zero", 4, "nothing recognisable"), mail("nonjob", 3, "NONJOB newsletter"),
             mail("boom", 2, "BOOM")]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]))
    parser = FixtureParser("linkedin")
    with ingestion_env(server, {"linkedin": parser}):
        # The duplicate-only email's record is already stored (same source email identity).
        database.insert_jobs(jobs=parser(dict(email_message_id="x", text="JOBS:p1")),
                             email_metadata=dict(email_message_id="<duplicate_only@fixture.invalid>"))
        counters, _ = run_all([source("linkedin", "jobs/Linkedin")])
        assert markers() == {"<positive@fixture.invalid>", "<duplicate_only@fixture.invalid>"}
        assert (counters["positive_extractions"], counters["duplicate_only_extractions"]) == (1, 1)
        assert (counters["uncertain_zero_output"], counters["confirmed_non_job"]) == (1, 1)
        assert counters["parsing_failures"] == 1 and counters["eligible_left_unprocessed"] == 3
        assert len(rows()) == 2                                                  # no duplicate row
        # 11: uncertain zero-output (and failures) are retried in a later run, never suppressed.
        parser.calls.clear()
        run_all([source("linkedin", "jobs/Linkedin")])
        assert set(parser.calls) == {"<zero@fixture.invalid>", "<nonjob@fixture.invalid>",
                                     "<boom@fixture.invalid>"}


# ------------------------------------------------------------------ 14, 15, 16: interruptions
def test_14_interruption_before_insertion_preserves_retry():
    mails = [mail("first", 3, "JOBS:f1"), mail("second", 2, "JOBS:s1")]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]))
    with ingestion_env(server, {"linkedin": FixtureParser("linkedin")}):
        original = database.insert_jobs

        def interrupted(jobs, email_metadata, **kwargs):
            if "second" in email_metadata["email_message_id"]:
                raise KeyboardInterrupt("simulated interruption after parsing, before insertion")
            return original(jobs=jobs, email_metadata=email_metadata, **kwargs)
        with patch.object(ingest_all, "insert_jobs", interrupted), pytest.raises(KeyboardInterrupt):
            run_all([source("linkedin", "jobs/Linkedin")])
        assert markers() == {"<first@fixture.invalid>"}                         # progress persisted
        counters, results = run_all([source("linkedin", "jobs/Linkedin")])
        assert results == [(1, 0, 1)] and len(rows()) == 2


def test_15_interruption_after_insertion_before_marker_creates_no_duplicates():
    mails = [mail("only", 2, "JOBS:o1,o2")]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]))
    with ingestion_env(server, {"linkedin": FixtureParser("linkedin")}):
        with patch.object(ingest_all, "mark_email_processed",
                          side_effect=KeyboardInterrupt("after insertion, before marker")), \
             pytest.raises(KeyboardInterrupt):
            run_all([source("linkedin", "jobs/Linkedin")])
        assert len(rows()) == 2 and markers() == set()
        counters, results = run_all([source("linkedin", "jobs/Linkedin")])
        assert results == [(0, 2, 0)] and len(rows()) == 2 and counters["duplicate_only_extractions"] == 1
        assert markers() == {"<only@fixture.invalid>"}


def test_interruption_before_body_retrieval_and_between_folders():
    first = [mail("a1", 3, "JOBS:a1"), mail("a2", 2, "JOBS:a2")]
    second = [mail("b1", 2, "JOBS:b1")]
    server = Server(dict([folder(ACC, "jobs/Linkedin", first), folder(ACC, "jobs/Indeed", second)]),
                    interrupt_body={"b1"})
    with ingestion_env(server, {"linkedin": FixtureParser("linkedin"), "indeed": FixtureParser("indeed")}):
        with pytest.raises(KeyboardInterrupt):
            run_all([source("linkedin", "jobs/Linkedin"), source("indeed", "jobs/Indeed")])
        assert markers() == {"<a1@fixture.invalid>", "<a2@fixture.invalid>"}   # first folder kept
        server.interrupt_body.clear()
        counters, results = run_all([source("linkedin", "jobs/Linkedin"), source("indeed", "jobs/Indeed")])
        assert results == [(0, 0, 2), (1, 0, 0)] and len(rows()) == 3


def test_16_failed_older_email_stays_eligible_while_newer_ones_succeed():
    mails = [mail("older_fails", 5, "BOOM"), mail("newer", 2, "JOBS:n1")]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]))
    parser = FixtureParser("linkedin")
    with ingestion_env(server, {"linkedin": parser}):
        run_all([source("linkedin", "jobs/Linkedin")])
        assert markers() == {"<newer@fixture.invalid>"}
        mails[0].body = "JOBS:o1"                                   # e.g. after a parser fix
        counters, results = run_all([source("linkedin", "jobs/Linkedin")])
        assert results == [(1, 0, 1)] and markers() == {"<newer@fixture.invalid>", "<older_fails@fixture.invalid>"}


def test_lost_connection_keeps_retrieved_work_and_reports_incomplete_coverage():
    mails = [mail(f"c{n}", 5 - n, f"JOBS:c{n}") for n in range(4)]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]), abort_body={"c2"}, fail_body={"c1"})
    with ingestion_env(server, {"linkedin": FixtureParser("linkedin")}):
        counters, results = run_all([source("linkedin", "jobs/Linkedin")])
        assert markers() == {"<c0@fixture.invalid>"}
        assert counters["folders_incomplete"] == 1 and counters["retrieval_failures"] == 3
        assert counters["eligible_left_unprocessed"] == 3
        server.abort_body.clear()
        server.fail_body.clear()
        counters, results = run_all([source("linkedin", "jobs/Linkedin")])
        assert results == [(3, 0, 1)] and counters["folders_incomplete"] == 0


# ------------------------------------------------------------------ 18, 19: UID scope
def test_18_19_equal_uids_and_uidvalidity_changes_cannot_skip_messages():
    linkedin = [mail("li_same_uid", 3, "JOBS:l1", uid=7)]
    indeed = [mail("in_same_uid", 3, "JOBS:i1", uid=7)]
    other_account = [mail("acct2_same_uid", 3, "JOBS:x1", uid=7)]
    server = Server(dict([folder(ACC, "jobs/Linkedin", linkedin), folder(ACC, "jobs/Indeed", indeed),
                          folder("second_email@fixture.invalid", "jobs/Linkedin", other_account)]))
    sources = [source("linkedin", "jobs/Linkedin"), source("indeed", "jobs/Indeed"),
               source("linkedin", "jobs/Linkedin", account_env="SECOND_EMAIL")]
    with ingestion_env(server, {"linkedin": FixtureParser("linkedin"), "indeed": FixtureParser("indeed")}):
        counters, results = run_all(sources)
        assert results == [(1, 0, 0), (1, 0, 0), (1, 0, 0)]       # equal UIDs, three distinct emails
        # UIDVALIDITY changes and UIDs are renumbered: identity is the Message-ID, not the UID.
        server.uidvalidity[(ACC, "jobs/Linkedin")] = 99
        linkedin[0].uid = 1
        linkedin.append(mail("li_new", 1, "JOBS:l2", uid=2))
        counters, results = run_all(sources[:1])
        assert results == [(1, 0, 1)]


# ------------------------------------------------------------------ 20: counters reconcile
def test_20_counters_reconcile_with_actual_operations():
    mails = [mail("p", 6, "JOBS:p"), mail("z", 5, "ZERO"), mail("b", 4, "BOOM"), mail("f", 3, "JOBS:f"),
             mail("done", 2, "JOBS:d")]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]), fail_body={"f"})
    parser = FixtureParser("linkedin")
    with ingestion_env(server, {"linkedin": parser}):
        mark("linkedin", "done")
        counters, _ = run_all([source("linkedin", "jobs/Linkedin")])
        assert counters["metadata_fetches"] == len(server.ops("header")) == 5
        assert counters["bodies_downloaded"] == len(server.ops("body")) - 1 == 3     # one fetch failed
        assert counters["emails_parsed"] == len(parser.calls) == 3
        assert counters["markers_written"] == len(markers()) - 1 == 1
        assert counters["new_records_inserted"] == len(rows()) == 1
        assert counters["eligible_discovered"] == (counters["previously_processed_skipped"]
                                                   + counters["markers_written"]
                                                   + counters["eligible_left_unprocessed"])
        assert counters["eligible_left_unprocessed"] == (counters["uncertain_zero_output"]
                                                         + counters["parsing_failures"]
                                                         + counters["retrieval_failures"])
        line = ingest_all.ingestion_accounting_line(counters)
        assert all(f"{key}=" in line for key in ingest_all.INGESTION_COUNTERS)


def test_body_that_does_not_match_its_headers_is_not_parsed():
    mails = [mail("first", 3, "JOBS:a"), mail("second", 2, "JOBS:b")]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]))
    parser = FixtureParser("linkedin")
    with ingestion_env(server, {"linkedin": parser}):
        original = Session.fetch

        def shifted(self, number, items):
            # A concurrent expunge renumbers the folder between inventory and download.
            if items == yahoo_imap.BODY_FETCH_ITEMS and number == b"1":
                number = b"2"
            return original(self, number, items)
        with patch.object(Session, "fetch", shifted):
            counters, _ = run_all([source("linkedin", "jobs/Linkedin")])
        assert parser.calls == ["<second@fixture.invalid>"] and counters["retrieval_failures"] == 1
        assert markers() == {"<second@fixture.invalid>"}


# ------------------------------------------------------------------ 23: P20 routes
def test_23_secondary_mailbox_routes_stay_disabled():
    from src.config_loader import load_sources
    secondary = [s for s in load_sources() if s.get("username_env", "YAHOO_EMAIL") != "YAHOO_EMAIL"]
    assert secondary == []
    import yaml
    configured = yaml.safe_load(Path("config/sources.yml").read_text())["sources"]
    assert all(not s.get("enabled", True) for s in configured
               if s.get("username_env", "YAHOO_EMAIL") != "YAHOO_EMAIL")


# ------------------------------------------------------------------ 24: P16 scoring independence
def test_24_scoring_alone_never_reads_email():
    from src.test_p16_independent_budgets import no_scores, scoring_only
    from src.ui import daily_workflow_service as service
    with scoring_only(), \
         patch.object(service, "run_email_ingestion", side_effect=AssertionError("scoring must not ingest")), \
         patch.object(service, "ingest_source", side_effect=AssertionError("scoring must not ingest")), \
         patch.object(yahoo_imap.imaplib, "IMAP4_SSL", side_effect=AssertionError("no mailbox access")), \
         patch.object(service, "capture_stdout_lines", return_value=(no_scores(), ())) as scoring:
        service.run_unscored_job_backlog(resume_hash="resume", limit=20, minimum_rule_score=0)
    assert scoring.call_count == 1


def test_a_failed_logout_after_a_complete_folder_is_not_incomplete():
    mails = [mail("x1", 2, "JOBS:x1")]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]))
    with ingestion_env(server, {"linkedin": FixtureParser("linkedin")}), \
         patch.object(Session, "__exit__", side_effect=OSError("logout failed")):
        counters, results = run_all([source("linkedin", "jobs/Linkedin")])
        assert results == [(1, 0, 0)] and counters["folders_incomplete"] == 0


# ================================================================== revision 2: unfinished email work
from src import pending_emails  # noqa: E402

FP = {"value": "parser-v1"}


@contextmanager
def r2_env(server, parsers, *, account=None):
    """Controlled clock (CLOCK['days'] after NOW) and parser fingerprint (FP['value'])."""
    login = account or (lambda username_env, password_env: (username_env.lower() + "@fixture.invalid", "x"))
    with ingestion_env(server, parsers), \
         patch.object(ingest_all, "utc_now", lambda: NOW + timedelta(days=CLOCK["days"])), \
         patch.object(pending_emails, "parser_fingerprint", lambda parser: FP["value"]), \
         patch.object(yahoo_imap, "load_credentials", lambda **kw: login(**kw)):
        yield


CLOCK = {"days": 0}


@pytest.fixture(autouse=True)
def _reset_clock():
    CLOCK["days"], FP["value"] = 0, "parser-v1"
    yield


def pending_rows():
    with database.get_connection() as connection:
        return [dict(zip(pending_emails.COLUMNS, row)) for row in connection.execute(
            f"SELECT {', '.join(pending_emails.COLUMNS)} FROM pending_emails ORDER BY first_discovered_at").fetchall()]


def row_for(mid):
    wanted = f"<{mid}@fixture.invalid>"
    return next((r for r in pending_rows() if r["email_message_id"] == wanted), None)


LI = [source("linkedin", "jobs/Linkedin")]


def test_r2_unfinished_email_survives_the_discovery_window():
    failing, newer, never = mail("discovered_failed", 13, "BOOM"), mail("newer_ok", 2, "JOBS:n1"), \
        mail("never_discovered_old", 20, "JOBS:old")
    server = Server(dict([folder(ACC, "jobs/Linkedin", [never, failing, newer])]))
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}):
        run_all(LI)
        assert markers() == {"<newer_ok@fixture.invalid>"}
        assert row_for("discovered_failed")["last_outcome"] == "parsing_failed"
        CLOCK["days"] = 3                                    # now 16 days old: outside the window
        failing.body, FP["value"] = "JOBS:f1", "parser-v2"   # the parser was fixed
        parser.calls.clear()
        counters, _ = run_all(LI)
        assert parser.calls == ["<discovered_failed@fixture.invalid>"]
        assert "<discovered_failed@fixture.invalid>" in markers() and pending_rows() == []
        assert counters["pending_due"] == 1 and counters["outstanding_unfinished"] == 0
        assert "<never_discovered_old@fixture.invalid>" not in parser.calls        # P19 stays excluded


def test_r2_header_failure_near_the_window_end_is_never_lost():
    late = mail("header_fails", 13, "JOBS:h1")
    server = Server(dict([folder(ACC, "jobs/Linkedin", [late])]), fail_header={"header_fails"})
    with r2_env(server, {"linkedin": FixtureParser("linkedin")}):
        counters, _ = run_all(LI)
        provisional, = pending_rows()
        assert provisional["email_key"] is None and provisional["uid"] == late.uid
        assert provisional["last_outcome"] == "retrieval_failed" and counters["folders_retrieval_incomplete"] == 1
        CLOCK["days"] = 5                                    # 18 days old
        server.fail_header.clear()
        counters, results = run_all(LI)
        assert results == [(1, 0, 0)] and markers() == {"<header_fails@fixture.invalid>"}
        assert pending_rows() == [] and counters["pending_due"] == 1


def test_r2_interruption_after_inventory_persistence_before_headers_preserves_work():
    mails = [mail("i1", 12, "JOBS:i1"), mail("i2", 11, "JOBS:i2")]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]))
    with r2_env(server, {"linkedin": FixtureParser("linkedin")}):
        with patch.object(yahoo_imap, "_fetch_headers", side_effect=KeyboardInterrupt("before headers")), \
             pytest.raises(KeyboardInterrupt):
            run_all(LI)
        assert len(pending_rows()) == 2 and all(r["email_key"] is None for r in pending_rows())
        CLOCK["days"] = 10                                   # both are now outside the window
        counters, results = run_all(LI)
        assert results == [(2, 0, 0)] and pending_rows() == []


def test_r2_provisional_locator_is_never_reused_across_uidvalidity_or_account():
    target = mail("unknown_identity", 13, "JOBS:t1", uid=5)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [target])]), fail_header={"unknown_identity"})
    parser = FixtureParser("linkedin")
    login = {"address": ACC}
    with r2_env(server, {"linkedin": parser},
                account=lambda username_env, password_env: (login["address"], "x")):
        run_all(LI)
        CLOCK["days"] = 4
        # The folder is rebuilt: new UIDVALIDITY and an unrelated email now holds UID 5.
        server.uidvalidity[(ACC, "jobs/Linkedin")] = 2
        server.folders[(ACC, "jobs/Linkedin")] = [mail("unrelated", 15, "JOBS:u1", uid=5)]
        server.fail_header.clear()
        server.log.clear()
        counters, _ = run_all(LI)
        assert parser.calls == [] and markers() == set()               # nothing guessed or attributed
        assert not any(len(e) > 2 and e[2] == "unrelated" for e in server.log if e[0] in {"header", "body"})
        assert counters["pending_unresolved"] == 1 and counters["outstanding_unfinished"] == 1
        provisional, = pending_rows()                                   # visible, not discarded
        assert provisional["email_key"] is None and provisional["uidvalidity"] == 1
        # The same route now logs into a different mailbox with the original epoch:
        # the locator belongs to the first account and is never trusted.
        other = "other@fixture.invalid"
        server.folders[(other, "jobs/Linkedin")] = [mail("other_account_uid5", 20, "JOBS:o1", uid=5)]
        login["address"] = other
        server.log.clear()
        counters, _ = run_all(LI)
        assert parser.calls == [] and counters["pending_unresolved"] == 1
        assert not any(e[0] in {"header", "body"} for e in server.log)
        assert len(pending_rows()) == 1


def test_r2_rediscovery_does_not_reset_retry_metadata():
    m = mail("retry_meta", 5, "BOOM")
    server = Server(dict([folder(ACC, "jobs/Linkedin", [m])]))
    with r2_env(server, {"linkedin": FixtureParser("linkedin")}):
        run_all(LI)
        first = row_for("retry_meta")
        assert (first["attempts"], first["last_outcome"], first["parser_fingerprint"]) == (1, "parsing_failed", "parser-v1")
        CLOCK["days"] = 1
        server.fail_header.add("retry_meta")                 # rediscovered, but the headers fail
        run_all(LI)
        again = row_for("retry_meta")
        assert again["first_discovered_at"] == first["first_discovered_at"]
        assert (again["attempts"], again["parser_fingerprint"]) == (1, "parser-v1")
        assert again["last_attempted_at"] == first["last_attempted_at"]
        assert again["last_outcome"] == "retrieval_failed"


def test_r2_older_uncertain_email_waits_for_parser_change_or_safety_interval():
    old = mail("uncertain", 13, "nothing recognisable")      # unchanged content throughout
    server = Server(dict([folder(ACC, "jobs/Linkedin", [old])]))
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}):
        run_all(LI)
        first = row_for("uncertain")
        assert first["last_outcome"] == "uncertain_zero_output" and first["attempts"] == 1
        # 3 days later, outside the window, same parser: not due -> no lookup, download or parse.
        CLOCK["days"] = 3
        parser.calls.clear()
        server.log.clear()
        counters, _ = run_all(LI)
        assert parser.calls == [] and server.ops("body") == [] and server.ops("uid_fetch_absent") == []
        assert not any(e[0] == "header" and e[2] == "uncertain" for e in server.log)
        assert counters["pending_waiting"] == 1 and row_for("uncertain")["last_attempted_at"] == first["last_attempted_at"]
        # A parser fingerprint change (same content, same clock) makes it due.
        FP["value"] = "parser-v2"
        counters, _ = run_all(LI)
        assert parser.calls == ["<uncertain@fixture.invalid>"] and counters["pending_due"] == 1
        second = row_for("uncertain")
        assert (second["attempts"], second["parser_fingerprint"]) == (2, "parser-v2")
        # Unchanged parser: waits; after 7 days since the last ACTUAL attempt: safety retry.
        CLOCK["days"] = 9
        parser.calls.clear()
        run_all(LI)
        assert parser.calls == []
        CLOCK["days"] = 10
        run_all(LI)
        assert parser.calls == ["<uncertain@fixture.invalid>"] and row_for("uncertain")["attempts"] == 3


def test_r2_retrieval_failures_outside_the_window_retry_every_run():
    m = mail("body_fails", 13, "JOBS:b1")
    server = Server(dict([folder(ACC, "jobs/Linkedin", [m])]), fail_body={"body_fails"})
    with r2_env(server, {"linkedin": FixtureParser("linkedin")}):
        run_all(LI)
        for day in (3, 4):
            CLOCK["days"] = day
            server.log.clear()
            run_all(LI)
            assert server.ops("body") == [("body", (ACC, "jobs/Linkedin"), "body_fails")]
        server.fail_body.clear()
        CLOCK["days"] = 5
        counters, results = run_all(LI)
        assert results == [(1, 0, 0)] and pending_rows() == []


def test_r2_failed_relocation_is_not_absence_and_a_missing_email_can_return():
    m = mail("wanderer", 13, "BOOM")
    server = Server(dict([folder(ACC, "jobs/Linkedin", [m])]))
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}):
        run_all(LI)
        CLOCK["days"] = 3
        FP["value"] = "parser-v2"                            # due, so a lookup is needed
        server.uidvalidity[(ACC, "jobs/Linkedin")] = 9       # its UID is no longer trustworthy
        server.fail_search = True
        counters, _ = run_all(LI)
        assert counters["relocation_failures"] == 1 and row_for("wanderer")["missing_since"] is None
        server.fail_search = False
        server.folders[(ACC, "jobs/Linkedin")] = []          # the email is really gone
        counters, _ = run_all(LI)
        assert counters["pending_missing"] == 1
        gone = row_for("wanderer")
        assert gone["missing_since"] is not None and counters["outstanding_unfinished"] == 1
        # It reappears under a new UID: found by Message-ID, identity verified, processed.
        m.uid, m.body = 42, "JOBS:w1"
        server.folders[(ACC, "jobs/Linkedin")] = [m]
        counters, results = run_all(LI)
        assert results == [(1, 0, 0)] and pending_rows() == [] and "<wanderer@fixture.invalid>" in markers()


def test_r2_stale_uid_pointing_at_another_email_is_rejected_then_relocated():
    target = mail("target", 13, "BOOM", uid=3)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [target])]))
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}):
        run_all(LI)
        CLOCK["days"], FP["value"] = 3, "parser-v2"
        impostor = mail("impostor", 20, "JOBS:imp", uid=3)   # same UIDVALIDITY, UID now reused
        target.uid, target.body = 8, "JOBS:t1"
        server.folders[(ACC, "jobs/Linkedin")] = [impostor, target]
        run_all(LI)
        assert parser.calls[-1] == "<target@fixture.invalid>" and "<impostor@fixture.invalid>" not in parser.calls
        assert pending_rows() == [] and "<impostor@fixture.invalid>" not in markers()


def test_r2_email_without_message_id_is_relocated_by_received_date_and_key():
    nameless = mail("", 13, "BOOM", uid=4)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [nameless, mail("decoy", 13, "JOBS:d", minutes=30)])]))
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}):
        run_all(LI)
        CLOCK["days"], FP["value"] = 3, "parser-v2"
        server.uidvalidity[(ACC, "jobs/Linkedin")] = 5       # force the received-date search
        nameless.uid, nameless.body = 77, "JOBS:nm"
        parser.calls.clear()
        run_all(LI)
        assert parser.calls == [""] and pending_rows() == []


def test_r2_inventory_and_relocation_never_process_an_email_twice():
    m = mail("both", 5, "BOOM", uid=1)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [m])]))
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}):
        run_all(LI)
        server.uidvalidity[(ACC, "jobs/Linkedin")] = 2       # its pending row's locator is stale
        m.uid = 9
        FP["value"] = "parser-v2"
        parser.calls.clear()
        server.log.clear()
        run_all(LI)                                          # still inside the window
        assert parser.calls == ["<both@fixture.invalid>"]
        assert len(server.ops("body")) == 1 and server.ops("uid_search")[1:] == []
        rows = pending_rows()
        assert len(rows) == 1 and (rows[0]["uidvalidity"], rows[0]["uid"]) == (2, 9)   # one record, updated


def test_r2_marker_and_pending_clear_are_atomic_and_existing_markers_win():
    m = mail("atomic", 5, "JOBS:a1")
    server = Server(dict([folder(ACC, "jobs/Linkedin", [m])]))
    with r2_env(server, {"linkedin": FixtureParser("linkedin")}):
        original = database.get_connection

        class FailingDelete:
            def __init__(self, inner):
                self.inner = inner

            def __enter__(self):
                self.connection = self.inner.__enter__()
                return self

            def __exit__(self, *exc):
                return self.inner.__exit__(*exc)

            def execute(self, sql, *args):
                if sql.startswith("DELETE FROM pending_emails"):
                    raise RuntimeError("simulated failure clearing pending work")
                return self.connection.execute(sql, *args)
        with patch.object(database, "get_connection", lambda: FailingDelete(original())), \
             pytest.raises(RuntimeError):
            run_all(LI)
        assert markers() == set() and len(pending_rows()) == 1 and len(rows()) == 1   # rolled back together
        counters, results = run_all(LI)
        assert results == [(0, 1, 0)] and len(rows()) == 1 and pending_rows() == []
        # An authoritative marker plus a stale pending row (e.g. left by an older
        # version): the row is cleared, never retried.
        key = database.create_email_key("linkedin", dict(email_message_id="<atomic@fixture.invalid>"))
        with database.get_connection() as connection:
            connection.execute(
                "INSERT INTO pending_emails (pending_key, email_key, source, account_env, account_binding,"
                " mailbox_folder, email_message_id, first_discovered_at, last_outcome) VALUES"
                " ('stale', ?, 'linkedin', 'YAHOO_EMAIL', 'unbound', 'jobs/Linkedin', ?, ?, 'parsing_failed')",
                [key, "<atomic@fixture.invalid>", NOW])
        assert len(pending_rows()) == 1
        CLOCK["days"] = 30
        run_all(LI)
        assert pending_rows() == []


def test_r2_disabled_route_rows_are_never_touched_and_resume_when_enabled():
    m = mail("dormant", 13, "BOOM")
    server = Server(dict([folder(ACC, "jobs/Linkedin", [m])]))
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}):
        run_all(LI)
        CLOCK["days"], FP["value"] = 3, "parser-v2"
        m.body = "JOBS:d1"
        config = {"sources": [dict(LI[0], enabled=False)]}
        with patch("src.config_loader.load_yaml", return_value=config):
            from src.config_loader import load_sources
            server.log.clear()
            run_all(load_sources())
            assert server.log == [] and len(pending_rows()) == 1
        counters, results = run_all(LI)                      # re-enabled
        assert results == [(1, 0, 0)] and pending_rows() == []


def test_r2_coverage_distinguishes_retrieval_gaps_from_complete_processing():
    mails = [mail("ok", 3, "JOBS:o1"), mail("body_fails", 2, "JOBS:b1")]
    server = Server(dict([folder(ACC, "jobs/Linkedin", mails)]), fail_body={"body_fails"})
    with r2_env(server, {"linkedin": FixtureParser("linkedin")}):
        counters, _ = run_all(LI)
        assert counters["folders_retrieval_incomplete"] == 1 and counters["folders_processing_complete"] == 0
        assert counters["outstanding_unfinished"] == 1
        server.fail_body.clear()
        counters, _ = run_all(LI)
        assert counters["folders_retrieval_incomplete"] == 0 and counters["folders_processing_complete"] == 1


def test_r2_initialization_is_idempotent_and_read_only_compatible(tmp_path):
    import duckdb
    path = tmp_path / "older.duckdb"
    with patch.object(database, "DATA_DIR", tmp_path), patch.object(database, "DATABASE_PATH", path):
        database.initialize_database()
        with database.get_connection() as connection:
            connection.execute("DROP TABLE pending_emails")              # a database from before revision 2
            connection.execute("INSERT INTO processed_emails (email_key, source) VALUES ('k', 'linkedin')")
        with duckdb.connect(str(path), read_only=True) as connection:
            assert not pending_emails.table_exists(connection)          # readers check, never write
        for _ in range(2):
            database.initialize_database()
        with database.get_connection() as connection:
            columns = [row[0] for row in connection.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = 'pending_emails'"
                " ORDER BY ordinal_position").fetchall()]
            assert connection.execute("SELECT count(*) FROM processed_emails").fetchone()[0] == 1
        assert tuple(columns) == pending_emails.COLUMNS


def test_r2_parser_fingerprint_is_deterministic_and_scoped():
    first = pending_emails.parser_fingerprint(ingest_all.PARSERS["levels"])
    assert first == pending_emails.parser_fingerprint(ingest_all.PARSERS["levels"])
    assert first != pending_emails.parser_fingerprint(ingest_all.PARSERS["linkedin"])
    # Levels imports the Built In parser: its fingerprint covers that shared helper module.
    files = [p.name for p in pending_emails._parser_module_closure({"src.parsers.levels"})]
    assert files == ["builtin.py", "levels.py"]
    # An unrelated module is not part of any fingerprint.
    assert "ingest_all.py" not in " ".join(files)


# ================================================================== revision 3: review corrections
from src.database import create_email_key  # noqa: E402


def _uidvalidity(value):
    original = Session.select

    def select(self, folder_name, readonly=False):
        status, data = original(self, folder_name, readonly)
        if status == "OK":
            self.untagged_responses = {} if value is None else {"UIDVALIDITY": list(value)}
        return status, data
    return patch.object(Session, "select", select)


BAD_UIDVALIDITY = {"missing": None, "malformed": [b"not-a-number"], "zero": [b"0"], "negative": [b"-4"],
                   "ambiguous": [b"7", b"8"]}


# ---------------------------------------------------------------- F1
@pytest.mark.parametrize("kind", list(BAD_UIDVALIDITY))
def test_r3_f1_unusable_uidvalidity_keeps_discovery_visible_and_never_guesses(kind):
    m = mail("no_scope", 13, "JOBS:ns", uid=4)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [m])]), fail_header={"no_scope"})
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}), _uidvalidity(BAD_UIDVALIDITY[kind]):
        counters, _ = run_all(LI)
        provisional, = pending_rows()                       # durable discovery before headers
        assert (provisional["email_key"], provisional["uidvalidity"]) == (None, None)
        assert counters["folders_uidvalidity_unavailable"] == 1 and counters["folders_retrieval_incomplete"] == 1
        assert counters["pending_unresolved"] == 0 and counters["outstanding_unfinished"] == 1
        CLOCK["days"] = 3                                   # outside the window
        server.fail_header.clear()
        server.log.clear()
        counters, _ = run_all(LI)
        # Never relocated by an unscoped UID, never guessed, never processed.
        assert parser.calls == [] and markers() == set()
        assert not any(e[0] in {"header", "body"} for e in server.log)
        assert counters["pending_unresolved"] == 1 and len(pending_rows()) == 1


def test_r3_f1_repeated_executions_do_not_merge_unscoped_records():
    m = mail("still_failing", 5, "JOBS:sf", uid=4)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [m])]), fail_header={"still_failing"})
    with r2_env(server, {"linkedin": FixtureParser("linkedin")}), _uidvalidity(None):
        first, _ = run_all(LI)
        second, _ = run_all(LI)
        # The earlier session's row is not matched by UID to this run's inventory: it is
        # reported unresolved (visible), while this session's own row is not.
        assert (first["pending_unresolved"], second["pending_unresolved"]) == (0, 1)
        assert second["outstanding_unfinished"] == 2
        rows = pending_rows()
        # Unscoped UIDs cannot be proven to be the same message across sessions:
        # each session's unresolved discovery stays separate (documented accumulation).
        assert len(rows) == 2 and all(r["email_key"] is None for r in rows)


def test_r3_f1_successful_headers_without_uidvalidity_establish_identity():
    ok, fails = mail("headers_ok", 5, "JOBS:ok"), mail("parses_badly", 4, "BOOM")
    server = Server(dict([folder(ACC, "jobs/Linkedin", [ok, fails])]))
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}), _uidvalidity(None):
        run_all(LI)
        assert "<headers_ok@fixture.invalid>" in markers()
        row, = pending_rows()                               # canonical, with no unscoped UID kept
        assert row["email_key"] is not None and (row["uidvalidity"], row["uid"]) == (None, None)
        # Outside the window, still without UIDVALIDITY: relocated by Message-ID, verified, completed.
        CLOCK["days"], FP["value"] = 12, "parser-v2"
        fails.body = "JOBS:fixed"
        counters, results = run_all(LI)
        assert results == [(1, 0, 0)] and pending_rows() == []


def test_r3_f1_restored_uidvalidity_never_promotes_an_old_unscoped_record():
    m = mail("restored", 5, "JOBS:rs", uid=4)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [m])]), fail_header={"restored"})
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}):
        with _uidvalidity(None):
            run_all(LI)
        old, = pending_rows()
        server.fail_header.clear()
        counters, results = run_all(LI)                     # valid UIDVALIDITY again, still in window
        assert results == [(1, 0, 0)]                       # processed through a NEW scoped locator
        remaining = pending_rows()
        assert [r["pending_key"] for r in remaining] == [old["pending_key"]]
        assert remaining[0]["email_key"] is None            # not promoted, not guessed
        assert counters["pending_unresolved"] == 1


# ---------------------------------------------------------------- F2
def _respond(kind, target_uid, other, items):
    original = Session.uid

    def uid(self, command, *args):
        if command.upper() == "FETCH" and int(args[0]) == target_uid and args[1] == items:
            meta = {"different": f"1 (UID {other.uid} BODY[] {{1}}",
                    "missing": "1 (INTERNALDATE \"01-Dec-2026 00:00:00 +0000\" BODY[] {1}",
                    "ambiguous": f"1 (UID {target_uid} UID {other.uid} BODY[] {{1}}"}[kind]
            data = other.raw(headers_only=items == yahoo_imap.HEADER_FETCH_ITEMS)
            return "OK", [(meta.encode(), data), b")"]
        return original(self, command, *args)
    return patch.object(Session, "uid", uid)


@pytest.mark.parametrize("kind", ["different", "missing", "ambiguous"])
def test_r3_f2_unattributable_header_response_preserves_the_requested_work(kind):
    target, other = mail("requested", 13, "BOOM", uid=5), mail("someone_else", 20, "JOBS:se", uid=9)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [target, other])]), fail_header={"requested"})
    with r2_env(server, {"linkedin": FixtureParser("linkedin")}):
        run_all(LI)
        database.mark_email_processed(source="linkedin", email_metadata=dict(
            email_message_id="<someone_else@fixture.invalid>", folder="jobs/Linkedin"))
        CLOCK["days"] = 3
        server.fail_header.clear()
        with _respond(kind, 5, other, yahoo_imap.HEADER_FETCH_ITEMS):
            counters, _ = run_all(LI)
        row, = pending_rows()
        assert (row["uid"], row["email_key"]) == (5, None)              # untouched, still provisional
        assert counters["relocation_failures"] == 1 and counters["folders_retrieval_incomplete"] == 1


@pytest.mark.parametrize("kind", ["different", "missing", "ambiguous"])
def test_r3_f2_unattributable_body_response_is_a_retrieval_failure(kind):
    target, other = mail("wanted", 3, "JOBS:w1", uid=5), mail("intruder", 30, "JOBS:in", uid=9)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [target, other])]))
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}), _respond(kind, 5, other, yahoo_imap.BODY_FETCH_ITEMS):
        counters, _ = run_all(LI)
        assert parser.calls == [] and markers() == set() and rows() == []   # nothing attributed
        assert counters["retrieval_failures"] == 1 and row_for("wanted")["last_outcome"] == "retrieval_failed"


# ---------------------------------------------------------------- F3
@pytest.mark.parametrize("body,parses,marked", [("nothing recognisable", 1, False), ("BOOM", 1, False),
                                                ("JOBS:dup1", 1, True)])
def test_r3_f3_duplicate_physical_copies_are_attempted_once(body, parses, marked):
    copy_a, copy_b = mail("duplicate", 3, body, uid=1), mail("duplicate", 3, body, uid=2, minutes=1)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [copy_a, copy_b])]))
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}):
        counters, results = run_all(LI)
        assert len(server.ops("header")) == 2 and len(server.ops("body")) == 1 and len(parser.calls) == parses
        assert counters["duplicate_physical_messages"] == 1 and counters["eligible_discovered"] == 2
        assert ("<duplicate@fixture.invalid>" in markers()) is marked
        assert counters["eligible_discovered"] == (counters["previously_processed_skipped"]
                                                   + counters["duplicate_physical_messages"]
                                                   + counters["markers_written"]
                                                   + counters["eligible_left_unprocessed"])
        if not marked:
            row, = pending_rows()                            # one unfinished canonical email
            assert row["attempts"] == 1 and row["uid"] == copy_b.uid      # the earliest copy (uid 2)


def test_r3_f3_retrieval_failure_on_the_selected_copy_does_not_try_the_other():
    copy_a, copy_b = mail("dup_fail", 3, "JOBS:df", uid=1, minutes=1), mail("dup_fail", 3, "JOBS:df", uid=2)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [copy_a, copy_b])]), fail_body={"dup_fail"})
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}):
        counters, _ = run_all(LI)
        assert len(server.ops("body")) == 1 and parser.calls == [] and counters["retrieval_failures"] == 1
        assert len(pending_rows()) == 1                     # unfinished for the next execution
        server.fail_body.clear()
        counters, results = run_all(LI)
        assert results == [(1, 0, 0)] and len(server.ops("body")) == 2 and pending_rows() == []


def test_r3_f3_cross_folder_copies_are_attempted_once_per_execution():
    inbox, archive = mail("copied", 3, "BOOM", uid=3), mail("copied", 3, "BOOM", uid=7)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [inbox]), folder(ACC, "jobs/LinkedinArchive", [archive])]))
    parser = FixtureParser("linkedin")
    routes = [source("linkedin", "jobs/Linkedin"), source("linkedin", "jobs/LinkedinArchive")]
    with r2_env(server, {"linkedin": parser}):
        counters, _ = run_all(routes)
        assert len(parser.calls) == 1 and len(server.ops("body")) == 1
        assert counters["duplicate_physical_messages"] == 1
        row, = pending_rows()
        assert (row["mailbox_folder"], row["uid"]) == ("jobs/Linkedin", 3)


def test_r3_f3_inventory_copy_and_relocation_do_not_double_attempt():
    old = mail("same_email", 13, "BOOM", uid=1)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [old])]))
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}):
        run_all(LI)
        CLOCK["days"], FP["value"] = 3, "parser-v2"         # the old record is due for relocation
        server.folders[(ACC, "jobs/Linkedin")].append(mail("same_email", 1, "BOOM", uid=2))   # a fresh copy
        parser.calls.clear()
        server.log.clear()
        counters, _ = run_all(LI)
        assert len(parser.calls) == 1 and len(server.ops("body")) == 1
        assert server.ops("uid_search")[1:] == []           # no relocation search for it


# ---------------------------------------------------------------- F4
def test_r3_f4_failed_relocation_reports_incomplete_coverage_in_the_workflow_log():
    old, recent = mail("needs_relocation", 13, "BOOM"), mail("recent", 1, "JOBS:r1")
    server = Server(dict([folder(ACC, "jobs/Linkedin", [old, recent])]))
    with r2_env(server, {"linkedin": FixtureParser("linkedin")}):
        run_all(LI)
        CLOCK["days"], FP["value"] = 3, "parser-v2"
        server.uidvalidity[(ACC, "jobs/Linkedin")] = 9
        server.fail_search = True
        from src.ui import daily_workflow_service as service
        with patch.object(service, "load_sources", return_value=LI), \
             patch.object(service, "score_all_jobs", return_value=[]), \
             patch.object(service, "refresh_job_matches", return_value=None):
            summary = service.run_email_ingestion()
        counters = summary.accounting
        assert counters["relocation_failures"] == 1 and counters["folders_retrieval_incomplete"] == 1
        assert (counters["pending_missing"], counters["pending_waiting"], counters["pending_unresolved"]) == (0, 0, 0)
        assert counters["outstanding_unfinished"] == 1 and row_for("needs_relocation")["missing_since"] is None
        assert any(line.startswith("Mailbox coverage: INCOMPLETE") for line in summary.log_lines)


# ---------------------------------------------------------------- F5
def test_r3_f5_two_sources_sharing_a_folder_keep_separate_records():
    shared = mail("shared_folder_mail", 13, "BOOM", uid=4)
    server = Server(dict([folder(ACC, "jobs/Shared", [shared])]), fail_header={"shared_folder_mail"})
    a, b = source("linkedin", "jobs/Shared"), source("indeed", "jobs/Shared")
    with r2_env(server, {"linkedin": FixtureParser("linkedin"), "indeed": FixtureParser("indeed")}):
        run_all([a])
        server.fail_header.clear()
        run_all([b])
        rows = {r["source"]: r for r in pending_rows()}
        assert set(rows) == {"linkedin", "indeed"}
        assert rows["linkedin"]["email_key"] is None        # route A's record untouched by route B
        assert rows["indeed"]["email_key"] == create_email_key(
            "indeed", dict(email_message_id="<shared_folder_mail@fixture.invalid>"))
        shared.body = "JOBS:sh"
        run_all([a])                                        # route A completes its own record later
        assert {r["source"] for r in pending_rows()} == {"indeed"}   # route B's record untouched


def test_r3_f5_same_canonical_email_in_another_folder_keeps_its_folder():
    first, copy = mail("copied", 13, "BOOM", uid=3), mail("copied", 13, "BOOM", uid=7)
    server = Server(dict([folder(ACC, "jobs/Linkedin", [first]), folder(ACC, "jobs/LinkedinArchive", [copy])]))
    routes = [source("linkedin", "jobs/Linkedin"), source("linkedin", "jobs/LinkedinArchive")]
    with r2_env(server, {"linkedin": FixtureParser("linkedin")}):
        run_all(routes[:1])
        run_all(routes[1:])                                 # separate execution, other folder
        row, = pending_rows()
        assert (row["mailbox_folder"], row["uid"]) == ("jobs/Linkedin", 3)
        # Completion through the other folder's copy clears the canonical work transactionally.
        copy.body = "JOBS:c1"
        FP["value"] = "parser-v2"
        run_all(routes[1:])
        assert pending_rows() == [] and "<copied@fixture.invalid>" in markers()


def test_r3_f5_shipped_configuration_reachability():
    from src.config_loader import load_sources
    enabled = load_sources()
    pairs = [(s.get("username_env", "YAHOO_EMAIL"), s["mailbox_folder"].casefold()) for s in enabled]
    folders_by_source: dict = {}
    for s in enabled:
        folders_by_source.setdefault(s["source_id"], set()).add(s["mailbox_folder"].casefold())
    assert len(set(pairs)) == len(pairs) and all(len(v) == 1 for v in folders_by_source.values())


# ---------------------------------------------------------------- F6
def test_r3_f6_store_initializes_once_and_processed_path_issues_one_delete():
    m = mail("init_once", 3, "JOBS:io")
    server = Server(dict([folder(ACC, "jobs/Linkedin", [m])]))
    with r2_env(server, {"linkedin": FixtureParser("linkedin")}):
        database.mark_email_processed(source="linkedin", email_metadata=dict(
            email_message_id="<init_once@fixture.invalid>", folder="jobs/Linkedin"))
        calls = []
        original_init = database.initialize_database
        statements = []
        original_conn = database.get_connection

        class Spy:
            def __init__(self, inner):
                self.inner = inner

            def __enter__(self):
                self.c = self.inner.__enter__()
                return self

            def __exit__(self, *exc):
                return self.inner.__exit__(*exc)

            def execute(self, sql, *args):
                statements.append(str(sql).strip().split()[0:3])
                return self.c.execute(sql, *args)
        store = pending_emails.PendingStore("linkedin", "YAHOO_EMAIL", "jobs/Linkedin", "fp", NOW)
        store.bind(ACC, 1)
        with patch.object(database, "initialize_database", lambda: (calls.append(1), original_init())), \
             patch.object(database, "get_connection", lambda: Spy(original_conn())):
            store.register_inventory([1])
            verdict = store.resolve(1, dict(email_message_id="<init_once@fixture.invalid>"))
            store.outstanding()
        assert verdict == "processed" and len(calls) == 1
        assert sum(1 for s in statements if s[:3] == ["DELETE", "FROM", "pending_emails"]) == 1
        assert pending_rows() == []


def test_r3_f5_locator_predicates_are_route_scoped_in_every_write():
    server = Server(dict([folder(ACC, "jobs/Shared", [])]))
    with r2_env(server, {}):
        stores = {}
        for name in ("linkedin", "indeed"):
            stores[name] = pending_emails.PendingStore(name, "YAHOO_EMAIL", "jobs/Shared", "fp", NOW)
            stores[name].bind(ACC, 1)
            stores[name].register_inventory([4, 5])
        assert len(pending_rows()) == 4                     # same folder, UIDs and epoch: separate records
        stores["linkedin"].header_failed(4)
        stores["linkedin"].drop_locator(5)
        by_route = {(r["source"], r["uid"]): r for r in pending_rows()}
        assert set(by_route) == {("linkedin", 4), ("indeed", 4), ("indeed", 5)}
        assert by_route[("linkedin", 4)]["last_outcome"] == "retrieval_failed"
        assert by_route[("indeed", 4)]["last_outcome"] == "discovered"
        stores["indeed"].register_inventory([4, 5])         # re-registration never resets or duplicates
        assert len(pending_rows()) == 3


# ================================================================== revision 3: FETCH response layouts
# imaplib splits a FETCH response at its literal: (text before the literal, literal),
# then the rest of that response line as the next element, e.g. b' UID 123)'.
HDR = b"Message-ID: <layout@fixture.invalid>\r\nSubject: UID 123)\r\n\r\n"   # payload mentions a UID
WHEN = b'INTERNALDATE "01-Dec-2026 10:00:00 +0000"'
ITEM = b"BODY[HEADER.FIELDS (MESSAGE-ID DATE SUBJECT FROM TO)]"
HEADER_LAYOUTS = {
    "A_uid_before_literal": ([(b"5 (UID 123 " + WHEN + b" " + ITEM + b" {60}", HDR), b")"], True),
    "B_uid_after_literal": ([(b"5 (" + ITEM + b" {60}", HDR), b" UID 123 " + WHEN + b")"], True),
    "B_followed_by_unrelated_response": ([(b"5 (" + ITEM + b" {60}", HDR), b" UID 123 " + WHEN + b")",
                                          b"6 (UID 124 FLAGS (\\Seen))"], True),
    "B_mismatched_uid": ([(b"5 (" + ITEM + b" {60}", HDR), b" UID 124)"], False),
    "missing_uid_payload_mentions_it": ([(b"5 (" + ITEM + b" {60}", HDR), b")"], False),
    "duplicated_across_fragments": ([(b"5 (UID 123 " + ITEM + b" {60}", HDR), b" UID 123)"], False),
    "conflicting_across_fragments": ([(b"5 (UID 123 " + ITEM + b" {60}", HDR), b" UID 124)"], False),
    "uid_only_inside_nested_list": ([(b"5 (FLAGS (UID 123) " + ITEM + b" {60}", HDR), b")"], False),
    "two_message_parts": ([(b"5 (UID 123 " + ITEM + b" {60}", HDR), (b" BODY[TEXT] {1}", b"x"), b")"], False),
}


class _OneResponse:
    def __init__(self, data):
        self.data = data

    def uid(self, command, uid, items):
        return "OK", self.data


@pytest.mark.parametrize("layout", list(HEADER_LAYOUTS))
def test_r3_uid_validation_accepts_both_layouts_and_rejects_unattributable_headers(layout):
    data, accepted = HEADER_LAYOUTS[layout]
    entry, failed = yahoo_imap._fetch_headers(_OneResponse(data), b"123", "jobs/Linkedin", ACC, None)
    if accepted:
        assert failed is False and entry["email_message_id"] == "<layout@fixture.invalid>"
        # Attributes after the literal are read too; the payload never is.
        assert entry["received_at"] == datetime(2026, 12, 1, 10, tzinfo=timezone.utc).timestamp()
    else:
        assert (entry, failed) == (None, True)


def _layout(where, kind):
    """Reshape the fixture's UID FETCH answers (header or body) into another valid or invalid layout."""
    original = Session.uid
    items = yahoo_imap.HEADER_FETCH_ITEMS if where == "header" else yahoo_imap.BODY_FETCH_ITEMS

    def uid(self, command, *args):
        status, data = original(self, command, *args)
        if command.upper() != "FETCH" or args[1] != items or status != "OK" or not isinstance(data[0], tuple):
            return status, data
        (meta, literal), wanted = data[0], int(args[0])
        bare = re.sub(rb"UID \d+ ", b"", meta)
        when = re.search(rb'INTERNALDATE "[^"]+" ', bare)
        bare = bare.replace(when[0], b"") if when else bare
        moved = (b" " + when[0].strip()) if when else b""
        shaped = {"A": [(meta, literal), b")"],
                  "B": [(bare, literal), b" UID %d%s)" % (wanted, moved)],
                  "B_mismatch": [(bare, literal), b" UID %d)" % (wanted + 100)],
                  "missing": [(bare, literal), b")"],
                  "duplicated": [(meta, literal), b" UID %d)" % wanted],
                  "conflicting": [(meta, literal), b" UID %d)" % (wanted + 100)]}[kind]
        return status, shaped
    return patch.object(Session, "uid", uid)


@pytest.mark.parametrize("where", ["header", "body"])
@pytest.mark.parametrize("kind,accepted", [("A", True), ("B", True), ("B_mismatch", False), ("missing", False),
                                           ("duplicated", False), ("conflicting", False)])
def test_r3_uid_layouts_through_ingestion(where, kind, accepted):
    m = mail("layout_mail", 3, "JOBS:lm UID 1)", uid=1)       # the body text also mentions a UID
    server = Server(dict([folder(ACC, "jobs/Linkedin", [m])]))
    parser = FixtureParser("linkedin")
    with r2_env(server, {"linkedin": parser}), _layout(where, kind):
        counters, results = run_all(LI)
        if accepted:
            assert results == [(1, 0, 0)] and "<layout_mail@fixture.invalid>" in markers()
            assert counters["retrieval_failures"] == 0 and pending_rows() == []
        else:
            assert parser.calls == [] and markers() == set() and rows() == []
            assert counters["retrieval_failures"] == 1 and counters["folders_retrieval_incomplete"] == 1
            row, = pending_rows()                            # the work is preserved
            assert row["uid"] == 1
