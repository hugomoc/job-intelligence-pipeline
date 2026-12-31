"""Which jobs are closed, from the pages the application opened and from my own mark.

``src/enrichment/closed_notice.py`` reads one page. This module stores what each page said
(one row per record and link) and my own Closed mark, and answers for the whole job:

- Closed on the verified employer page closes every copy.
- Closed on one job site closes that copy only, unless no other usable link is left.
- My mark covers every copy. Applied always wins: nothing here writes a status.
- An inconclusive check never reopens a closed job. A page that shows the job open does.
- An alert that arrives after the closing asks for a new check.
- Descriptions saved before pages were checked are read once, for jobs without a stored check.

No record is ever deleted: undoing a mark is stored as ``WITHDRAWN``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from src.enrichment.closed_notice import CLOSED, OPEN, POSSIBLY_CLOSED, UNKNOWN, PageState

TABLE = "job_closures"
MINE = ""                       # page_url of my own mark
NOT_CLOSED = "NOT_CLOSED"       # I said the job is open although a page says otherwise
WITHDRAWN = "WITHDRAWN"         # my mark was undone
SAVED_NOTICE = "SAVED_NOTICE"   # a saved description has a notice, but an alert came later: check once
SAVED_READ = "SAVED_DESCRIPTIONS_READ"      # the one row without a record: the saved descriptions were read
RECHECK_AFTER = timedelta(hours=24)
LEFT_OUT = "posting check: left out for time"   # page_url of the row that gives a job the first place in the next check

_SCHEMA = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    record_key VARCHAR NOT NULL,
    page_url VARCHAR NOT NULL,
    final_url VARCHAR,
    state VARCHAR NOT NULL,
    notice VARCHAR,
    state_at TIMESTAMPTZ NOT NULL,
    checked_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (record_key, page_url)
)"""
_ROW = ("record_key", "page_url", "final_url", "state", "notice", "state_at", "checked_at")
DEFAULTS = dict(job_closed=False, job_closed_at=None, job_closed_note=None, job_possibly_closed=False,
                copy_closed=False, copy_possibly_closed=False, closed_check_due=False, saved_check_due=False,
                job_page_checked_at=None)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _exists(connection, table) -> bool:
    from src.database import table_exists
    return table_exists(connection, table)


def initialize(connection) -> None:
    """Create the table once, starting from the employer pages already recorded as closed."""
    if _exists(connection, TABLE):
        return
    connection.execute(_SCHEMA)
    if not _exists(connection, "job_actionability") or not _exists(connection, "job_enrichment_attempts"):
        return
    from src.actionability import recorded_exclusion_record
    cursor = connection.execute("SELECT * FROM job_actionability JOIN (SELECT record_key, official_job_url "
                                "FROM job_enrichment_attempts) USING (record_key)")
    names = [column[0] for column in cursor.description]
    for values in cursor.fetchall():
        row = dict(zip(names, values))
        record = recorded_exclusion_record(row)
        if record and record["status"] == "INACTIVE":
            when = datetime.fromisoformat(str(record["checked_at"]).replace("Z", "+00:00"))
            _write(connection, row["record_key"], link_key(row["official_job_url"]), None, CLOSED,
                   record.get("reason") or "", when, when)


def link_key(url) -> str:
    from src.enrichment.retrieval_policy import gated_url_key
    return gated_url_key(str(url or "").strip()) if url else ""


def _write(connection, record_key, page_url, final_url, state, notice, state_at, checked_at) -> None:
    connection.execute(f"INSERT OR REPLACE INTO {TABLE} VALUES (?, ?, ?, ?, ?, ?, ?)",
                       [record_key, page_url, final_url, state, notice, state_at, checked_at])


# --- Links -----------------------------------------------------------------------------

def _is_web(url) -> bool:
    return str(url or "").casefold().startswith(("http://", "https://"))


def usable_links(copy) -> dict[str, tuple[str, str]]:
    """{link key: (url, 'employer' or 'site')} of the links a person could open for this copy."""
    from src.actionability import trusted_key
    from src.enrichment.retrieval_policy import unsafe_alert_link, unsafe_recovered_link
    links = {}
    official = copy.get("official_job_url")
    if _is_web(official) and not unsafe_recovered_link(copy, "official_job_url"):
        links[link_key(official)] = (official, "employer" if trusted_key(copy) else "site")
    matched = copy.get("resolved_candidate_url")
    if copy.get("official_url_status") == "MATCHED_UNVERIFIED" and _is_web(matched) and not (
            unsafe_recovered_link(copy, "resolved_candidate_url")):
        links.setdefault(link_key(matched), (matched, "site"))
    if _is_web(copy.get("apply_url")) and not unsafe_alert_link(copy):
        links.setdefault(link_key(copy["apply_url"]), (copy["apply_url"], "site"))
    return links


def checkable_links(copy) -> dict[str, tuple[str, str]]:
    """The usable links the application may open: never a protected or an unproven one."""
    from src.enrichment.retrieval_policy import classify_blocked_destination
    unproven = link_key(copy.get("apply_url")) if copy.get("link_unproven") else None
    return {key: link for key, link in usable_links(copy).items()
            if key != unproven and not classify_blocked_destination(link[0])}


def not_checked(job) -> bool:
    """The job has a link, but none the application may open (ZipRecruiter, Lensa, Indeed trackers)."""
    copies = [job, *job.get("job_copies", ())]
    return any(_is_web(copy.get(name)) for copy in copies for name in ("apply_url", "official_job_url")) and not any(
        checkable_links(copy) for copy in copies)


# --- Reading ---------------------------------------------------------------------------

def _rows(connection, record_keys=None):
    if not _exists(connection, TABLE):
        return []
    where, values = (f" WHERE record_key <> '' AND page_url <> '{LEFT_OUT}'", []) if record_keys is None else (
        f" WHERE page_url <> '{LEFT_OUT}' AND record_key IN (SELECT unnest(?::VARCHAR[]))", [list(record_keys)])
    return [dict(zip(_ROW, row)) for row in connection.execute(f"SELECT {', '.join(_ROW)} FROM {TABLE}{where}",
                                                               values).fetchall()]


def _columns(connection, table) -> set[str]:
    return {row[0] for row in connection.execute("SELECT column_name FROM information_schema.columns "
                                                 "WHERE table_schema = 'main' AND table_name = ?", [table]).fetchall()}


def _copies(connection, record_keys) -> dict[str, list[dict]]:
    """Every copy of the records' jobs with its links, by job."""
    from src import job_groups
    grouped = job_groups.active(connection)
    keys = job_groups.whole_jobs(connection, record_keys)
    attempts = _columns(connection, "job_enrichment_attempts")
    fields = {"official_job_url": "official_job_url", "official_url_status": "official_url_status",
              "verified_posting_key": "verified_posting_key", "verified_posting_key_source": "verified_posting_key_source",
              "verified_posting_key_trust": "verified_posting_key_trust", "resolved_candidate_url": "final_url",
              "enrichment_error_message": "error_message", "enrichment_status": "status"}
    selected = ", ".join(f"a.{column} AS {name}" if column in attempts else f"NULL AS {name}"
                         for name, column in fields.items())
    group = ("coalesce(g.job_group, r.record_key) AS job, g.posting_group, coalesce(g.alert_at, r.discovered_at) AS alert_at, "
             "coalesce(g.link_unproven, false) AS link_unproven" if grouped else
             "r.record_key AS job, NULL AS posting_group, r.discovered_at AS alert_at, false AS link_unproven")
    cursor = connection.execute(
        f"SELECT r.record_key, r.source, r.apply_url, {group}, {selected} FROM raw_jobs r"
        + (" LEFT JOIN job_groups g USING (record_key)" if grouped else "")
        + (" LEFT JOIN job_enrichment_attempts a USING (record_key)" if attempts else "")
        + " WHERE r.record_key IN (SELECT unnest(?::VARCHAR[])) ORDER BY r.record_key", [keys])
    names = [column[0] for column in cursor.description]
    jobs = defaultdict(list)
    for values in cursor.fetchall():
        copy = dict(zip(names, values))
        jobs[copy["job"]].append(copy)
    return jobs


def _utc(value):
    return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


def _evaluate(copies, rows, now) -> dict[str, dict]:
    """The closed state of one job, for each of its copies."""
    links = {copy["record_key"]: usable_links(copy) for copy in copies}
    alert = max((_utc(copy["alert_at"]) for copy in copies if copy["alert_at"]), default=None)
    mine = max((row for copy in copies for row in rows.get(copy["record_key"], ())
                if row["page_url"] == MINE and row["state"] in (CLOSED, NOT_CLOSED)),
               key=lambda row: (row["state_at"], row["record_key"]), default=None)

    # What each current link of the job last showed. Rows of a replaced link no longer count.
    seen: dict[str, dict] = {}
    employer, checks, waiting = [], [], False
    strength = {CLOSED: 2, OPEN: 2, POSSIBLY_CLOSED: 1}     # an inconclusive check never replaces a conclusive one
    for copy in copies:
        unproven = link_key(copy["apply_url"]) if copy["link_unproven"] else None
        for row in rows.get(copy["record_key"], ()):
            if row["page_url"] == MINE or row["page_url"] == unproven or row["page_url"] not in links[copy["record_key"]]:
                continue
            row = dict(row, source=copy["source"], kind=links[copy["record_key"]][row["page_url"]][1])
            if row["kind"] == "employer":
                employer.append(row)
            if row["state"] == SAVED_NOTICE and row["checked_at"] == row["state_at"]:
                waiting = True                          # the page itself was never checked
            else:
                checks.append(row["checked_at"])
            keys = {row["page_url"]}
            # The same posting on the same site, alerted again under another address, and the page it opens.
            for other in copies:
                for key, (url, kind) in links[other["record_key"]].items():
                    if key == row["final_url"] or (
                            row["kind"] == kind == "site" and copy["posting_group"] and not other["link_unproven"]
                            and other["posting_group"] == copy["posting_group"] and other["source"] == copy["source"]
                            and row["page_url"] == link_key(copy["apply_url"]) and url == other["apply_url"]):
                        keys.add(key)
            for key in keys:
                if key not in seen or (strength.get(row["state"], 0), row["state_at"]) > (
                        strength.get(seen[key]["state"], 0), seen[key]["state_at"]):
                    seen[key] = row
    conclusive = [row for row in employer if row["state"] in (CLOSED, OPEN)]
    on_employer = max(conclusive, key=lambda row: (row["state_at"], row["state"] == CLOSED), default=None)
    usable = {key for found in links.values() for key in found}
    shut = {key for key, row in seen.items() if row["state"] == CLOSED}
    maybe = {key for key, row in seen.items() if row["state"] == POSSIBLY_CLOSED}

    evidence = None
    if on_employer and on_employer["state"] == CLOSED:
        evidence = on_employer
    elif shut and usable <= shut:
        evidence = max((seen[key] for key in shut), key=lambda row: row["state_at"])
    possibly = bool(maybe and usable <= shut | maybe) or any(
        row["state"] == POSSIBLY_CLOSED and row["state_at"] >= (on_employer or row)["state_at"] for row in employer)

    closed_at = note = None
    if mine and mine["state"] == NOT_CLOSED:
        possibly = possibly or evidence is not None     # my answer stands; the page's notice stays visible
    elif mine:
        reopened = alert and alert > mine["state_at"] and any(
            row["state"] == OPEN and row["state_at"] > alert for row in seen.values())
        if not reopened:
            closed_at, note = mine["state_at"], "Closed by you"
    if closed_at is None and evidence and not (mine and mine["state"] == NOT_CLOSED):
        place = "the employer's page" if evidence["kind"] == "employer" else evidence["source"] or "its page"
        closed_at = evidence["state_at"]
        note = f"Closed on {place}" + (f": \u201c{evidence['notice']}\u201d" if evidence["notice"] else "")
    checked = max(checks, default=None)
    # A newer alert asks for a check, also when its new link already brought the job back to the list.
    last_closed = max([row["state_at"] for row in (*seen.values(), *employer) if row["state"] == CLOSED]
                      + ([closed_at] if closed_at else []), default=None)
    due = bool(last_closed and alert and alert > last_closed
               and (checked is None or checked < alert or now - checked >= RECHECK_AFTER))
    waiting = waiting and checked is None and closed_at is None     # one check of the job is enough
    states = {}
    for copy in copies:
        own = set(links[copy["record_key"]])
        states[copy["record_key"]] = dict(
            job_closed=closed_at is not None, job_closed_at=closed_at, job_closed_note=note,
            job_possibly_closed=bool(possibly and closed_at is None),
            copy_closed=bool(own and own <= shut), copy_possibly_closed=bool(own & maybe),
            closed_check_due=due or waiting, saved_check_due=waiting, job_page_checked_at=checked)
    return states


def states(connection, record_keys=None, now=None) -> dict[str, dict]:
    """The closed state of every record whose job has any stored check or mark."""
    if record_keys is None and now is None:
        from src.database import kept
        return kept("closed states", lambda: _states(connection))
    return _states(connection, record_keys, now)


def _states(connection, record_keys=None, now=None) -> dict[str, dict]:
    if not _exists(connection, TABLE) or not _exists(connection, "raw_jobs"):
        return {}
    if record_keys is not None:
        from src import job_groups
        record_keys = job_groups.whole_jobs(connection, record_keys)
    by_record = defaultdict(list)
    for row in _rows(connection, record_keys):
        by_record[row["record_key"]].append(row)
    if not by_record:
        return {}
    found = {}
    for copies in _copies(connection, by_record).values():
        found.update(_evaluate(copies, by_record, now or _now()))
    return found


def attach(connection, jobs) -> list[dict]:
    found = states(connection)
    for job in jobs:
        job.update(found.get(job["record_key"], DEFAULTS))
    return jobs


def closed_records(connection) -> set[str]:
    """Every copy of a closed job: not listed as New, scored or searched."""
    return {key for key, state in states(connection).items() if state["job_closed"]}


def is_closed(job) -> bool:
    """A closed job in my lists. Applied and Removed keep their own place."""
    return bool(job.get("job_closed")) and str(job.get("application_status") or "new") == "new"


# --- What a page said ------------------------------------------------------------------

def reading(job, result) -> PageState:
    """The page's state for this job. A page that names another job says nothing about this one."""
    from src.enrichment.closed_notice import redirected_away
    from src.enrichment.job_identity import validate_job_identity
    state = PageState(result.page_state or UNKNOWN, result.page_notice)
    if (state.state in (CLOSED, OPEN) and result.resolved_title and result.resolved_company
            and not redirected_away(result.requested_url, result.final_url)
            and not validate_job_identity(original_title=job.get("title"), original_company=job.get("company_name"),
                                          resolved_title=result.resolved_title,
                                          resolved_company=result.resolved_company).accepted):
        return PageState(UNKNOWN, "The page names another job")
    return state


def record_page(connection, record_key, url, state: PageState, *, final_url=None, now=None) -> None:
    """Store what one opened page said. An inconclusive answer keeps the last conclusive one."""
    initialize(connection)
    now, key = now or _now(), link_key(url)
    if not key:
        return
    before = next((row for row in _rows(connection, [record_key]) if row["page_url"] == key), None)
    keeps = before is not None and (state.state == UNKNOWN or (state.state == POSSIBLY_CLOSED and before["state"] == CLOSED))
    if keeps:
        _write(connection, record_key, key, before["final_url"], before["state"], before["notice"], before["state_at"], now)
    else:
        _write(connection, record_key, key, link_key(final_url) or None, state.state, state.notice, now, now)


def left_out_for_time(connection) -> set[str]:
    """The records whose job the last posting check left out because its time was over."""
    if not _exists(connection, TABLE):
        return set()
    return {key for key, in connection.execute(f"SELECT record_key FROM {TABLE} WHERE page_url = ? AND state = ?",
                                               [LEFT_OUT, LEFT_OUT]).fetchall()}


def save_left_out_for_time(connection, left_out, considered, now=None) -> None:
    """``left_out`` come first in the next check; the other ``considered`` records lose that place.

    It says nothing about a page: ``states`` never reads it."""
    before = left_out_for_time(connection)
    if not left_out and not before & set(considered):
        return
    initialize(connection)
    now = now or _now()
    for key in sorted(left_out):
        _write(connection, key, LEFT_OUT, None, LEFT_OUT, "", now, now)
    for key in sorted(before & set(considered) - set(left_out)):
        _write(connection, key, LEFT_OUT, None, WITHDRAWN, "", now, now)


def record_enrichment_pages(job, official_resolution=None) -> None:
    """Store the pages enrichment opened for this job. Called before anything else is saved."""
    pages = list(job.pop("opened_job_pages", ()))
    fetched = getattr(official_resolution, "description_result", None)
    if fetched is not None and official_resolution.status in ("FOUND_VERIFIED", "MATCHED_UNVERIFIED"):
        pages.append((official_resolution.official_job_url or fetched.final_url, fetched))
    known = {}
    for url, result in pages:
        if result is None or not url or (job.get("link_unproven") and url == job.get("apply_url")):
            continue                                    # an unproven link may open a different job
        state = reading(job, result)
        if state.state != UNKNOWN:
            known[url] = (state, result.final_url)
    if not known:
        return
    from src.database import get_connection
    with get_connection() as connection:
        for url, (state, final_url) in known.items():
            record_page(connection, job["record_key"], url, state, final_url=final_url)


# --- Descriptions saved before pages were checked ----------------------------------------

def _saved_page(copy) -> str | None:
    """The key of the copy's link that a saved description came from, or None if that is not known."""
    from src.verified_posting_identity import description_hash
    links, alert = usable_links(copy), link_key(copy["apply_url"])
    page = copy["page_url"]
    if page and copy["description_hash"] and copy["description_hash"] != description_hash(copy["description"]):
        page = None                                     # the last attempt opened another page
    if page and link_key(page) in links:
        return link_key(page)
    same_site = not page or urlsplit(page).hostname == urlsplit(str(copy["apply_url"] or "")).hostname
    return alert if alert in links and same_site else None


def read_saved_descriptions(connection, now=None) -> dict[str, PageState]:
    """Once: store the closed notices that descriptions saved earlier already contain.

    Only for jobs without a stored page check, and never from text that may be another job's or
    that the user pasted. The closing is dated when the description was saved; a later alert
    asks for one check instead. Descriptions and statuses are not changed.
    """
    initialize(connection)
    if connection.execute(f"SELECT count(*) FROM {TABLE} WHERE record_key = ''").fetchone()[0]:
        return {}
    from src.description_attachment import active_attachment_record_keys
    from src.enrichment.closed_notice import saved_text_state
    attempts, raw = _columns(connection, "job_enrichment_attempts"), _columns(connection, "raw_jobs")
    column = lambda name: f"a.{name}" if name in attempts else "NULL"       # noqa: E731
    saved_at = "r.description_updated_at" if "description_updated_at" in raw else "NULL"
    pasted, saved = active_attachment_record_keys(connection), {}
    for key, text, at, *page in connection.execute(
            f"SELECT r.record_key, r.description, {saved_at}, {column('final_url')}, {column('description_hash')} FROM raw_jobs r"
            + (" LEFT JOIN job_enrichment_attempts a USING (record_key)" if attempts else "")
            + " WHERE r.description <> ''"
            + (f" AND coalesce({column('status')}, '') <> 'resolution_rejected'"
               f" AND NOT coalesce({column('reused_description')}, false)" if attempts else "")).fetchall():
        if key not in pasted and (state := saved_text_state(text)).state != UNKNOWN:
            saved[key] = dict(zip(("page_url", "description_hash"), page), description=text, saved_at=_utc(at), notice=state)
    checked = {row["record_key"] for row in _rows(connection) if row["page_url"] != MINE}
    if _exists(connection, "job_actionability"):
        # Without an employer link that check opened no page.
        checked |= {key for key, in connection.execute(
            "SELECT record_key FROM job_actionability WHERE actionability_official_url <> ''").fetchall()}
    found, rows = {}, []
    for copies in (_copies(connection, saved) if saved else {}).values():
        if any(copy["record_key"] in checked for copy in copies):
            continue
        alert = max((_utc(copy["alert_at"]) for copy in copies if copy["alert_at"]), default=None)
        for copy in copies:
            entry = saved.get(copy["record_key"])
            if entry is None or copy["link_unproven"] or not (page := _saved_page(copy | entry)):
                continue
            state, at = entry["notice"], entry["saved_at"]
            if at is None or alert and alert > at:
                state = PageState(SAVED_NOTICE, state.notice, state.where)
            at = at or alert or now or _now()
            found[copy["record_key"]] = state
            rows.append((copy["record_key"], page, None, state.state, state.notice, at, at))
    now = now or _now()
    connection.execute("BEGIN TRANSACTION")
    try:
        for row in rows:
            _write(connection, *row)
        _write(connection, "", MINE, None, SAVED_READ, "", now, now)
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise
    return found


# --- My own mark -----------------------------------------------------------------------

@dataclass(frozen=True)
class ClosedChange:
    record_key: str
    saved: bool
    previous: tuple | None                              # my earlier mark on this record, for Undo
    overlays: dict[str, dict]


def _overlays(connection, record_key) -> dict[str, dict]:
    from src import job_groups
    found = states(connection, [record_key])
    return {key: found.get(key, dict(DEFAULTS)) for key in job_groups.whole_jobs(connection, [record_key])}


def _applied(connection, record_key) -> bool:
    from src import job_groups
    return bool(connection.execute(
        "SELECT count(*) FROM application_status WHERE status = 'applied' AND record_key IN (SELECT unnest(?::VARCHAR[]))",
        [job_groups.whole_jobs(connection, [record_key])]).fetchone()[0])


def _in_transaction(work):
    from src.database import get_connection
    with get_connection() as connection:
        initialize(connection)
        connection.execute("BEGIN TRANSACTION")
        try:
            change = work(connection)
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
    return change


def mark_closed(record_key: str, now=None) -> ClosedChange:
    """My Closed button. Covers every copy; a job I applied to is left as it is."""
    now = now or _now()

    def work(connection):
        if _applied(connection, record_key):
            return ClosedChange(record_key, False, None, _overlays(connection, record_key))
        before = next((row for row in _rows(connection, [record_key]) if row["page_url"] == MINE), None)
        _write(connection, record_key, MINE, None, CLOSED, "", now, now)
        return ClosedChange(record_key, True, tuple(before[name] for name in _ROW) if before else None,
                            _overlays(connection, record_key))
    return _in_transaction(work)


def undo_mark(change: ClosedChange, now=None) -> ClosedChange:
    """Put back exactly what my last Closed click replaced."""
    now = now or _now()

    def work(connection):
        _write(connection, *(change.previous or (change.record_key, MINE, None, WITHDRAWN, "", now, now)))
        return ClosedChange(change.record_key, True, None, _overlays(connection, change.record_key))
    return _in_transaction(work)


def reopen(record_key: str, now=None) -> ClosedChange:
    """The job is not closed. My answer also stands against a page that says it is."""
    now = now or _now()

    def work(connection):
        from src import job_groups
        for row in _rows(connection, job_groups.whole_jobs(connection, [record_key])):
            if row["page_url"] == MINE and row["state"] == CLOSED:
                _write(connection, row["record_key"], MINE, None, WITHDRAWN, "", now, now)
        if states(connection, [record_key], now).get(record_key, DEFAULTS)["job_closed"]:
            _write(connection, record_key, MINE, None, NOT_CLOSED, "", now, now)
        return ClosedChange(record_key, True, None, _overlays(connection, record_key))
    return _in_transaction(work)
