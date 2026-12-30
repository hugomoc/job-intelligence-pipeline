"""DuckDB persistence helpers for operational job-ingestion tables.

Python owns these source tables. dbt reads them into analytics models, but it
should never recreate or mutate the operational tables defined here.
"""

import hashlib
import os
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any

import duckdb
import pytz

from src.job_title_filter import classify_job_title


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
_EPOCH = datetime(1970, 1, 1)
DEFAULT_DATABASE_PATH = DATA_DIR / "jobs.duckdb"
# Same variable dbt reads (job_intelligence_dbt/profiles.yml); tests and CI set it.
DATABASE_PATH_ENV = "JOB_INTELLIGENCE_DB_PATH"
# Set by test harnesses: opening the default production file is then an error.
FORBID_DEFAULT_DATABASE_ENV = "JOB_INTELLIGENCE_FORBID_DEFAULT_DB"


def configured_database_path() -> Path:
    """Explicit override when set, otherwise the application database."""
    override = os.environ.get(DATABASE_PATH_ENV, "").strip()
    return Path(override).expanduser() if override else DEFAULT_DATABASE_PATH


# Resolved once at import. Importers that cache this value see the override as
# long as it is set before src.database is first imported (conftest does so).
DATABASE_PATH = configured_database_path()


def _is_default_database(path: Path) -> bool:
    return Path(path).expanduser().resolve() == DEFAULT_DATABASE_PATH.resolve()


LOCK_WAIT_SECONDS = 60
LOCKED_MESSAGE = ("Another program had the job database open for more than 60 seconds, so this could not be "
                  "completed. What was saved before that is kept. Wait for that program to finish or close it, "
                  "then try again.")


class DatabaseLockedError(duckdb.IOException):
    """Another process kept the database locked for the whole wait."""


class _LockWait:
    since: float | None = None       # when the database was first found locked; None after it opened


_lock_wait: ContextVar[_LockWait | None] = ContextVar("database_lock_wait", default=None)


def is_lock_error(error) -> bool:
    return isinstance(error, duckdb.IOException) and "could not set lock" in str(error).casefold()


def wait_for_lock() -> None:
    """From here on, get_connection() in this context waits while another process has the database
    locked: up to LOCK_WAIT_SECONDS in all until it opens again, not for each call."""
    if _lock_wait.get() is None:
        _lock_wait.set(_LockWait())


@contextmanager
def waiting_for_lock():
    before = _lock_wait.get()
    wait_for_lock()
    try:
        yield
    finally:
        _lock_wait.set(before)


def locked_message(error) -> str | None:
    """The plain message when a locked database is behind this error."""
    while error is not None:
        if isinstance(error, DatabaseLockedError):
            return str(error)
        error = error.__cause__ or error.__context__
    return None


def waits_for_database(error_type):
    """For a run: wait for a locked database, and end with ``error_type`` and a plain message if it stays locked."""
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            with waiting_for_lock():
                try:
                    return function(*args, **kwargs)
                except Exception as error:
                    message = locked_message(error)
                    if message is None:
                        raise
                    raise error_type(message) from error
        return wrapped
    return decorate


def _connect(path: Path) -> duckdb.DuckDBPyConnection:
    wait = _lock_wait.get()
    while True:
        try:
            connection = duckdb.connect(str(path))
        except duckdb.IOException as error:
            if wait is None or not is_lock_error(error):
                raise
            now = time.monotonic()
            if wait.since is None:
                wait.since = now
            if now - wait.since >= LOCK_WAIT_SECONDS:
                raise DatabaseLockedError(LOCKED_MESSAGE) from error
            time.sleep(0.5)
        else:
            if wait is not None:
                wait.since = None
            return connection


def get_connection() -> duckdb.DuckDBPyConnection:
    """Open a DuckDB connection to the configured application database."""
    path = Path(DATABASE_PATH)
    if os.environ.get(FORBID_DEFAULT_DATABASE_ENV) == "1" and _is_default_database(path):
        raise RuntimeError(
            "Refusing to open the default application database while "
            f"{FORBID_DEFAULT_DATABASE_ENV}=1; set {DATABASE_PATH_ENV} to a disposable path."
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    held = _held_open.get()
    if held is not None and not held:
        held.append(_connect(path))
    return _connect(path)


# The connection that keeps the file open for the loads of one ``database_kept_open`` block.
_held_open: ContextVar[list | None] = ContextVar("held_open", default=None)
# What one state of the database file gave, shared by the loads that read the same thing.
_kept_results: ContextVar[dict | None] = ContextVar("kept_results", default=None)
_last_results: tuple = (None, {})           # (file state, results)


def database_state() -> tuple:
    """Changes with every committed write by any program: a commit writes the file or its WAL."""
    state = [str(DATABASE_PATH)]
    for path in (str(DATABASE_PATH), f"{DATABASE_PATH}.wal"):
        try:
            found = os.stat(path)
            state.append((found.st_ino, found.st_size, found.st_mtime_ns))
        except FileNotFoundError:
            state.append(None)
    return tuple(state)


@contextmanager
def database_kept_open():
    """For code that only reads: open the file once, and compute each shared result once.

    Opening the file takes about 0.3 seconds and drops everything already read into memory, and one
    page load opens it dozens of times. The first ``get_connection()`` inside opens the file and the
    others share it; if every result is already known, the file is not opened at all. Afterwards the
    file is free for other programs. Results given to ``kept`` serve until the
    database file changes, so any saved change (a run, a status, a description, a resume) drops
    them all. The state is read before the results, so a write in between can only drop them.
    """
    global _last_results
    if _kept_results.get() is not None:
        yield
        return
    state, held = database_state(), []
    if _last_results[0] != state:
        _last_results = (state, {})
    results, holding = _kept_results.set(_last_results[1]), _held_open.set(held)
    try:
        yield
    finally:
        _held_open.reset(holding)
        _kept_results.reset(results)
        for connection in held:
            connection.close()


def results_are_kept() -> bool:
    return _kept_results.get() is not None


def while_unchanged(name, read):
    """For the few reads of every click: opens the file only after something was saved in it."""
    with database_kept_open():
        return kept(name, read)


def kept(name, read):
    """``read()``, or its result from the same state of the database. Callers never change the result."""
    results = _kept_results.get()
    if results is None:
        return read()
    if name not in results:
        results[name] = read()
    return results[name]


def table_exists(connection, table) -> bool:
    """Asked of the column list, which DuckDB answers much faster than its table list.

    A page load asks this dozens of times; a table that was there stays there for that load."""
    if results_are_kept() and table in kept("tables", lambda: {name for name, in connection.execute(
            "SELECT DISTINCT table_name FROM information_schema.columns WHERE table_schema = 'main'").fetchall()}):
        return True
    return bool(connection.execute(
        "SELECT count(*) FROM information_schema.columns WHERE table_schema = 'main' AND table_name = ?",
        [table]).fetchone()[0])


def fetch_rows(connection, sql, parameters=(), *, dates=None) -> tuple[list[str], list[tuple]]:
    """(column names, rows), exactly as ``execute`` and ``fetchall`` give them, for large results.

    DuckDB's Python client builds each time-zone date in about 9 microseconds, and one page load reads
    a quarter of a million of them. Here they come as whole numbers, turned into the same dates.
    ``dates`` names those columns; without it the database is asked for them first."""
    if dates is None:
        described = connection.execute(f"DESCRIBE {sql}", parameters).fetchall()
        dates = [row[0] for row in described if row[1] == "TIMESTAMP WITH TIME ZONE"]
        if len({row[0].casefold() for row in described}) != len(described):
            dates = []
    quoted = ['"' + name.replace('"', '""') + '"' for name in dates]
    cursor = connection.execute(
        f"SELECT * REPLACE ({', '.join(f'epoch_us({name}) AS {name}' for name in quoted)}) FROM ({sql})"
        if quoted else sql, parameters)
    columns, rows = [column[0] for column in cursor.description], cursor.fetchall()
    if not quoted:
        return columns, rows
    zone = connection.execute("SELECT current_setting('TimeZone')").fetchone()[0]
    places = [columns.index(name) for name in dates]
    converted = []
    for row in rows:
        row = list(row)
        for index in places:
            if row[index] is not None:
                row[index] = _zoned(row[index], zone)
        converted.append(tuple(row))
    return columns, converted


@lru_cache(maxsize=262144)
def _zoned(microseconds, zone):
    rule, offset = _offset(microseconds // 900_000_000, zone)
    return (_EPOCH + timedelta(microseconds=microseconds) + offset).replace(tzinfo=rule)


@lru_cache(maxsize=65536)
def _offset(quarter_hour, zone):
    """The zone's rule for these 15 minutes; no zone changes its clock within them."""
    local = pytz.timezone(zone).fromutc(_EPOCH + timedelta(minutes=15 * quarter_hour))
    return local.tzinfo, local.utcoffset()


def initialize_database() -> None:
    """Create operational tables idempotently for local app runs."""
    with get_connection() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS raw_jobs (
                record_key VARCHAR PRIMARY KEY,
                job_fingerprint VARCHAR NOT NULL,

                source VARCHAR NOT NULL,
                source_job_id VARCHAR,

                title VARCHAR NOT NULL,
                company_name VARCHAR NOT NULL,
                location VARCHAR,
                salary_text VARCHAR,
                description VARCHAR,
                posted_age_text VARCHAR,
                apply_url VARCHAR NOT NULL,

                email_message_id VARCHAR,
                email_subject VARCHAR,
                email_date VARCHAR,
                source_folder VARCHAR,

                discovered_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        connection.execute(
            """
            ALTER TABLE raw_jobs
            ADD COLUMN IF NOT EXISTS posted_age_text VARCHAR
            """
        )

        connection.execute(
            """
            ALTER TABLE raw_jobs
            ADD COLUMN IF NOT EXISTS normalized_title VARCHAR
            """
        )

        connection.execute(
            """
            ALTER TABLE raw_jobs
            ADD COLUMN IF NOT EXISTS title_classification VARCHAR
            """
        )

        connection.execute(
            """
            ALTER TABLE raw_jobs
            ADD COLUMN IF NOT EXISTS title_match_score INTEGER
            """
        )

        connection.execute(
            """
            ALTER TABLE raw_jobs
            ADD COLUMN IF NOT EXISTS title_filter_reason VARCHAR
            """
        )

        connection.execute(
            """
            ALTER TABLE raw_jobs
            ADD COLUMN IF NOT EXISTS title_matched_pattern VARCHAR
            """
        )

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS processed_emails (
                email_key VARCHAR PRIMARY KEY,
                source VARCHAR NOT NULL,
                email_message_id VARCHAR,
                email_subject VARCHAR,
                email_date VARCHAR,
                source_folder VARCHAR,
                processed_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

        # P15 revision 2: discovered but unfinished email work (approved table).
        from src.pending_emails import ensure_table as ensure_pending_emails_table
        ensure_pending_emails_table(connection)

        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS application_status (
                record_key VARCHAR PRIMARY KEY,
                status VARCHAR NOT NULL,
                updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
            )
            """
        )


def normalize_for_hash(value: str | None) -> str:
    if not value:
        return ""

    normalized = value.casefold().strip()
    normalized = re.sub(r"\s+", " ", normalized)

    return normalized


def create_hash(*values: str | None) -> str:
    combined = "|".join(
        normalize_for_hash(value)
        for value in values
    )

    return hashlib.sha256(
        combined.encode("utf-8")
    ).hexdigest()


def create_record_key(
    job: dict[str, Any],
    email_message_id: str,
) -> str:
    """
    Identifies one job occurrence from one source email.

    Reading the same email again will not insert the same
    source record twice.
    """
    return create_hash(
        job.get("source"),
        email_message_id,
        job.get("apply_url"),
    )


def create_job_fingerprint(
    job: dict[str, Any],
) -> str:
    """
    Identifies jobs that may represent the same opening.

    This will later support cross-source deduplication.
    """
    return create_hash(
        job.get("title"),
        job.get("company_name"),
        job.get("location"),
    )


def create_email_key(
    source: str,
    email_metadata: dict[str, Any],
) -> str:
    """
    Creates a stable key for an email.

    Yahoo's Message-ID header is preferred because IMAP
    sequence numbers can change.
    """
    permanent_message_id = email_metadata.get(
        "email_message_id"
    )

    if permanent_message_id:
        return create_hash(
            source,
            permanent_message_id,
        )

    return create_hash(
        source,
        email_metadata.get("folder"),
        email_metadata.get("sender"),
        email_metadata.get("subject"),
        email_metadata.get("date"),
    )


def is_email_processed(
    source: str,
    email_metadata: dict[str, Any],
) -> bool:
    initialize_database()

    email_key = create_email_key(
        source=source,
        email_metadata=email_metadata,
    )

    with get_connection() as connection:
        result = connection.execute(
            """
            SELECT 1
            FROM processed_emails
            WHERE email_key = ?
            """,
            [email_key],
        ).fetchone()

    return result is not None


def mark_email_processed(
    source: str,
    email_metadata: dict[str, Any],
) -> None:
    initialize_database()

    email_key = create_email_key(
        source=source,
        email_metadata=email_metadata,
    )

    connection_values = [
        email_key,
        source,
        email_metadata.get("email_message_id"),
        email_metadata.get("subject"),
        email_metadata.get("date"),
        email_metadata.get("folder"),
    ]

    with get_connection() as connection:
        # P15 revision 2: the completed marker and the email's unfinished work
        # are written and cleared atomically.
        connection.execute("BEGIN TRANSACTION")
        try:
            connection.execute(
                """
                INSERT OR IGNORE INTO processed_emails (
                    email_key,
                    source,
                    email_message_id,
                    email_subject,
                    email_date,
                    source_folder
                )
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                connection_values,
            )
            connection.execute("DELETE FROM pending_emails WHERE email_key = ?", [email_key])
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise


def insert_jobs(
    jobs: list[dict[str, Any]],
    email_metadata: dict[str, Any],
    *, observer=None,
) -> tuple[int, int]:
    """Insert parsed jobs while preserving idempotency per source email."""
    initialize_database()

    from src.workflow_observability import observe
    from src import run_journal_emails as job_log
    inserted = 0
    skipped = 0

    email_message_id = (
        email_metadata.get("email_message_id")
        or create_email_key(
            source=jobs[0].get("source", "unknown")
            if jobs
            else "unknown",
            email_metadata=email_metadata,
        )
    )

    with get_connection() as connection:
        for job in jobs:
            record_key = create_record_key(
                job=job,
                email_message_id=email_message_id,
            )

            existing = connection.execute(
                """
                SELECT 1
                FROM raw_jobs
                WHERE record_key = ?
                """,
                [record_key],
            ).fetchone()

            if existing:
                observe(observer, "existing", record_key)
                skipped += 1
                job_log.stored(job, record_key, None)          # readable run logs (J-07), reporting only
                continue

            job_fingerprint = create_job_fingerprint(job)
            title_classification = classify_job_title(
                job.get("title")
            )

            if title_classification.category == "FILTERED_OUT":
                print(
                    f"Filtered: \"{job.get('title') or '<missing title>'}\"\n"
                    f"Reason: {title_classification.reason}"
                )

            observe(observer, "attempted", record_key)
            try:
                connection.execute(
                    """
                    INSERT INTO raw_jobs (
                        record_key,
                        job_fingerprint,
                        source,
                        source_job_id,
                        title,
                        company_name,
                        location,
                        salary_text,
                        description,
                        posted_age_text,
                        apply_url,
                        email_message_id,
                        email_subject,
                        email_date,
                        source_folder,
                        normalized_title,
                        title_classification,
                        title_match_score,
                        title_filter_reason,
                        title_matched_pattern
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        record_key,
                        job_fingerprint,
                        job.get("source"),
                        job.get("source_job_id"),
                        job.get("title"),
                        job.get("company_name"),
                        job.get("location"),
                        job.get("salary_text"),
                        job.get("description"),
                        job.get("posted_age_text"),
                        job.get("apply_url"),
                        email_message_id,
                        email_metadata.get("subject"),
                        email_metadata.get("date"),
                        email_metadata.get("folder"),
                        title_classification.normalized_title,
                        title_classification.category,
                        title_classification.score,
                        title_classification.reason,
                        title_classification.matched_pattern,
                    ],
                )
            except Exception as error:
                observe(observer, "write_failed", record_key)
                job_log.store_failed(job, record_key, error)
                raise
            observe(observer, "committed", record_key)
            job_log.stored(job, record_key, title_classification)   # readable run logs (J-07), reporting only

            inserted += 1

    return inserted, skipped


def get_raw_jobs() -> list[tuple]:
    initialize_database()

    with get_connection() as connection:
        return connection.execute(
            """
            SELECT
                title,
                company_name,
                location,
                salary_text,
                source,
                discovered_at
            FROM raw_jobs
            ORDER BY discovered_at DESC
            """
        ).fetchall()


def get_processed_email_count() -> int:
    initialize_database()

    with get_connection() as connection:
        result = connection.execute(
            """
            SELECT COUNT(*)
            FROM processed_emails
            """
        ).fetchone()

    return int(result[0]) if result else 0
