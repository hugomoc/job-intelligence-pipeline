"""Yahoo IMAP reader for job-alert folders.

The connector returns normalized message dictionaries with text, HTML, links,
and stable metadata. It only reads mail; ingestion decides whether an email has
already been processed and whether parsed jobs should be stored.
"""

import imaplib
import os
import re
import socket
from email import message_from_bytes
from email.header import decode_header
from email.message import Message
from html import unescape
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup
from dotenv import load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
ENV_PATH = PROJECT_ROOT / ".env"

YAHOO_IMAP_SERVER = "imap.mail.yahoo.com"
YAHOO_IMAP_PORT = 993
DEFAULT_IMAP_TIMEOUT_SECONDS = 15


def load_credentials(
    username_env: str = "YAHOO_EMAIL",
    password_env: str = "YAHOO_APP_PASSWORD",
) -> tuple[str, str]:
    """Load Yahoo credentials from environment variables named by config."""
    load_dotenv(ENV_PATH)

    email_address = os.getenv(username_env)
    app_password = os.getenv(password_env)

    if not email_address:
        raise ValueError(f"{username_env} is missing from .env.")

    if not app_password:
        raise ValueError(f"{password_env} is missing from .env.")

    return email_address, app_password


def decode_header_value(value: str | None) -> str:
    if not value:
        return ""

    decoded_parts: list[str] = []

    for part, encoding in decode_header(value):
        if isinstance(part, bytes):
            decoded_parts.append(
                part.decode(
                    encoding or "utf-8",
                    errors="replace",
                )
            )
        else:
            decoded_parts.append(part)

    return "".join(decoded_parts)


def decode_payload(message_part: Message) -> str:
    payload = message_part.get_payload(decode=True)

    if payload is None:
        return ""

    charset = message_part.get_content_charset() or "utf-8"

    return payload.decode(charset, errors="replace")


def extract_email_content(message: Message) -> tuple[str, str]:
    plain_text_parts: list[str] = []
    html_parts: list[str] = []

    if message.is_multipart():
        for part in message.walk():
            content_type = part.get_content_type()
            disposition = str(part.get("Content-Disposition", ""))

            if "attachment" in disposition.lower():
                continue

            if content_type == "text/plain":
                plain_text_parts.append(decode_payload(part))

            elif content_type == "text/html":
                html_parts.append(decode_payload(part))
    else:
        content_type = message.get_content_type()

        if content_type == "text/plain":
            plain_text_parts.append(decode_payload(message))

        elif content_type == "text/html":
            html_parts.append(decode_payload(message))

    plain_text = unescape(
        "\n".join(plain_text_parts).strip()
    )
    html = "\n".join(html_parts).strip()

    if plain_text:
        return plain_text, html

    if html:
        soup = BeautifulSoup(html, "html.parser")
        text = unescape(
            soup.get_text(separator="\n", strip=True)
        )
        return text, html

    return "", ""


def extract_links(html: str, text: str) -> list[str]:
    links: list[str] = []
    seen: set[str] = set()

    def add_link(url: str) -> None:
        cleaned_url = url.strip().rstrip(".,);]")

        if not cleaned_url.startswith(("http://", "https://")):
            return

        if cleaned_url in seen:
            return

        seen.add(cleaned_url)
        links.append(cleaned_url)

    # Preserve the order in which links appear in the HTML email.
    if html:
        soup = BeautifulSoup(html, "html.parser")

        for anchor in soup.find_all("a", href=True):
            add_link(anchor["href"])

    # Add plain-text URLs that were not already found in HTML.
    for url in re.findall(r'https?://[^\s<>"]+', text):
        add_link(url)

    return links


HEADER_FETCH_ITEMS = "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (MESSAGE-ID DATE SUBJECT FROM TO)])"
BODY_FETCH_ITEMS = "(BODY.PEEK[])"


def imap_since(value) -> str:
    """IMAP SEARCH date (RFC 3501 date-only, English month names)."""
    months = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
    return f"{value.day:02d}-{months[value.month - 1]}-{value.year:04d}"


def internal_date(response_meta) -> float | None:
    """Epoch seconds from the server's INTERNALDATE (the received time), if present."""
    from datetime import datetime
    if not isinstance(response_meta, bytes):
        return None
    match = re.search(rb'INTERNALDATE "([^"]+)"', response_meta)
    if not match:
        return None
    try:
        return datetime.strptime(match[1].decode("ascii").strip(), "%d-%b-%Y %H:%M:%S %z").timestamp()
    except (ValueError, UnicodeDecodeError):
        return None


def _header_metadata(header_bytes, message_id, folder_name, email_address, response_meta):
    header = message_from_bytes(header_bytes or b"")
    return {
        "message_id": message_id.decode(),
        "email_message_id": decode_header_value(header.get("Message-ID")),
        "folder": folder_name,
        "subject": decode_header_value(header.get("Subject")),
        "sender": decode_header_value(header.get("From")),
        "recipient": decode_header_value(header.get("To")),
        "mailbox_account": email_address,
        "date": header.get("Date", ""),
        "received_at": internal_date(response_meta),
    }


def _chronological_key(entry):
    from email.utils import parsedate_to_datetime
    stamp = entry.get("received_at")
    if stamp is None:
        try:
            parsed = parsedate_to_datetime(entry.get("date") or "")
            stamp = parsed.timestamp() if parsed.tzinfo is not None else None
        except (TypeError, ValueError, OverflowError):
            stamp = None
    return (stamp is None, stamp or 0.0, int(entry["message_id"]))


def same_email(header_entry, message: Message) -> bool:
    """The body fetched is the message whose headers were inventoried."""
    header_id = header_entry.get("email_message_id")
    body_id = decode_header_value(message.get("Message-ID"))
    if header_id or body_id:
        return header_id == body_id
    return (header_entry.get("subject") == decode_header_value(message.get("Subject"))
            and header_entry.get("sender") == decode_header_value(message.get("From"))
            and header_entry.get("date") == message.get("Date", ""))


def imap_quoted(value: str) -> str | None:
    """An IMAP quoted string (RFC 3501), or None when it cannot be quoted safely."""
    if not value or any(ch in value for ch in "\r\n") or not value.isascii():
        return None
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def folder_uidvalidity(mailbox) -> int | None:
    """The folder's UIDVALIDITY, or None when missing, ambiguous, malformed or not positive."""
    values = getattr(mailbox, "untagged_responses", {}).get("UIDVALIDITY") or []
    distinct = {bytes(value) if isinstance(value, (bytes, bytearray)) else str(value).encode()
                for value in values}
    if len(distinct) != 1:
        return None
    value = next(iter(distinct))
    if not re.fullmatch(rb"[1-9][0-9]*", value):
        return None
    return int(value)


def response_attributes(response) -> list[bytes] | None:
    """Top-level FETCH attribute tokens after the leading message number.

    Shared by ingestion and the observer: quoted strings stay whole and nested
    lists (e.g. FLAGS (...)) are skipped, so their contents are never read as
    top-level attributes. None when the response has no FETCH envelope.
    """
    if not isinstance(response, (bytes, bytearray)):
        return None
    envelope = re.match(rb"([1-9][0-9]*) \(", response)
    if not envelope:
        return None
    attributes = []
    nesting = 0
    for token in re.findall(rb'"(?:[^"\\]|\\.)*"|[()]|[^ ()"]+', response[envelope.end():]):
        if token == b"(":
            nesting += 1
        elif token == b")":
            if not nesting:
                break
            nesting -= 1
        elif not nesting:
            attributes.append(token)
    return attributes


def response_uids(response) -> list[bytes]:
    attributes = response_attributes(response) or []
    return [value for name, value in zip(attributes, attributes[1:]) if name.upper() == b"UID"]


def response_matches_uid(response, uid: bytes) -> bool:
    """A UID FETCH answer is attributable to ``uid`` only when it carries exactly
    one top-level UID attribute equal to it (missing, conflicting or repeated
    UID attributes are rejected)."""
    return response_uids(response) == [bytes(uid)]


def fetch_parts(data) -> list[tuple]:
    """The message parts of a FETCH answer, each as (complete metadata, literal).

    imaplib splits a FETCH response at its literal into (text before the literal,
    literal) followed by the rest of that response line, e.g. ``b' UID 123)'``.
    Attributes may appear on either side of the literal, so a part's metadata is
    the text before the literal plus that trailing fragment. The literal (the
    message content) is never read as metadata.
    """
    items = list(data or [])
    parts = []
    for index, item in enumerate(items):
        if isinstance(item, tuple):
            meta = item[0]
            following = items[index + 1] if index + 1 < len(items) else None
            if isinstance(meta, (bytes, bytearray)) and isinstance(following, (bytes, bytearray)):
                meta = bytes(meta) + bytes(following)
            parts.append((meta, item[1]))
    return parts


def _uid_list(data) -> list[bytes]:
    return data[0].split() if data and data[0] else []


def _fetch_headers(mailbox, uid: bytes, folder_name, email_address, observer):
    """One header-only UID FETCH. Returns (entry | None, failed: bool).

    A response that cannot be attributed to the requested UID is a failed
    retrieval: it never establishes an identity, clears work or is attributed.
    """
    from src.ingestion_observer import notify
    status, data = mailbox.uid("FETCH", uid, HEADER_FETCH_ITEMS)
    parts = fetch_parts(data)
    if status != "OK":
        return None, True
    if not parts:
        return None, False          # the command succeeded: no message has this UID
    if len(parts) != 1 or not response_matches_uid(parts[0][0], uid):
        return None, True
    part = parts[0]
    notify(observer, "fetched_metadata", mailbox, uid, part[0], by_uid=True)
    return _header_metadata(part[1], uid, folder_name, email_address, part[0]), False


def _relocate(mailbox, row, uidvalidity, folder_name, email_address, store, observer):
    """Find a pending email again. ('found', entry) | ('absent', None) | ('failed', None).

    Every candidate is accepted only when its computed key equals the row's
    key (headers only; no body). A failed command is never evidence of absence.
    """
    key = row["email_key"]
    searched_cleanly = True
    # 1. The recorded UID, only in its own folder, account and UIDVALIDITY epoch.
    if row["uid"] is not None and row["uidvalidity"] == uidvalidity and uidvalidity is not None:
        entry, failed = _fetch_headers(mailbox, str(row["uid"]).encode(), folder_name, email_address, observer)
        if failed:
            searched_cleanly = False
        elif entry is not None and (key is None or store.email_key(entry) == key):
            return "found", entry
        elif key is None:
            # A provisional locator cannot be relocated by anything but its UID.
            return ("absent" if entry is None and not failed else "failed"), None
    if key is None:
        return "failed", None
    # 2. Message-ID search, then 3. the received date (when there is no Message-ID).
    criteria = []
    quoted = imap_quoted(row.get("email_message_id") or "")
    if quoted:
        criteria.append("HEADER Message-ID " + quoted)
    elif row.get("received_at") is not None:
        from datetime import timedelta
        received = row["received_at"]
        criteria.append(f"SINCE {imap_since(received - timedelta(days=1))} BEFORE {imap_since(received + timedelta(days=2))}")
    else:
        return "failed", None        # no identity evidence to search with safely
    for criterion in criteria:
        status, data = mailbox.uid("SEARCH", None, criterion)
        if status != "OK":
            searched_cleanly = False
            continue
        for uid in _uid_list(data):
            entry, failed = _fetch_headers(mailbox, uid, folder_name, email_address, observer)
            if failed:
                searched_cleanly = False
            elif entry is not None and store.email_key(entry) == key:
                return "found", entry
    return ("absent" if searched_cleanly else "failed"), None


def read_messages(
    folder_name: str,
    limit: int | None = None,
    unread_only: bool = False,
    username_env: str = "YAHOO_EMAIL",
    password_env: str = "YAHOO_APP_PASSWORD",
    observer=None,
    since=None,
    is_processed=None,
    stats: dict | None = None,
    pending=None,
    canonical_key=None,
    attempted_keys: set | None = None,
) -> list[dict[str, Any]]:
    """Inventory a folder by UID and headers, then download only the bodies needed.

    P15 contract:
    - ``since`` (a date) bounds NEW discovery (UID SEARCH SINCE). Every message
      in that inventory is examined; ``limit`` is an explicit diagnostic cap.
    - P15 revision 2: with a ``pending`` store, every discovered UID is first
      recorded as a scoped locator (account, folder, UIDVALIDITY) before header
      retrieval; previously discovered unfinished emails outside the window are
      relocated (scoped UID, Message-ID, received date; headers verified by key)
      when due, so unfinished work never ages out. Never-discovered older mail
      is not searched.
    - Headers (with BODY.PEEK) decide whether the body is needed; processed
      emails are returned header-only (``already_processed``), never downloaded.
    - Bodies use BODY.PEEK[] on a read-only selection (no flag changes) and must
      match their headers; failures are per message (``retrieval_failed``).
    - Entries are returned oldest first; each email appears at most once.
    - Revision 3: ``canonical_key(entry)`` groups physical copies before any
      body retrieval; only the earliest copy of a canonical email is attempted,
      and ``attempted_keys`` (shared across the routes of one execution) keeps a
      canonical email to one attempt per execution. Other copies are counted in
      ``duplicate_physical_messages``.
    """
    from src.ingestion_observer import notify
    stats = {} if stats is None else stats
    for key in ("discovered", "header_fetches", "header_failures", "skipped_before_download",
                "bodies_downloaded", "body_failures", "identity_mismatches", "outside_limit",
                "relocated", "relocation_failures", "confirmed_missing", "deferred_retries",
                "duplicate_physical_messages"):
        stats.setdefault(key, 0)
    stats.setdefault("incomplete", False)
    stats.setdefault("uidvalidity_unavailable", False)
    attempted = attempted_keys if attempted_keys is not None else set()
    notify(observer, "progress", "missing_credentials")
    try:
        email_address, app_password = load_credentials(
            username_env=username_env,
            password_env=password_env,
        )
    except ValueError:
        notify(observer, "metric", credentials=0)
        raise
    notify(observer, "metric", credentials=1)
    notify(observer, "progress", "connect_failed")
    timeout_seconds = float(
        os.getenv(
            "YAHOO_IMAP_TIMEOUT_SECONDS",
            str(DEFAULT_IMAP_TIMEOUT_SECONDS),
        )
    )

    messages: list[dict[str, Any]] = []
    connection_errors = (imaplib.IMAP4.abort, OSError, TimeoutError, socket.timeout)
    finished = False

    def decide(entry) -> bool:
        """True when the email still needs processing (processed check, pending store)."""
        processed = is_processed is not None and is_processed(entry)
        if pending is not None:
            processed = pending.resolve(int(entry["message_id"]), entry) == "processed" or processed
        return not processed

    previous_socket_timeout = socket.getdefaulttimeout()
    socket.setdefaulttimeout(timeout_seconds)
    try:
        with imaplib.IMAP4_SSL(
            YAHOO_IMAP_SERVER,
            YAHOO_IMAP_PORT,
            timeout=timeout_seconds,
        ) as mailbox:
            notify(observer, "metric", connected=1)
            notify(observer, "progress", "auth_failed")
            mailbox.login(email_address, app_password)

            notify(observer, "metric", authenticated=1)
            notify(observer, "progress", "folder_failed")
            status, _ = mailbox.select(
                folder_name,
                readonly=True,
            )

            if status != "OK":
                raise RuntimeError(
                    f"Unable to open Yahoo folder: {folder_name}"
                )
            uidvalidity = folder_uidvalidity(mailbox)
            stats["uidvalidity_unavailable"] = uidvalidity is None
            if pending is not None:
                pending.bind(email_address, uidvalidity)

            search_filter = "UNSEEN" if unread_only else "ALL"
            criteria = search_filter
            if since is not None:
                criteria = ("UNSEEN " if unread_only else "") + "SINCE " + imap_since(since)

            notify(observer, "metric", folder_selected=1, **{"search_" + search_filter.lower(): 1},
                   **({"search_since": 1} if since is not None else {}))
            notify(observer, "progress", "search_failed")
            status, search_data = mailbox.uid(
                "SEARCH",
                None,
                criteria,
            )

            if status != "OK":
                raise RuntimeError(
                    f"Unable to search Yahoo folder: {folder_name}"
                )

            # A finite inventory: mail arriving later waits for the next run.
            uids = _uid_list(search_data)
            stats["discovered"] = len(uids)
            notify(observer, "progress", "partial")
            if pending is not None:
                # Before any header retrieval: the discovered work is durable.
                pending.register_inventory([int(uid) for uid in uids])

            inventory: list[dict[str, Any]] = []
            try:
                for uid in uids:
                    stats["header_fetches"] += 1
                    notify(observer, "metric", fetch_attempts=1, header_fetches=1)
                    try:
                        entry, failed = _fetch_headers(mailbox, uid, folder_name, email_address, observer)
                    except connection_errors:
                        raise
                    except imaplib.IMAP4.error:
                        entry, failed = None, True
                    except Exception:
                        notify(observer, "metric", fetched=1, mime_started=1, mime_failures=1)
                        stats["header_failures"] += 1
                        if pending is not None:
                            pending.header_failed(int(uid))
                        continue
                    if entry is None:
                        stats["header_failures"] += 1
                        notify(observer, "metric", fetch_failures=1)
                        if pending is not None:
                            pending.header_failed(int(uid))
                        continue
                    notify(observer, "metric", fetched=1, mime_started=1, normalized=1)
                    inventory.append(entry)
            except connection_errors:
                stats["incomplete"] = True

            inventory.sort(key=_chronological_key)
            header_entries = list(inventory)
            if canonical_key is not None:
                # Earliest valid copy per canonical email; once per execution.
                selected = []
                for entry in inventory:
                    key = canonical_key(entry)
                    if key in attempted:
                        stats["duplicate_physical_messages"] += 1
                        if pending is not None:
                            pending.drop_locator(int(entry["message_id"]))
                        continue
                    attempted.add(key)
                    selected.append(entry)
                inventory = selected
            if limit is not None and limit >= 0 and len(inventory) > limit:
                # Explicit diagnostic cap only: the newest N, still oldest first.
                stats["outside_limit"] = len(inventory) - limit
                inventory = inventory[len(inventory) - limit:] if limit else []
            notify(observer, "metric", matches=len(uids), selected=len(inventory),
                   outside_limit=stats["outside_limit"])

            entries = [dict(entry, _needs_body=None) for entry in inventory]
            # Previously discovered unfinished work outside the current inventory.
            if pending is not None and not stats["incomplete"]:
                # Everything this run's window search found is excluded, including
                # messages left out by a diagnostic cap or whose headers failed:
                # each email is attempted at most once per execution.
                keys = {pending.email_key(entry) for entry in header_entries} | set(attempted)
                seen_uids = {int(uid) for uid in uids}
                try:
                    for row in pending.relocation_candidates(keys, seen_uids):
                        try:
                            outcome, entry = _relocate(mailbox, row, uidvalidity, folder_name, email_address,
                                                       pending, observer)
                        except connection_errors:
                            raise
                        except imaplib.IMAP4.error:
                            outcome, entry = "failed", None
                        if outcome == "failed":
                            stats["relocation_failures"] += 1
                            pending.counts["relocation_failures"] += 1
                            continue
                        if outcome == "absent":
                            stats["confirmed_missing"] += 1
                            pending.counts["pending_missing"] += 1
                            pending.mark_missing(row)
                            continue
                        uid_value = int(entry["message_id"])
                        if uid_value in seen_uids or pending.email_key(entry) in keys:
                            continue          # already in this run's inventory: once per execution
                        verdict = pending.resolve(uid_value, entry)
                        if verdict == "processed":
                            continue
                        refreshed = dict(row, missing_since=None)
                        if row["email_key"] is not None and not pending.parse_due(refreshed):
                            stats["deferred_retries"] += 1
                            pending.counts["pending_waiting"] += 1
                            continue          # found again, but its retry interval has not elapsed
                        stats["relocated"] += 1
                        pending.counts["pending_relocated"] += 1
                        pending.counts["pending_due"] += 1
                        seen_uids.add(uid_value)
                        keys.add(pending.email_key(entry))
                        attempted.add(canonical_key(entry) if canonical_key is not None else pending.email_key(entry))
                        entries.append(dict(entry, relocated=True, _needs_body=True))
                except connection_errors:
                    stats["incomplete"] = True
                entries.sort(key=_chronological_key)

            for entry in entries:
                needs_body = entry.pop("_needs_body")
                if stats["incomplete"]:
                    messages.append(dict(entry, retrieval_failed=True, retrieval_reason="connection_lost"))
                    continue
                if needs_body is None and not decide(entry):
                    stats["skipped_before_download"] += 1
                    notify(observer, "metric", skipped_before_download=1)
                    messages.append(dict(entry, already_processed=True))
                    continue
                try:
                    status, data = mailbox.uid("FETCH", entry["message_id"].encode(), BODY_FETCH_ITEMS)
                except connection_errors:
                    stats["incomplete"] = True
                    messages.append(dict(entry, retrieval_failed=True, retrieval_reason="connection_lost"))
                    continue
                except imaplib.IMAP4.error:
                    status, data = "NO", None
                parts = fetch_parts(data)
                raw_email = parts[0][1] if len(parts) == 1 else None
                if raw_email and not response_matches_uid(parts[0][0], entry["message_id"].encode()):
                    raw_email = None        # not attributable to the requested UID
                if status != "OK" or not raw_email:
                    stats["body_failures"] += 1
                    notify(observer, "metric", fetch_failures=1, body_failures=1)
                    messages.append(dict(entry, retrieval_failed=True, retrieval_reason="body_fetch_failed"))
                    continue
                stats["bodies_downloaded"] += 1
                notify(observer, "metric", bodies_downloaded=1)
                try:
                    message = message_from_bytes(raw_email)
                    if not same_email(entry, message):
                        stats["identity_mismatches"] += 1
                        notify(observer, "metric", fetch_failures=1, identity_mismatches=1)
                        messages.append(dict(entry, retrieval_failed=True, retrieval_reason="identity_mismatch"))
                        continue
                    text, html = extract_email_content(message)
                    links = extract_links(html, text)
                except Exception:
                    notify(observer, "metric", mime_failures=1)
                    messages.append(dict(entry, retrieval_failed=True, retrieval_reason="mime_failed"))
                    continue
                messages.append(dict(entry, text=text, html=html, links=links))
            if stats["incomplete"]:
                notify(observer, "metric", incomplete=1)
            finished = True
    except connection_errors as error:
        if finished:
            pass   # e.g. the logout on exit failed after every message was handled
        elif not messages and not stats["discovered"]:
            raise RuntimeError(
                f"Yahoo IMAP could not read folder: {folder_name}"
            ) from error
        else:
            stats["incomplete"] = True
            notify(observer, "metric", incomplete=1)
    except imaplib.IMAP4.error as error:
        raise RuntimeError(
            f"Yahoo IMAP could not read folder: {folder_name}"
        ) from error
    finally:
        socket.setdefaulttimeout(previous_socket_timeout)

    return messages
