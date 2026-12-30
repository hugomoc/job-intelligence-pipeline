"""Email ingestion orchestrator for all configured job-alert sources.

Each source owns a parser, but this module owns the common ingestion loop:
read Yahoo messages, skip already processed emails, parse jobs, store new raw
records, and refresh rule-match inputs after ingestion.
"""

from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
import os
from typing import Any

from dotenv import load_dotenv

from src.ingestion_observer import notify, route_for
from src import run_journal_emails as email_log      # readable run logs (J-07), reporting only
from src.workflow_observability import cli, stage
from src.config_loader import load_sources
from src.connectors.yahoo_imap import ENV_PATH, read_messages
from src.database import (
    get_processed_email_count,
    get_raw_jobs,
    insert_jobs,
    is_email_processed,
    mark_email_processed,
)
from src.parsers.builtin import parse_builtin_email
from src.parsers.bebee import parse_bebee_email
from src.parsers.dice import parse_dice_email
from src.parsers.glassdoor import parse_glassdoor_email
from src.parsers.indeed import parse_indeed_email
from src.parsers.jobleads import parse_jobleads_email
from src.parsers.joblookup import parse_joblookup_email
from src.parsers.jobright import parse_jobright_email
from src.parsers.jobot import parse_jobot_email
from src.parsers.ladders import parse_ladders_email
from src.parsers.lensa import parse_lensa_email
from src.parsers.levels import parse_levels_email
from src.parsers.linkedin import parse_linkedin_email
from src.parsers.remotehunter import parse_remotehunter_email
from src.parsers.welcometothejungle import parse_welcometothejungle_email
from src.parsers.wellfound import parse_wellfound_email
from src.parsers.ziprecruiter import parse_ziprecruiter_email


ParserFunction = Callable[
    [dict[str, Any]],
    list[dict[str, Any]],
]
# P15: ordinary daily ingestion processes the whole eligible inventory of each
# enabled folder: every message received within the lookback window. Older mail
# is historical recovery (P19). There is no overall message cap; a source-level
# ``email_limit`` remains only as an explicit diagnostic cap and is reported.
DEFAULT_LOOKBACK_DAYS = 14
LOOKBACK_DAYS_ENV = "EMAIL_INGESTION_LOOKBACK_DAYS"

# Documented ingestion counters (per folder route, summed per run).
INGESTION_COUNTERS = {
    "enabled_folders": "enabled routes with a parser that ingestion attempted",
    "folders_inspected": "folders whose eligible inventory was searched",
    "folders_failed": "folders that could not be inspected (credentials, connection, select or search)",
    "folders_incomplete": "inspected folders not fully covered (lost connection or a diagnostic cap)",
    "eligible_discovered": "messages in the lookback window found by the folder search",
    "previously_processed_skipped": "messages with a processed marker; recognised from headers, no body download",
    "metadata_fetches": "header-only fetches (Message-ID, Date, Subject, From, To, INTERNALDATE)",
    "bodies_downloaded": "full message bodies downloaded",
    "emails_parsed": "emails handed to a parser",
    "positive_extractions": "parsed emails that inserted at least one new raw record",
    "duplicate_only_extractions": "parsed emails whose records were all already stored (marker written)",
    "confirmed_non_job": "zero-output emails a parser positively classified as non-job (not marked)",
    "uncertain_zero_output": "zero-output emails without such a classification (not marked; retried later)",
    "retrieval_failures": "header or body fetches that failed, or bodies that did not match their headers",
    "parsing_failures": "parser exceptions (not marked; retried later)",
    "new_records_inserted": "new raw_jobs rows",
    "duplicate_records_encountered": "extracted records already stored",
    "markers_written": "processed-email markers written in this run",
    "eligible_left_unprocessed": "eligible messages neither previously processed nor marked in this run",
    # P15 revision 2: coverage and previously discovered unfinished work.
    "folders_retrieval_incomplete": "inspected folders with any header/body retrieval failure, identity mismatch or lost connection",
    "folders_processing_complete": "inspected folders with complete retrieval and no outstanding unfinished email",
    "pending_due": "older unfinished emails (outside the window) located and attempted this run",
    "pending_waiting": "older unfinished emails not yet due (parser unchanged, safety interval not elapsed); not retrieved",
    "pending_missing": "older unfinished emails that a clean relocation search did not find (row kept)",
    "pending_unresolved": "unfinished records whose locator cannot be trusted (other UIDVALIDITY epoch or account)",
    "relocation_failures": "relocation lookups that failed (no evidence of absence; retried next run)",
    "outstanding_unfinished": "pending_emails rows remaining for the route after the run",
    # Revision 3.
    "duplicate_physical_messages": "discovered physical copies of a canonical email already selected or attempted in this execution (no body, no parse)",
    "folders_uidvalidity_unavailable": "inspected folders whose UIDVALIDITY was missing, ambiguous, malformed or not positive (locators unscoped)",
}


def utc_now() -> datetime:
    """The ingestion clock (patched by deterministic tests)."""
    return datetime.now(timezone.utc)


def ingestion_lookback_days(source: dict[str, Any] | None = None) -> int:
    raw = (source or {}).get("lookback_days", os.getenv(LOOKBACK_DAYS_ENV, ""))
    try:
        value = int(str(raw).strip()) if str(raw).strip() else DEFAULT_LOOKBACK_DAYS
    except ValueError:
        value = DEFAULT_LOOKBACK_DAYS
    return value if value >= 1 else DEFAULT_LOOKBACK_DAYS


def ingestion_since(source: dict[str, Any] | None = None, *, today: date | None = None) -> date:
    reference = today or utc_now().date()
    return reference - timedelta(days=ingestion_lookback_days(source))


def new_ingestion_counters() -> dict[str, int]:
    return dict.fromkeys(INGESTION_COUNTERS, 0)


def ingestion_accounting_line(counters: dict[str, int]) -> str:
    return "Ingestion accounting: " + "; ".join(f"{key}={counters.get(key, 0)}" for key in INGESTION_COUNTERS)


def parse_indeed_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_indeed_email(
        message["text"],
        subject=message.get("subject"),
    )


def parse_builtin_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_builtin_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_jobot_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_jobot_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_joblookup_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_joblookup_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_jobleads_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_jobleads_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_bebee_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_bebee_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_dice_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_dice_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_wellfound_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_wellfound_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_levels_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_levels_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_welcometothejungle_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_welcometothejungle_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_glassdoor_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_glassdoor_email(
        text=message["text"],
        links=message["links"],
        html=message.get("html"),
    )


def parse_linkedin_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_linkedin_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_ladders_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_ladders_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_lensa_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_lensa_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_jobright_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_jobright_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_remotehunter_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_remotehunter_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


def parse_ziprecruiter_message(
    message: dict[str, Any],
) -> list[dict[str, Any]]:
    return parse_ziprecruiter_email(
        text=message.get("text", ""),
        html=message.get("html"),
        links=message.get("links", []),
    )


PARSERS: dict[str, ParserFunction] = {
    "builtin": parse_builtin_message,
    "indeed": parse_indeed_message,
    "glassdoor": parse_glassdoor_message,
    "bebee": parse_bebee_message,
    "dice": parse_dice_message,
    "jobleads": parse_jobleads_message,
    "joblookup": parse_joblookup_message,
    "jobright": parse_jobright_message,
    "jobot": parse_jobot_message,
    "ladders": parse_ladders_message,
    "levels": parse_levels_message,
    "lensa": parse_lensa_message,
    "linkedin": parse_linkedin_message,
    "remotehunter": parse_remotehunter_message,
    "welcometothejungle": parse_welcometothejungle_message,
    "wellfound": parse_wellfound_message,
    "ziprecruiter": parse_ziprecruiter_message,
}


def ingest_source(
    source: dict[str, Any],
    *,
    counters: dict[str, int] | None = None,
    attempted_keys: set | None = None,
) -> tuple[int, int, int]:
    """Ingest one configured mailbox folder without deleting source emails.

    ``attempted_keys`` is shared by every route of one execution, so a canonical
    email is downloaded and parsed at most once per execution (Revision 3).
    """
    route = route_for(source, source["source_id"] in PARSERS)
    local = new_ingestion_counters()
    try:
        result = _ingest_source(source, route, local, set() if attempted_keys is None else attempted_keys)
    except BaseException:
        notify(route, "finish", "failed")
        raise
    finally:
        if counters is not None:
            for key, value in local.items():
                counters[key] = counters.get(key, 0) + value
    notify(route, "finish")
    return result


def _ingest_source(source, route, counters, attempted_keys):
    source_id = source["source_id"]
    source_name = source["source_name"]
    folder_name = source["mailbox_folder"]

    parser = PARSERS.get(source_id)

    if parser is None:
        notify(route, "progress", "parser_unavailable")
        email_log.folder_note(f"Folder {folder_name} ({source_name}) skipped: no email reader exists for it.")
        print(
            f"\nSkipping {source_name}: "
            "parser not implemented."
        )
        return 0, 0, 0

    counters["enabled_folders"] += 1
    print(f"\nProcessing {source_name}")
    print(f"Folder: {folder_name}")
    load_dotenv(ENV_PATH)
    # Explicit diagnostic cap only (never set by ordinary configuration).
    email_limit = int(source["email_limit"]) if source.get("email_limit") is not None else None
    since = ingestion_since(source)
    print(f"Eligible window: received since {since.isoformat()} ({ingestion_lookback_days(source)} days)")
    email_log.folder_note(f"Folder {folder_name} ({source_name}): reading the emails received since "
                          f"{since.isoformat()} ({ingestion_lookback_days(source)} days).")

    if email_limit is not None:
        notify(route, "metric", limit=email_limit)
    stats: dict[str, Any] = {}
    from src.pending_emails import PendingStore, parser_fingerprint
    account_env = source.get("username_env", "YAHOO_EMAIL")
    pending = PendingStore(source_id, account_env, folder_name, parser_fingerprint(parser), utc_now())
    try:
        messages = read_messages(
            **({"observer": route} if route else {}),
            folder_name=folder_name,
            limit=email_limit,
            unread_only=False,
            username_env=source.get(
                "username_env",
                "YAHOO_EMAIL",
            ),
            password_env=source.get(
                "password_env",
                "YAHOO_APP_PASSWORD",
            ),
            since=since,
            is_processed=lambda metadata: is_email_processed(source=source_id, email_metadata=metadata),
            stats=stats,
            pending=pending,
            canonical_key=pending.email_key,
            attempted_keys=attempted_keys,
        )
    except ValueError as error:
        counters["folders_failed"] += 1
        print(f"Skipping {source_name}: {error}")
        email_log.folder_failed(folder_name, source_name, error)
        return 0, 0, 0
    except RuntimeError as error:
        counters["folders_failed"] += 1
        print(f"Skipping {source_name}: {error}")
        email_log.folder_failed(folder_name, source_name, error)
        return 0, 0, 0

    counters["folders_inspected"] += 1
    discovered = int(stats.get("discovered", len(messages)) or 0)
    counters["eligible_discovered"] += discovered
    counters["metadata_fetches"] += int(stats.get("header_fetches", 0) or 0)
    counters["bodies_downloaded"] += int(stats.get("bodies_downloaded", 0) or 0)
    counters["retrieval_failures"] += int(stats.get("header_failures", 0) or 0)
    incomplete = bool(stats.get("incomplete")) or bool(stats.get("outside_limit"))
    counters["folders_incomplete"] += incomplete
    # Revision 3: relocation failures (F4) and an unusable UIDVALIDITY (F1) are
    # retrieval gaps too.
    retrieval_incomplete = (bool(stats.get("incomplete")) or bool(stats.get("uidvalidity_unavailable")) or any(
        int(stats.get(key, 0) or 0) for key in ("header_failures", "body_failures", "identity_mismatches",
                                                "relocation_failures")))
    counters["duplicate_physical_messages"] += int(stats.get("duplicate_physical_messages", 0) or 0)
    if stats.get("uidvalidity_unavailable"):
        counters["folders_uidvalidity_unavailable"] += 1
        print("UIDVALIDITY unavailable or invalid for this folder: discovered emails are kept as "
              "session-only provisional records; any whose headers fail stay unresolved.")
    for key in ("pending_due", "pending_waiting", "pending_missing", "pending_unresolved", "relocation_failures"):
        counters[key] += pending.counts.get(key, 0)

    notify(route, "progress", "completed" if not stats.get("incomplete") else "partial")
    notify(route, "prepare", messages)

    def finish_coverage(extra_retrieval_failures: int) -> None:
        outstanding = pending.outstanding()
        counters["outstanding_unfinished"] += outstanding
        incomplete_retrieval = retrieval_incomplete or extra_retrieval_failures > 0
        counters["folders_retrieval_incomplete"] += incomplete_retrieval
        counters["folders_processing_complete"] += (not incomplete_retrieval and not incomplete
                                                    and outstanding == 0)
        if outstanding:
            print(f"Outstanding unfinished emails for this folder: {outstanding}")

    if not messages:
        print("No emails found.")
        email_log.folder_note(f"Folder {folder_name}: no email to read.")
        counters["eligible_left_unprocessed"] += max(
            discovered - int(stats.get("duplicate_physical_messages", 0) or 0), 0)
        finish_coverage(0)
        return 0, 0, 0

    source_inserted = 0
    source_duplicates = 0
    source_emails_skipped = 0
    markers_written = 0
    # Each email is attempted at most once per execution (oldest first).
    message_retrieval_failures = 0
    relocated_marked = 0
    for message in messages:
        notify(route, "begin", message)
        if message.get("retrieval_failed"):
            counters["retrieval_failures"] += 1
            message_retrieval_failures += 1
            notify(route, "message", "retrieval_failed")
            pending.record(message, "retrieval_failed", parsed=False)
            print(f"\nEmail not retrieved ({message.get('retrieval_reason', 'failed')}); it stays pending.")
            email_log.not_retrieved(source_id, message)
            continue
        if message.get("already_processed") or is_email_processed(
            source=source_id,
            email_metadata=message,
        ):
            if not message.get("already_processed"):
                pending.clear(message)   # an authoritative marker: any leftover work is done
            notify(route, "message", "marker_hit", marker_hits=1)
            source_emails_skipped += 1
            email_log.already_read(source_id, message)
            continue

        notify(route, "message", "started", dispatched=1)
        counters["emails_parsed"] += 1
        try:
            jobs = parser(message)
        except Exception as error:
            counters["parsing_failures"] += 1
            pending.record(message, "parsing_failed", parsed=True)
            notify(route, "message", "parser_exception", parser_exceptions=1)
            print(
                "\nUnable to parse email: "
                f"{message['subject']}"
            )
            print(f"Reason: {error}")
            email_log.parse_failed(source_id, message, error)

            # Do not mark failed emails as processed.
            # They can be retried after fixing the parser.
            continue

        notify(route, "diagnose", parser, message, jobs)
        if not jobs:
            diagnostics = getattr(parser, "observability_diagnostics", None)
            classification = getattr(diagnostics(message, jobs), "classification", None) if diagnostics else None
            counters["confirmed_non_job" if classification == "confirmed_non_job" else "uncertain_zero_output"] += 1
            pending.record(message, "uncertain_zero_output", parsed=True)
            notify(route, "message", "zero_output", zero_output=1)
            print(
                "\nNo jobs extracted from email: "
                f"{message['subject']}"
            )
            email_log.no_jobs(source_id, message, classification)

            # Do not mark it processed because an empty result
            # could indicate a parser problem.
            continue

        notify(route, "parsed", jobs)
        email_log.read(source_id, message, jobs)
        inserted, duplicates = insert_jobs(
            **({"observer": route.row} if route else {}),
            jobs=jobs,
            email_metadata=message,
        )

        notify(route, "message", "positive", marker_attempts=1)
        try:
            mark_email_processed(source=source_id, email_metadata=message)
        except Exception:
            notify(route, "message", "failed", marker_failures=1)
            raise
        notify(route, "message", "completed", marker_completed=1)
        markers_written += 1
        relocated_marked += bool(message.get("relocated"))
        counters["markers_written"] += 1
        counters["positive_extractions" if inserted else "duplicate_only_extractions"] += 1
        counters["new_records_inserted"] += inserted
        counters["duplicate_records_encountered"] += duplicates

        source_inserted += inserted
        source_duplicates += duplicates

        print(f"\nEmail: {message['subject']}")
        print(f"Jobs parsed: {len(jobs)}")
        print(f"Inserted: {inserted}")
        print(f"Already stored: {duplicates}")
        email_log.saved(source_id, message, inserted, duplicates)

    counters["previously_processed_skipped"] += source_emails_skipped
    counters["eligible_left_unprocessed"] += max(
        discovered - source_emails_skipped - int(stats.get("duplicate_physical_messages", 0) or 0)
        - (markers_written - relocated_marked), 0)
    finish_coverage(message_retrieval_failures)
    print(
        "Previously processed emails skipped: "
        f"{source_emails_skipped}"
    )
    if stats.get("incomplete"):
        print("Folder not fully covered: the mailbox connection ended early; remaining mail stays eligible.")
    if stats.get("outside_limit"):
        print(f"Diagnostic email_limit applied: {stats['outside_limit']} eligible emails not examined.")
    email_log.folder_note(
        f"Folder {folder_name} done: {discovered} emails in the window, {source_emails_skipped} already read before, "
        f"{markers_written} read now and marked, {source_inserted} jobs added, {source_duplicates} already stored"
        + (f"; {stats['outside_limit']} emails not examined (diagnostic limit)" if stats.get("outside_limit") else "")
        + ("; the connection ended early, the rest stays for the next run" if stats.get("incomplete") else "") + ".")

    return (
        source_inserted,
        source_duplicates,
        source_emails_skipped,
    )


@cli("ingestion")
@stage("ingestion")
def main() -> None:
    sources = load_sources()
    from src.workflow_observability import configured_ingestion_sources
    configured_ingestion_sources(sources)

    total_inserted = 0
    total_duplicates = 0
    total_emails_skipped = 0
    counters = new_ingestion_counters()
    attempted_keys: set = set()

    print("Starting job ingestion")

    for source in sources:
        (
            inserted,
            duplicates,
            emails_skipped,
        ) = ingest_source(source, counters=counters, attempted_keys=attempted_keys)

        total_inserted += inserted
        total_duplicates += duplicates
        total_emails_skipped += emails_skipped

    stored_jobs = get_raw_jobs()
    processed_email_count = get_processed_email_count()

    print("\nIngestion complete")
    print(f"Total inserted: {total_inserted}")
    print(
        f"Duplicate jobs skipped: "
        f"{total_duplicates}"
    )
    print(
        f"Previously processed emails skipped: "
        f"{total_emails_skipped}"
    )
    print(
        f"Emails recorded as processed: "
        f"{processed_email_count}"
    )
    print(f"Total jobs in DuckDB: {len(stored_jobs)}")
    print(ingestion_accounting_line(counters))
    if counters["folders_failed"] or counters["folders_incomplete"] or counters["folders_retrieval_incomplete"]:
        print("Mailbox coverage: INCOMPLETE (a folder failed or an email could not be retrieved).")
    if counters["outstanding_unfinished"]:
        print(f"Outstanding unfinished emails: {counters['outstanding_unfinished']} (they stay eligible)")

    source_counts: dict[str, int] = {}

    for job in stored_jobs:
        source = job[4]

        source_counts[source] = (
            source_counts.get(source, 0) + 1
        )

    print("\nJobs by source:")

    for source, count in sorted(source_counts.items()):
        print(f"- {source}: {count}")


if __name__ == "__main__":
    main()
