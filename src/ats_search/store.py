"""What the job board search keeps: search dates, company boards, every posting it saw, and the saved jobs.

A posting stays in ``ats_jobs`` whatever a filter says, with one reason. Only postings that pass, or
that the user keeps, become jobs of the application (``raw_jobs``). A posting that is already there,
by its link or by the duplicate rules (``duplicate_jobs``), updates that job instead: the job board's
title, location, description and link win; its source, dates, notes and status stay.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from functools import lru_cache
import hashlib

from src import database
from src.ats_search import boards as sites
from src.ats_search import filters, page_text
from src.ats_search.boards import Board, Listing
from src.ats_search.settings import Settings, normalized
from src.enrichment.company_pages import save_link as save_page

JOBS, BOARDS, DATES = "ats_jobs", "ats_boards", "ats_search_dates"
FOLDER = "Job board search"
_ORIGIN = "ats:"                        # email_message_id of a job this search saved itself
MAX_READS = 3                           # a posting that cannot be read this often is listed as such

_COLUMNS = {
    "posting_key": "VARCHAR", "site": "VARCHAR", "tenant": "VARCHAR", "posting_id": "VARCHAR", "url": "VARCHAR",
    "title": "VARCHAR", "company": "VARCHAR", "location": "VARCHAR", "description": "VARCHAR", "posted": "VARCHAR",
    "closed": "BOOLEAN", "place": "VARCHAR", "reason_kind": "VARCHAR", "reason": "VARCHAR", "kept": "BOOLEAN",
    "reads": "INTEGER", "listed_hash": "VARCHAR", "saved_hash": "VARCHAR", "record_key": "VARCHAR",
    "first_seen": "TIMESTAMPTZ", "last_seen": "TIMESTAMPTZ", "text_from": "VARCHAR",
}


def initialize(connection) -> None:
    columns = ", ".join(f"{name} {kind}" for name, kind in _COLUMNS.items())
    connection.execute(f"CREATE TABLE IF NOT EXISTS {JOBS} ({columns})")
    connection.execute(f"ALTER TABLE {JOBS} ADD COLUMN IF NOT EXISTS text_from VARCHAR")
    connection.execute(f"""CREATE TABLE IF NOT EXISTS {BOARDS} (
        site VARCHAR, board_key VARCHAR, tenant VARCHAR, company VARCHAR, read_on DATE, complete BOOLEAN,
        PRIMARY KEY (site, board_key))""")
    connection.execute(f"CREATE TABLE IF NOT EXISTS {DATES} (site VARCHAR, role VARCHAR, searched_on DATE, PRIMARY KEY (site, role))")


def exists(connection) -> bool:
    return database.table_exists(connection, JOBS)


# --- Search dates ----------------------------------------------------------------------

def search_dates(connection) -> dict[tuple[str, str], date]:
    return {(site, role): day for site, role, day in connection.execute(
        f"SELECT site, role, searched_on FROM {DATES}").fetchall()}


def save_search_date(connection, site: str, roles, day: date) -> None:
    for role in roles:
        connection.execute(f"INSERT OR REPLACE INTO {DATES} VALUES (?, ?, ?)", [site, normalized(role), day])


# --- Boards and links --------------------------------------------------------------------

def known_links(connection) -> tuple[dict[tuple, Board], dict[str, list[str]]]:
    """({board key: board}, {posting key: records}) named by the links of the saved jobs."""
    from src import job_groups
    unproven = job_groups.unproven_records(connection)
    links = [(key, url) for key, url in connection.execute("SELECT record_key, apply_url FROM raw_jobs").fetchall()
             if key not in unproven]
    if database.table_exists(connection, "job_enrichment_attempts"):
        links += connection.execute("""
            SELECT record_key, official_job_url FROM job_enrichment_attempts
            WHERE official_url_status = 'FOUND_VERIFIED' AND official_job_url IS NOT NULL
            UNION ALL SELECT record_key, final_url FROM job_enrichment_attempts
            WHERE final_url IS NOT NULL AND (official_url_status = 'MATCHED_UNVERIFIED' OR status = 'enriched')
        """).fetchall()
    found, postings = {}, {}
    for record_key, url in links:
        listing = sites.named(url)
        if listing is None:
            continue
        if listing.tenant:
            found.setdefault(listing.board.key, listing.board)
        if listing.posting_id and record_key not in postings.setdefault(listing.key, []):
            postings[listing.key].append(record_key)
    return found, postings


@dataclass
class SavedBoard:
    board: Board
    read_on: date | None = None
    complete: bool = False


def saved_boards(connection) -> dict[tuple, SavedBoard]:
    return {(site, key): SavedBoard(Board(site, tenant, company or ""), day, bool(complete))
            for site, key, tenant, company, day, complete in connection.execute(
                f"SELECT site, board_key, tenant, company, read_on, complete FROM {BOARDS}").fetchall()
            if site in sites.SITES}


def save_board(connection, saved: SavedBoard) -> None:
    site, key = saved.board.key
    connection.execute(f"INSERT OR REPLACE INTO {BOARDS} VALUES (?, ?, ?, ?, ?, ?)", [
        site, key, saved.board.tenant, saved.board.company, saved.read_on, saved.complete])


# --- Postings ------------------------------------------------------------------------------

def _digest(*values) -> str:
    return hashlib.sha256("\x1f".join(str(value or "") for value in values).encode()).hexdigest()


def content_hash(row) -> str:
    return _digest(row["title"], row["company"], row["location"], row["description"], row["url"])


def load_rows(connection) -> dict[str, dict]:
    if not exists(connection):
        return {}
    cursor = connection.execute(f"SELECT {', '.join(_COLUMNS)} FROM {JOBS}")
    return {row[0]: dict(zip(_COLUMNS, row)) for row in cursor.fetchall()}


def save_rows(connection, rows) -> None:
    rows = [row for row in rows]
    for start in range(0, len(rows), 2000):
        part = rows[start:start + 2000]
        connection.execute("BEGIN TRANSACTION")
        try:
            connection.execute(f"DELETE FROM {JOBS} WHERE posting_key IN (SELECT unnest(?::VARCHAR[]))",
                               [[row["posting_key"] for row in part]])
            connection.execute(f"INSERT INTO {JOBS} ({', '.join(_COLUMNS)}) SELECT "
                               + ", ".join(f"unnest(?::{kind}[])" for kind in _COLUMNS.values()),
                               [[row[name] for row in part] for name in _COLUMNS])
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise


def new_row(listing: Listing, now) -> dict:
    return dict(posting_key=listing.key, site=listing.site, tenant=listing.tenant, posting_id=listing.posting_id,
                url=listing.url, title="", company="", location="", description=None, posted="", closed=False, place="",
                reason_kind="", reason="", kept=False, reads=0, listed_hash="", saved_hash=None, record_key=None,
                first_seen=now, last_seen=now, text_from="")


def _take(row, listing: Listing, settings: Settings, candidate) -> None:
    """The row now says what this listing says. A posting without the role is only checked by its place."""
    row.update(url=listing.url or row["url"], title=listing.title or row["title"], company=listing.company or row["company"],
               location=listing.location, posted=listing.posted or row["posted"], closed=listing.closed)
    fits = row["kept"] or filters.matches_role(row["title"], settings.list("roles"))
    row["description"] = (sites.plain(listing.description) if fits else "") or None
    row["text_from"] = listing.text_from
    known = Listing(row["site"], row["tenant"], row["posting_id"], row["url"], row["title"], row["company"],
                    row["location"], (row["description"] or "") if fits else "", text_from=listing.text_from)
    row["place"] = filters.location_reason(known, candidate)


def add_listed(rows, listing: Listing, settings: Settings, candidate, now) -> dict:
    """A posting from a company's list. Nothing is read again while the list says the same."""
    row = rows.get(listing.key) or rows.setdefault(listing.key, new_row(listing, now))
    row["last_seen"] = now
    listed = _digest(listing.title, listing.location, listing.description, candidate)
    if listed == row["listed_hash"] and row["title"]:
        if row["description"] is None and listing.description and (
                row["kept"] or row["reason_kind"] not in (filters.LOCATION, filters.ROLE)):
            _take(row, listing, settings, candidate)
        row["closed"] = False
        return row
    row["listed_hash"], row["reads"] = listed, 0
    _take(row, listing, settings, candidate)
    return row


def add_read(row, listing: Listing, settings: Settings, candidate) -> None:
    """The posting itself was read."""
    row["reads"] += 1
    if listing.closed:
        row.update(closed=True, title=row["title"] or listing.title, company=row["company"] or listing.company)
    else:
        _take(row, listing, settings, candidate)


def add_page_text(row, listing: Listing, settings: Settings, candidate) -> None:
    """The posting's text came with the search result (``page_text``); its page was not opened."""
    _take(row, listing, settings, candidate)


def complete(row) -> bool:
    """A job is saved only with what the posting itself says: title, company and text."""
    return bool(row["title"] and row["company"] and row["description"])


def judge(rows, settings: Settings) -> list[dict]:
    """Filter the postings with the current boxes. Returns the changed rows; nothing is requested."""
    changed = []
    for row in rows:
        kind, reason = filters.reason(row, settings)
        if not kind and not complete(row) and row["reads"] >= MAX_READS:
            missing = [name for name, value in (("title", row["title"]), ("company name", row["company"]),
                                                ("description", row["description"])) if not value]
            kind, reason = filters.UNREAD, f"The posting shows no readable {' or '.join(missing)}"
        drop = kind in (filters.CLOSED, filters.LOCATION, filters.ROLE) and not row["kept"] and row["description"]
        if (kind, reason) != (row["reason_kind"], row["reason"]) or drop:
            row.update(reason_kind=kind, reason=reason)
            if drop:
                row["description"] = None           # read again when a changed box lets it pass
            changed.append(row)
    return changed


def wanted(row) -> bool:
    return not row["reason_kind"] or bool(row["kept"])


def to_read(row) -> bool:
    return wanted(row) and not row["closed"] and not complete(row) and row["reads"] < MAX_READS


# --- Saving jobs -----------------------------------------------------------------------------

NEW, UPDATED, ALREADY = "new", "updated", "already"


@dataclass
class Saved:
    outcomes: dict[str, str] = field(default_factory=dict)      # posting key -> NEW, UPDATED or ALREADY
    records: set[str] = field(default_factory=set)              # the jobs that are new or changed

    @property
    def changed(self) -> bool:
        return any(outcome != ALREADY for outcome in self.outcomes.values())


def _same_jobs(connection, rows, now) -> dict[str, list[str]]:
    """{posting key: every record and posting of the same job}, by the application's duplicate rules.

    Only jobs of the same or a related company are compared.
    """
    from src import job_groups
    from src.duplicate_jobs import company_key, name_begins_other
    from src.posting_association import scoped_posting_key
    from src.verified_posting_identity import verified_posting_key_from_url
    job_groups.initialize(connection)
    pairs = {(a, b): status for a, b, status in connection.execute(
        "SELECT company_a, company_b, status FROM confirmed_company_pairs").fetchall()}
    names = {company_key(row["company"]) for row in rows} - {""}
    names |= {other for pair, status in pairs.items() if status == "active" for own, other in (pair, pair[::-1]) if own in names}
    stored, saved = job_groups._stored(connection), job_groups._records(connection)

    @lru_cache(maxsize=None)
    def related(name):
        return name in names or bool(name) and any(name_begins_other(name, other) for other in names)
    keys = {row["record_key"] for row in saved if related(company_key(row["company_name"]))}
    jobs = {stored[key]["job_group"] for key in keys if key in stored}
    postings = {row["posting_group"] for row in saved if row["record_key"] in keys}
    chosen = [row for row in saved if row["posting_group"] in postings
              or stored.get(row["record_key"], {}).get("job_group") in jobs]
    empty = dict.fromkeys(("official_company", "official_location", "enrichment_status", "stated_official_url", "email_date",
                           "action", "action_at", "page_url", "page_title", "page_company", "description_source",
                           "description_hash", "company_page"))
    for row in rows:
        chosen.append(dict(
            empty, record_key=row["posting_key"], posting_group=row["posting_key"], source=row["site"], source_key=row["posting_key"],
            contested=False, sharing_scope=scoped_posting_key(verified_posting_key_from_url(row["url"]), row["url"]) or None,
            company_name=row["company"], title=row["title"], location=row["location"], description=row["description"] or "",
            discovered_at=now, apply_url=row["url"], evidence_hash=-1, source_job_id=row["posting_id"],
            manual_description_active=False))
    separations = connection.execute("SELECT record_key_a, record_key_b FROM job_separations").fetchall()
    built, _ = job_groups._build(chosen, stored, pairs, separations, now)
    groups = {}
    for key, item in built.items():
        groups.setdefault(item["job_group"], []).append(key)
    return {row["posting_key"]: groups[built[row["posting_key"]]["job_group"]] for row in rows}


def _best_copy(connection, record_keys, linked) -> str:
    """The copy that receives the job board's data: the posting's own one, then the scored one."""
    scored = set()
    if database.table_exists(connection, "candidate_active_assessments"):
        scored = {key for key, in connection.execute("""
            SELECT a.record_key FROM candidate_active_assessments JOIN candidate_assessments a USING (assessment_id)
            WHERE a.record_key IN (SELECT unnest(?::VARCHAR[]))""", [list(record_keys)]).fetchall()}
    from src import job_groups
    unproven = job_groups.unproven_records(connection)
    details = connection.execute("""
        SELECT record_key, length(coalesce(description, '')) >= 400, discovered_at FROM raw_jobs
        WHERE record_key IN (SELECT unnest(?::VARCHAR[]))""", [list(record_keys)]).fetchall()
    return max(details, key=lambda item: (item[0] in linked, item[0] in scored, item[0] not in unproven, item[1],
                                          item[2], item[0]))[0]


def _description_changed(old, new) -> bool:
    """Whether the words differ. Layout, case and punctuation are no change."""
    from src.verified_posting_identity import description_hash
    return description_hash(old) != description_hash(new)


def _keeps_own_text(connection, record_key, description, pasted, source) -> bool:
    """Whether the saved description stays when the new one is only a copy: a pasted or full one does."""
    from src import job_groups
    from src.description_quality import assess_description_quality
    return bool(description) and (bool(pasted) or source != page_text.SOURCE and assess_description_quality(description).full_jd
                                  and record_key not in job_groups.withheld_descriptions(connection))


def _save_link(connection, record_key, row, now, *, own_text=False) -> None:
    """The posting on the job board, as a matched copy: never proof of who owns the board (section 3 rules).

    ``own_text``: the job kept its description, so its source stays. A copied text (``text_from``) is
    saved under its own name; the link then rests on the company's list alone."""
    from src.verified_posting_identity import description_hash
    status = connection.execute("SELECT official_url_status FROM job_enrichment_attempts WHERE record_key = ?",
                                [record_key]).fetchone()
    text = row["description"] or ""
    words, digest = len(text.split()), description_hash(text)
    if status and status[0] == "FOUND_VERIFIED":            # an employer's proven link is stronger
        connection.execute("UPDATE job_enrichment_attempts SET description_word_count = ?, description_hash = ? WHERE record_key = ?",
                           [words, digest, record_key])
        if row["text_from"] and not own_text:
            connection.execute("UPDATE job_enrichment_attempts SET description_source = ? WHERE record_key = ?",
                               [row["text_from"], record_key])
        return
    source, = connection.execute("SELECT source FROM raw_jobs WHERE record_key = ?", [record_key]).fetchone()
    values = dict(
        source=source, requested_url=row["url"], final_url=row["url"], status="enriched", http_status=200,
        extraction_method="job_board_search", description_word_count=words, error_message=None, last_attempted_at=now,
        resolved_candidate_title=row["title"], resolved_candidate_company=row["company"],
        resolved_candidate_location=row["location"], identity_confidence=1.0, title_similarity=1.0, company_similarity=1.0,
        identity_validation_reason="read from the posting by the job board search", official_job_url=None,
        official_url_status="MATCHED_UNVERIFIED", official_url_source=row["site"], official_url_resolved_at=now,
        official_url_confidence=1.0, official_resolved_title=row["title"], official_resolved_company=row["company"],
        official_resolved_location=row["location"], description_hash=digest, description_source="matched_unverified_ats",
        official_url_validation_reason="found on the job board; employer ownership of the board not independently established",
        verified_posting_key=None, verified_posting_key_source=None, verified_posting_key_trust=None)
    if row["text_from"]:
        values.update(http_status=None, identity_validation_reason="listed on the company's job board; its page was not opened",
                      description_source=row["text_from"])
    if own_text:
        del values["description_source"]
    if status is None:
        connection.execute(f"INSERT INTO job_enrichment_attempts (record_key, {', '.join(values)}) VALUES (?{', ?' * len(values)})",
                           [record_key, *values.values()])
    else:
        connection.execute(f"UPDATE job_enrichment_attempts SET {', '.join(f'{name} = ?' for name in values)} WHERE record_key = ?",
                           [*values.values(), record_key])
    if database.table_exists(connection, "pending_paid_search"):
        connection.execute("DELETE FROM pending_paid_search WHERE record_key = ?", [record_key])


def _retire_score(connection, record_keys) -> None:
    """The job is scored once more: its description changed. The saved assessment stays in the history."""
    if not database.table_exists(connection, "candidate_active_assessments"):
        return
    found = connection.execute("""
        SELECT p.assessment_id, a.candidate_id FROM candidate_active_assessments p JOIN candidate_assessments a USING (assessment_id)
        WHERE a.record_key IN (SELECT unnest(?::VARCHAR[]))""", [list(record_keys)]).fetchall()
    if found:
        connection.execute("DELETE FROM candidate_active_assessments WHERE assessment_id IN (SELECT unnest(?::VARCHAR[]))",
                           [[assessment for assessment, _ in found]])
        connection.execute("UPDATE candidates SET revision = revision + 1 WHERE candidate_id IN (SELECT unnest(?::VARCHAR[]))",
                           [sorted({candidate for _, candidate in found})])


def _title_fields(title, wanted_title) -> list:
    """The built-in title filter never hides a job whose title matches a typed role."""
    from src.job_title_filter import FILTERED_OUT, POSSIBLE_MATCH, classify_job_title
    found = classify_job_title(title)
    category = POSSIBLE_MATCH if found.category == FILTERED_OUT and wanted_title else found.category
    return [found.normalized_title, category, found.score, found.reason, found.matched_pattern]


def _update_job(connection, record_key, copies, row, linked, now) -> bool:
    """The job board's title, location, description and link win. Returns whether anything changed.

    The company name and first link change only in a job this search saved itself."""
    from src.description_attachment import STATUS_ACTIVE, ensure_attachment_table, supersede_attachment
    ensure_attachment_table(connection)
    title, location, description = connection.execute(
        "SELECT title, location, description FROM raw_jobs WHERE record_key = ?", [record_key]).fetchone()
    if row["company"]:
        connection.execute(f"""UPDATE raw_jobs SET company_name = ?, apply_url = ? WHERE record_key = ?
            AND starts_with(coalesce(email_message_id, ''), '{_ORIGIN}')""", [row["company"], row["url"], record_key])
    pasted = connection.execute("SELECT count(*) FROM job_description_attachments WHERE record_key = ? AND status = ?",
                                [record_key, STATUS_ACTIVE]).fetchone()[0]
    link = connection.execute("""SELECT final_url, official_job_url, official_url_status, description_source
                              FROM job_enrichment_attempts WHERE record_key = ?""",
                              [record_key]).fetchone()
    # A pasted description is replaced only by the very posting it was pasted for.
    own_text = bool(row["text_from"]) and _keeps_own_text(connection, record_key, description, pasted, link and link[3])
    text = description if own_text or pasted and record_key not in linked else row["description"] or description
    location_now = row["location"] or location
    has_link = bool(link) and (link[2] == "FOUND_VERIFIED" or link[2] == "MATCHED_UNVERIFIED" and link[0] == row["url"])
    if (title, location, description) == (row["title"], location_now, text) and has_link:
        return False
    changed = text != description and _description_changed(description, text or "")
    connection.execute("BEGIN TRANSACTION")
    try:
        connection.execute("""
            UPDATE raw_jobs SET title = ?, location = ?, description = ?, normalized_title = ?, title_classification = ?,
                   title_match_score = ?, title_filter_reason = ?, title_matched_pattern = ?,
                   description_updated_at = CASE WHEN ? THEN ?::TIMESTAMPTZ ELSE description_updated_at END
            WHERE record_key = ?""", [row["title"], location_now, text, *_title_fields(row["title"], True), changed, now, record_key])
        if pasted and record_key in linked and text != description:
            supersede_attachment(connection, record_key)
        _save_link(connection, record_key, dict(row, description=text), now, own_text=own_text)
        if text and text != description and text == row["description"]:
            save_page(connection, record_key, row["url"])       # J-40: the page this description came from
        if changed:
            _retire_score(connection, copies)
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise
    return True


def _insert_job(connection, row, now) -> str:
    origin = _ORIGIN + row["posting_key"]
    job = dict(source=row["site"], source_job_id=row["posting_id"], title=row["title"], company_name=row["company"] or "Unknown company",
               location=row["location"], salary_text=None, description=row["description"], apply_url=row["url"],
               posted_age_text=row["posted"] or None)
    record_key = database.create_record_key(job, origin)
    fields = dict(record_key=record_key, job_fingerprint=database.create_job_fingerprint(job), **job, email_message_id=origin,
                  source_folder=FOLDER, discovered_at=now, description_updated_at=now if row["description"] else None)
    names = [*fields, "normalized_title", "title_classification", "title_match_score", "title_filter_reason", "title_matched_pattern"]
    connection.execute("BEGIN TRANSACTION")
    try:
        connection.execute(f"INSERT INTO raw_jobs ({', '.join(names)}) VALUES ({', '.join('?' * len(names))}) ON CONFLICT DO NOTHING",
                           [*fields.values(), *_title_fields(row["title"], True)])
        if row["description"]:
            _save_link(connection, record_key, row, now)
            save_page(connection, record_key, row["url"])
        connection.execute("COMMIT")
    except Exception:
        connection.execute("ROLLBACK")
        raise
    return record_key


def save_jobs(rows, *, now=None) -> Saved:
    """Save the postings that pass or are kept: update the job that is already there, or add a new one."""
    from src import job_groups
    from src.enrich_jobs import initialize_enrichment_tables
    from src.repositories.recommendation_repository import automatic_statuses
    now, saved = now or datetime.now(timezone.utc), Saved()
    ready = []
    for row in rows:
        if not wanted(row) or not (complete(row) or row["kept"] and row["title"]):
            continue
        if row["record_key"] and row["saved_hash"] == content_hash(row):
            saved.outcomes[row["posting_key"]] = ALREADY
        else:
            ready.append(row)
    if not ready:
        return saved
    initialize_enrichment_tables()
    job_groups.refresh()
    with database.get_connection() as connection:
        _, by_link = known_links(connection)
        existing = {key for key, in connection.execute("SELECT record_key FROM raw_jobs").fetchall()}
        linked = {row["posting_key"]: {key for key in (*by_link.get(row["posting_key"], ()), row["record_key"]) if key in existing}
                  for row in ready}
        unknown = [row for row in ready if not linked[row["posting_key"]]]
        alike = _same_jobs(connection, unknown, now) if unknown else {}
        copies = {row["posting_key"]: set(job_groups.whole_jobs(
            connection, linked[row["posting_key"]] or [key for key in alike[row["posting_key"]] if key in existing])) for row in ready}
        statuses = automatic_statuses(connection, sorted(set().union(*copies.values()))) if any(copies.values()) else {}
        placed: dict[str, str] = {}             # posting -> the record saved for it in this run
        for row in ready:
            key, members = row["posting_key"], copies[row["posting_key"]]
            same = next((placed[other] for other in alike.get(key, ()) if other in placed), None)
            if any(statuses.get(member, "new") != "new" for member in members):
                saved.outcomes[key] = ALREADY           # applied or removed: nothing changes and nothing comes back
                record_key = min(linked[key] or members)
            elif members:
                record_key = _best_copy(connection, members, linked[key])
                changed = same is None and _update_job(connection, record_key, members, row, linked[key], now)
                saved.outcomes[key] = UPDATED if changed else ALREADY
            elif same:
                record_key, saved.outcomes[key] = same, ALREADY         # the same job on two sites
            else:
                record_key, saved.outcomes[key] = _insert_job(connection, row, now), NEW
            placed[key] = record_key
            if saved.outcomes[key] != ALREADY:
                saved.records.add(record_key)
            row.update(record_key=record_key, saved_hash=content_hash(row))
        save_rows(connection, ready)
    return saved


# --- For the page and for scoring ------------------------------------------------------------

def hidden_records(connection) -> set[str]:
    """Jobs that only this search brought and that a filter now leaves out. An alert's job is never here."""
    if not exists(connection):
        return set()
    return {key for key, in connection.execute(f"""
        SELECT r.record_key FROM raw_jobs r JOIN {JOBS} a ON a.record_key = r.record_key
        WHERE starts_with(coalesce(r.email_message_id, ''), '{_ORIGIN}')
        GROUP BY r.record_key HAVING bool_and(a.reason_kind <> '' AND NOT a.kept)""").fetchall()}


def own_records(connection) -> set[str]:
    """Jobs with a title the user typed: found by this search, and passing."""
    if not exists(connection):
        return set()
    return {key for key, in connection.execute(
        f"SELECT record_key FROM {JOBS} WHERE record_key IS NOT NULL AND (reason_kind = '' OR kept)").fetchall()}


def filtered_out(connection) -> list[dict]:
    """Every posting a filter leaves out, except those that are a job from an alert: those stay in Jobs."""
    if not exists(connection):
        return []
    cursor = connection.execute(f"""
        SELECT a.posting_key, a.site, a.url, a.title, a.company, a.location, a.posted, a.reason_kind, a.reason, a.last_seen
        FROM {JOBS} a LEFT JOIN raw_jobs r ON r.record_key = a.record_key
        WHERE a.reason_kind <> '' AND NOT a.kept
          AND (r.record_key IS NULL OR starts_with(coalesce(r.email_message_id, ''), '{_ORIGIN}'))
        ORDER BY a.last_seen DESC, a.title, a.posting_key""")
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def refilter(settings: Settings) -> Saved:
    """After a box changed: judge the saved postings again. No search, no page and no new score."""
    with database.get_connection() as connection:
        if not exists(connection):
            return Saved()
        initialize(connection)
        rows = load_rows(connection)
        save_rows(connection, judge(rows.values(), settings))
    return save_jobs([row for row in rows.values() if not row["record_key"]])


def keep(posting_key: str) -> Saved:
    """"Keep this one": the posting becomes a job whatever the filters say."""
    with database.get_connection() as connection:
        initialize(connection)
        row = load_rows(connection).get(posting_key)
        if row is None:
            return Saved()
        row["kept"] = True
        save_rows(connection, [row])
    return save_jobs([row])
