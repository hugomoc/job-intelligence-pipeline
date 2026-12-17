"""P15 revision 2: durable unfinished email work (approved ``pending_emails`` table).

A row means an email was discovered by ordinary ingestion and has not yet
completed. It is independent of ``processed_emails`` (completed history, which
stays authoritative) and of the discovery window: unfinished work survives
retrieval failures, parser failures, uncertain zero output, interruptions,
reloads and the window expiring. It is cleared only when the email's
processed marker is committed (atomically, in ``mark_email_processed``) or an
existing marker proves the same email already completed.

Identity: ``email_key`` is the existing ``processed_emails`` key. Until headers
establish it, a provisional row holds a scoped locator: account binding (a
non-secret hash of the login), folder, UIDVALIDITY and UID. A UID is trusted
only within that exact scope and is always re-verified against the key.
"""
from __future__ import annotations

import ast
import hashlib
import inspect
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

PENDING_EMAILS_DDL = """
CREATE TABLE IF NOT EXISTS pending_emails (
    pending_key          VARCHAR PRIMARY KEY,
    email_key            VARCHAR UNIQUE,
    source               VARCHAR NOT NULL,
    account_env          VARCHAR NOT NULL,
    account_binding      VARCHAR NOT NULL,
    mailbox_folder       VARCHAR NOT NULL,
    email_message_id     VARCHAR,
    received_at          TIMESTAMPTZ,
    uidvalidity          BIGINT,
    uid                  BIGINT,
    first_discovered_at  TIMESTAMPTZ NOT NULL,
    last_attempted_at    TIMESTAMPTZ,
    attempts             INTEGER NOT NULL DEFAULT 0,
    last_outcome         VARCHAR NOT NULL,
    parser_fingerprint   VARCHAR,
    missing_since        TIMESTAMPTZ
)
"""
# Outside the discovery window, deterministic outcomes wait for a parser change
# or this safety interval since the last actual parsing attempt.
SAFETY_RETRY_DAYS = 7
DETERMINISTIC_OUTCOMES = {"parsing_failed", "uncertain_zero_output"}
UNBOUND = "unbound"
COLUMNS = ("pending_key", "email_key", "source", "account_env", "account_binding", "mailbox_folder",
           "email_message_id", "received_at", "uidvalidity", "uid", "first_discovered_at", "last_attempted_at",
           "attempts", "last_outcome", "parser_fingerprint", "missing_since")


def ensure_table(connection) -> None:
    connection.execute(PENDING_EMAILS_DDL)


def table_exists(connection) -> bool:
    return bool(connection.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'pending_emails'").fetchone()[0])


def account_binding(address: str | None) -> str:
    """Stable, non-secret binding of the mailbox login (never the address itself)."""
    if not address:
        return UNBOUND
    return hashlib.sha256(("pending-email-account:" + address.strip().casefold()).encode()).hexdigest()


def utc(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


# ------------------------------------------------------------------ parser fingerprint
_PARSERS_DIR = Path(__file__).resolve().parent / "parsers"


def _parser_module_closure(module_names: set[str]) -> list[Path]:
    """The parser modules plus every ``src.parsers`` module they import, transitively."""
    seen: set[str] = set()
    pending = list(module_names)
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        path = _PARSERS_DIR / (name.rsplit(".", 1)[-1] + ".py")
        if not path.is_file():
            continue
        seen.add(name)
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("src.parsers."):
                pending.append(node.module)
            elif isinstance(node, ast.Import):
                pending.extend(alias.name for alias in node.names if alias.name.startswith("src.parsers."))
    return [_PARSERS_DIR / (name.rsplit(".", 1)[-1] + ".py") for name in sorted(seen)]


def parser_fingerprint(parser) -> str:
    """Deterministic fingerprint of the behaviour that turns an email into records.

    Covers the source-specific wrapper, its parser module(s) and their
    ``src.parsers`` imports, and the shared MIME/link extraction helpers that
    produce the parser's input. Unrelated code changes do not alter it.
    """
    from src.connectors import yahoo_imap
    parts: list[str] = []
    target = parser if inspect.isfunction(parser) or inspect.ismethod(parser) else type(parser)
    try:
        parts.append(inspect.getsource(target))
    except (OSError, TypeError):
        parts.append(getattr(target, "__qualname__", repr(target)))
    modules = set()
    code = getattr(parser, "__code__", None)
    if code is not None:
        for name in code.co_names:
            referenced = getattr(parser, "__globals__", {}).get(name)
            module = getattr(referenced, "__module__", "") or ""
            if module.startswith("src.parsers."):
                modules.add(module)
    for path in _parser_module_closure(modules):
        parts.append(path.name + "\n" + path.read_text())
    for helper in (yahoo_imap.extract_email_content, yahoo_imap.extract_links, yahoo_imap.decode_payload):
        parts.append(inspect.getsource(helper))
    return hashlib.sha256("\n\x00\n".join(parts).encode()).hexdigest()


# ------------------------------------------------------------------ store
class PendingStore:
    """Unfinished work for one ingestion route (source, account_env, folder)."""

    def __init__(self, source: str, account_env: str, folder: str, fingerprint: str, now: datetime):
        self.source, self.account_env, self.folder = source, account_env, folder
        self.fingerprint, self.now = fingerprint, utc(now)
        self.binding: str = UNBOUND
        self.uidvalidity: int | None = None
        self.uidvalidity_unavailable = False
        # Revision 3 (F1): provisional rows of THIS session without a usable
        # UIDVALIDITY, by UID. A UID is trustworthy only within the session that
        # observed it, so these rows are reconciled now or stay unresolved.
        self.session_locators: dict[int, str] = {}
        self._initialized = False
        self.counts = dict(pending_due=0, pending_waiting=0, pending_missing=0, pending_unresolved=0,
                           pending_relocated=0, relocation_failures=0)

    # -- helpers
    def _connection(self):
        from src.database import get_connection, initialize_database
        if not self._initialized:          # Revision 3 (F6): once per store
            initialize_database()
            self._initialized = True
        return get_connection()

    @staticmethod
    def _rows(connection, sql, params):
        return [dict(zip(COLUMNS, row)) for row in connection.execute(
            f"SELECT {', '.join(COLUMNS)} FROM pending_emails WHERE " + sql, params).fetchall()]

    def email_key(self, metadata: dict[str, Any]) -> str:
        from src.database import create_email_key
        return create_email_key(source=self.source, email_metadata=metadata)

    def scoped(self) -> bool:
        return self.binding != UNBOUND and self.uidvalidity is not None

    def bind(self, address: str | None, uidvalidity: int | None) -> None:
        self.binding, self.uidvalidity = account_binding(address), uidvalidity
        self.uidvalidity_unavailable = self.binding != UNBOUND and uidvalidity is None

    def _route_sql(self):
        return "source = ? AND account_env = ? AND mailbox_folder = ?", [self.source, self.account_env, self.folder]

    def _locator_sql(self):
        """Revision 3 (F5): a physical locator belongs to exactly one route."""
        return ("source = ? AND account_env = ? AND account_binding = ? AND mailbox_folder = ? AND uidvalidity = ?",
                [self.source, self.account_env, self.binding, self.folder, self.uidvalidity])

    def _same_route(self, row) -> bool:
        return (row["source"], row["account_env"], row["mailbox_folder"]) == (self.source, self.account_env,
                                                                              self.folder)

    # -- discovery
    def register_inventory(self, uids: list[int]) -> None:
        """Before any header retrieval: a locator for every discovered UID.

        With a usable UIDVALIDITY the locator is scoped (route, account, folder,
        epoch) and rediscovery never duplicates or resets it. Without one
        (Revision 3, F1) each discovered UID still gets a durable provisional
        row, usable only within this session; it is never matched to an older
        unscoped row and never trusted by a later session.
        """
        if not uids or self.binding == UNBOUND:
            return
        with self._connection() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                if self.scoped():
                    sql, params = self._locator_sql()
                    known = {row[0] for row in connection.execute(
                        "SELECT uid FROM pending_emails WHERE " + sql, params).fetchall()}
                else:
                    known = set(self.session_locators)
                for uid in uids:
                    if uid in known:
                        continue      # rediscovery never resets an existing record
                    pending_key = uuid.uuid4().hex
                    connection.execute(
                        "INSERT INTO pending_emails (pending_key, source, account_env, account_binding, mailbox_folder,"
                        " uidvalidity, uid, first_discovered_at, last_outcome) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'discovered')",
                        [pending_key, self.source, self.account_env, self.binding, self.folder,
                         self.uidvalidity, uid, self.now])
                    if not self.scoped():
                        self.session_locators[uid] = pending_key
                connection.execute("COMMIT")
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def resolve(self, uid: int | None, metadata: dict[str, Any]) -> str:
        """Headers established the canonical identity. Returns 'processed' or 'pending'.

        Transactionally: an existing processed marker clears the work; otherwise
        the locator row and any canonical row for the same email are reconciled
        into ONE record (the older canonical record keeps its retry metadata).
        """
        key = self.email_key(metadata)
        received = utc(metadata.get("received_at"))
        with self._connection() as connection:
            connection.execute("BEGIN TRANSACTION")
            try:
                processed = connection.execute(
                    "SELECT 1 FROM processed_emails WHERE email_key = ?", [key]).fetchone() is not None
                if uid is None:
                    locator = []
                elif self.scoped():
                    sql, params = self._locator_sql()
                    locator = self._rows(connection, sql + " AND uid = ?", [*params, uid])
                elif uid in self.session_locators:
                    locator = self._rows(connection, "pending_key = ?", [self.session_locators[uid]])
                else:
                    locator = []
                canonical = self._rows(connection, "email_key = ?", [key])
                if processed:
                    # Revision 3 (F6): one statement clears the email's work and this locator.
                    connection.execute(
                        "DELETE FROM pending_emails WHERE email_key = ? OR pending_key IN (SELECT unnest(?))",
                        [key, [row["pending_key"] for row in locator]])
                    connection.execute("COMMIT")
                    return "processed"
                location = ([self.uidvalidity, uid] if self.scoped() and uid is not None else [None, None])
                if canonical:
                    keep = canonical[0]
                    for row in locator:
                        if row["pending_key"] != keep["pending_key"]:
                            connection.execute("DELETE FROM pending_emails WHERE pending_key = ?", [row["pending_key"]])
                    if not self._same_route(keep):
                        # Revision 3 (F5): the record belongs to another route or
                        # folder; never move its locator here. Outcomes are still
                        # recorded by key and completion clears it.
                        connection.execute("COMMIT")
                        return "pending"
                    connection.execute(
                        "UPDATE pending_emails SET uidvalidity = coalesce(?, uidvalidity), uid = coalesce(?, uid),"
                        " account_binding = CASE WHEN ? = 'unbound' THEN account_binding ELSE ? END,"
                        " missing_since = NULL, email_message_id = coalesce(email_message_id, ?),"
                        " received_at = coalesce(received_at, ?) WHERE pending_key = ?",
                        [*location, self.binding, self.binding, metadata.get("email_message_id") or None,
                         received, keep["pending_key"]])
                elif locator:
                    # Validated headers of THIS session establish the identity; an
                    # unscoped UID is not kept as a locator (F1).
                    connection.execute(
                        "UPDATE pending_emails SET email_key = ?, email_message_id = ?, received_at = ?,"
                        " missing_since = NULL, uidvalidity = ?, uid = ? WHERE pending_key = ?",
                        [key, metadata.get("email_message_id") or None, received, *location,
                         locator[0]["pending_key"]])
                else:
                    connection.execute(
                        "INSERT INTO pending_emails (pending_key, email_key, source, account_env, account_binding,"
                        " mailbox_folder, email_message_id, received_at, uidvalidity, uid, first_discovered_at,"
                        " last_outcome) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered')",
                        [uuid.uuid4().hex, key, self.source, self.account_env, self.binding, self.folder,
                         metadata.get("email_message_id") or None, received, *location, self.now])
                connection.execute("COMMIT")
                return "pending"
            except Exception:
                connection.execute("ROLLBACK")
                raise

    def header_failed(self, uid: int) -> None:
        with self._connection() as connection:
            if self.scoped():
                sql, params = self._locator_sql()
                connection.execute("UPDATE pending_emails SET last_outcome = 'retrieval_failed' WHERE "
                                   + sql + " AND uid = ?", [*params, uid])
            elif uid in self.session_locators:
                connection.execute("UPDATE pending_emails SET last_outcome = 'retrieval_failed' WHERE pending_key = ?",
                                   [self.session_locators[uid]])

    def drop_locator(self, uid: int) -> None:
        """A duplicate physical copy (F3): remove only its own unidentified locator row."""
        with self._connection() as connection:
            if self.scoped():
                sql, params = self._locator_sql()
                connection.execute("DELETE FROM pending_emails WHERE email_key IS NULL AND " + sql + " AND uid = ?",
                                   [*params, uid])
            elif uid in self.session_locators:
                connection.execute("DELETE FROM pending_emails WHERE email_key IS NULL AND pending_key = ?",
                                   [self.session_locators.pop(uid)])

    # -- outcomes
    def record(self, metadata: dict[str, Any], outcome: str, *, parsed: bool) -> None:
        """A non-completing outcome. Never resets discovery time; only a real
        parsing attempt advances attempts, last_attempted_at and the fingerprint."""
        key = self.email_key(metadata)
        with self._connection() as connection:
            if not connection.execute("SELECT 1 FROM pending_emails WHERE email_key = ?", [key]).fetchone():
                if connection.execute("SELECT 1 FROM processed_emails WHERE email_key = ?", [key]).fetchone():
                    return
                connection.execute(
                    "INSERT INTO pending_emails (pending_key, email_key, source, account_env, account_binding,"
                    " mailbox_folder, email_message_id, received_at, first_discovered_at, last_outcome)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'discovered')",
                    [uuid.uuid4().hex, key, self.source, self.account_env, self.binding, self.folder,
                     metadata.get("email_message_id") or None, utc(metadata.get("received_at")), self.now])
            if parsed:
                connection.execute(
                    "UPDATE pending_emails SET last_outcome = ?, attempts = attempts + 1, last_attempted_at = ?,"
                    " parser_fingerprint = ? WHERE email_key = ?", [outcome, self.now, self.fingerprint, key])
            else:
                connection.execute("UPDATE pending_emails SET last_outcome = ? WHERE email_key = ?", [outcome, key])

    def clear(self, metadata: dict[str, Any]) -> None:
        """An authoritative processed marker exists for this email: its work is done."""
        key = self.email_key(metadata)
        with self._connection() as connection:
            if connection.execute("SELECT 1 FROM processed_emails WHERE email_key = ?", [key]).fetchone():
                connection.execute("DELETE FROM pending_emails WHERE email_key = ?", [key])

    # -- older unfinished work
    def parse_due(self, row: dict[str, Any]) -> bool:
        if row["last_outcome"] not in DETERMINISTIC_OUTCOMES:
            return True       # discovered, retrieval failure, never attempted: every run
        if row["parser_fingerprint"] != self.fingerprint:
            return True
        last = utc(row["last_attempted_at"])
        return last is None or last <= self.now - timedelta(days=SAFETY_RETRY_DAYS)

    def relocation_candidates(self, inventory_keys: set[str], inventory_uids: set[int]) -> list[dict[str, Any]]:
        """Rows of this route not in the current inventory that need a lookup now."""
        sql, params = self._route_sql()
        with self._connection() as connection:
            rows = self._rows(connection, sql, params)
        candidates = []
        session_rows = set(self.session_locators.values())
        for row in sorted(rows, key=lambda r: (utc(r["received_at"]) or utc(r["first_discovered_at"]),
                                                r["pending_key"])):
            if row["email_key"] in inventory_keys or row["pending_key"] in session_rows or (
                    self.scoped() and row["uidvalidity"] == self.uidvalidity and row["uid"] in inventory_uids
                    and row["account_binding"] == self.binding):
                # Already handled through the inventory this run. Revision 3 (F1): an
                # older UNSCOPED row is never matched to this run's inventory by UID.
                continue
            if row["account_binding"] not in {self.binding, UNBOUND}:
                self.counts["pending_unresolved"] += 1   # another account's locator: never trusted
                continue
            if row["email_key"] is None and (not self.scoped() or row["uidvalidity"] != self.uidvalidity):
                self.counts["pending_unresolved"] += 1   # provisional locator from another UIDVALIDITY epoch
                continue
            if row["missing_since"] is None and row["email_key"] is not None and not self.parse_due(row):
                self.counts["pending_waiting"] += 1      # not yet due: no lookup, download or parse
                continue
            candidates.append(row)
        return candidates

    def mark_missing(self, row: dict[str, Any]) -> None:
        with self._connection() as connection:
            connection.execute(
                "UPDATE pending_emails SET missing_since = coalesce(missing_since, ?) WHERE pending_key = ?",
                [self.now, row["pending_key"]])

    def outstanding(self) -> int:
        sql, params = self._route_sql()
        with self._connection() as connection:
            return connection.execute("SELECT count(*) FROM pending_emails WHERE " + sql, params).fetchone()[0]
