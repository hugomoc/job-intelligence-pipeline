"""Stored groups of copies of one real job, above the P11 posting identity.

Approved exception to PROJECT_CONTROL.md section 3, for display, status and scoring only.
``src/duplicate_jobs.py`` decides which postings are one job; this module stores the result
and answers three questions for the rest of the application: which action applies to a
copy, whether a job is waiting or archived, and which copy may be searched.

A record whose link is unproven (saved by a parser that attached links by position) is
matched by its card only: company, title words, place and date. Its description is never
shared, and counts for itself only when it names the card's company. See ``_link_proven``.
Its saved score serves only the copies that hold the same text. See ``same_texts``.

Records, official links, verification and the P11 associations are never changed. Groups
are rebuilt from the stored evidence whenever it changes, so a new description or link is
always reconsidered. Without the tables every caller keeps its P11 behavior.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import re
import threading
from urllib.parse import urlsplit

from src import database
from src.description_attachment import ATTACHMENT_TABLE
from src.duplicate_jobs import (
    TITLE_WINDOW, URL, Copy, Matcher, card_title_words, company_key, company_pair, make_posting, names_company, place,
    possibly_mispaired, same_place, title_words,
)

ARCHIVE_AFTER = timedelta(days=45)
_HANDLED_SQL = "('applied', 'removed')"
_ACTION_ORDER = "coalesce(status = 'applied', false) DESC, updated_at DESC NULLS LAST, record_key"   # Applied wins
_REFRESH = threading.Lock()
RULES = "2026-12-31 hybrid and remote"         # change it with the matching rules: stored groups are then rebuilt once
PAGES = "company_page_links"            # src/enrichment/company_pages.py; made with its first page
_CARD = "card:"       # a record taken out of its P11 group, as its own unit

_TABLES = (
    """CREATE TABLE IF NOT EXISTS job_groups (
        record_key VARCHAR PRIMARY KEY,
        job_group VARCHAR NOT NULL,
        posting_group VARCHAR NOT NULL,
        match_reason VARCHAR,
        similarity DOUBLE,
        matched_record_key VARCHAR,
        detail VARCHAR,
        matched_at TIMESTAMPTZ,
        alert_at TIMESTAMPTZ,
        has_description BOOLEAN NOT NULL,
        link_unproven BOOLEAN NOT NULL,
        description_withheld BOOLEAN NOT NULL,
        link_proven_at TIMESTAMPTZ,
        applied_at TIMESTAMPTZ,
        evidence_hash UBIGINT
    )""",
    """CREATE TABLE IF NOT EXISTS confirmed_company_pairs (
        company_a VARCHAR NOT NULL,
        company_b VARCHAR NOT NULL,
        status VARCHAR NOT NULL,
        record_key_a VARCHAR,
        record_key_b VARCHAR,
        similarity DOUBLE,
        confirmed_at TIMESTAMPTZ,
        removed_at TIMESTAMPTZ,
        PRIMARY KEY (company_a, company_b)
    )""",
    """CREATE TABLE IF NOT EXISTS job_separations (
        record_key_a VARCHAR NOT NULL,
        record_key_b VARCHAR NOT NULL,
        separated_at TIMESTAMPTZ NOT NULL,
        PRIMARY KEY (record_key_a, record_key_b)
    )""",
)


def initialize(connection) -> None:
    for statement in _TABLES:
        connection.execute(statement)


def _exists(connection, table) -> bool:
    return database.table_exists(connection, table)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def active(connection) -> bool:
    """Whether stored groups exist for this database (false in a copy made before them)."""
    return _exists(connection, "job_groups") and _exists(connection, "application_status")


# --- Rebuilding ------------------------------------------------------------------------

def _evidence_relation(connection) -> str:
    """Every stored field that can change a match, hashed per record."""
    fields = ["r.source", "r.source_job_id", "r.title", "r.company_name", "r.location", "r.description",
              "r.apply_url", "r.email_date", "r.discovered_at"]
    joins = ""
    if _exists(connection, "job_enrichment_attempts"):
        present = {row[0] for row in connection.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'job_enrichment_attempts'").fetchall()}
        fields += [f"e.{name}" for name in (
            "status", "resolved_candidate_title", "resolved_candidate_company", "official_url_status", "official_job_url", "verified_posting_key", "verified_posting_key_source",
            "verified_posting_key_trust", "final_url", "official_resolved_company", "official_resolved_location",
            "description_source", "description_hash",
        ) if name in present]
        joins += " LEFT JOIN job_enrichment_attempts e ON e.record_key = r.record_key"
    if _exists(connection, ATTACHMENT_TABLE):
        fields.append("a.status")
        joins += f" LEFT JOIN {ATTACHMENT_TABLE} a ON a.record_key = r.record_key"
    # A missing table counts as no page, so creating it changes only the records that get one.
    pages = _exists(connection, PAGES)
    fields.append("c.url" if pages else "NULL::VARCHAR")
    if pages:
        joins += f" LEFT JOIN {PAGES} c ON c.record_key = r.record_key"
    values = ", ".join(f"f{index} := {name}" for index, name in enumerate([*fields, f"'{RULES}'"]))
    return f"(SELECT r.record_key, hash(struct_pack({values})) AS evidence_hash FROM raw_jobs r{joins})"


def is_current(connection, now=None) -> bool:
    now = now or _now()
    changed = connection.execute(f"""
        SELECT count(*) FROM {_evidence_relation(connection)} current
        FULL JOIN job_groups stored USING(record_key)
        WHERE current.evidence_hash IS DISTINCT FROM stored.evidence_hash
    """).fetchone()[0]
    # A title-only match ends 60 days after the job's latest action.
    expired = connection.execute(f"""
        SELECT count(*) FROM (
            SELECT g.job_group FROM job_groups g LEFT JOIN application_status s USING(record_key)
            GROUP BY g.job_group
            HAVING bool_or(g.match_reason = 'title')
               AND max(s.updated_at) FILTER (WHERE s.status IN {_HANDLED_SQL}) < ?
        )""", [now - TITLE_WINDOW]).fetchone()[0]
    return not changed and not expired


def _records(connection):
    from src.description_attachment import annotate_description_attachments
    from src.repositories import recommendation_repository as repo

    has_attempts = repo._has_enrichment_attempts(connection)
    repo._register_posting_associations(connection, has_attempts=has_attempts)
    repo._register_posting_groups(connection, jobs=False)
    present = {row[0] for row in connection.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = 'job_enrichment_attempts'").fetchall()}
    official = ", ".join(
        f"CASE WHEN p.sharing_scope IS NOT NULL THEN e.{name} END" if name in present else "NULL"
        for name in ("official_resolved_company", "official_resolved_location"))
    status = "e.status" if has_attempts else "NULL"
    stated = ("CASE WHEN e.official_url_status = 'FOUND_VERIFIED' THEN e.official_job_url END"
              if {"official_url_status", "official_job_url"} <= present else "NULL")
    page = ", ".join(f"e.{name}" if name in present else "NULL"
                     for name in ("final_url", "resolved_candidate_title", "resolved_candidate_company",
                                  "description_source", "description_hash"))
    pages = _exists(connection, PAGES)
    attempts = "LEFT JOIN job_enrichment_attempts e ON e.record_key = r.record_key" if has_attempts else ""
    cursor = connection.execute(f"""
        SELECT r.record_key, g.posting_group, r.source, p.source_key, p.conflicting_posting_identity AS contested,
               p.sharing_scope AS sharing_scope, r.company_name, r.title, r.location, r.description, r.discovered_at,
               r.email_date, s.status AS action, s.updated_at AS action_at, {official}, {status} AS enrichment_status,
               r.apply_url, {stated} AS stated_official_url, v.evidence_hash, r.source_job_id, {page},
               {"c.url" if pages else "NULL"}
        FROM raw_jobs r
        JOIN posting_associations p ON p.record_key = r.record_key
        JOIN posting_groups g ON g.record_key = r.record_key
        JOIN {_evidence_relation(connection)} v ON v.record_key = r.record_key
        LEFT JOIN application_status s ON s.record_key = r.record_key
        {attempts}
        {f"LEFT JOIN {PAGES} c ON c.record_key = r.record_key" if pages else ""}
    """)
    columns = [column[0] for column in cursor.description]
    columns[14:16] = ["official_company", "official_location"]
    columns[-6:] = ["page_url", "page_title", "page_company", "description_source", "description_hash", "company_page"]
    rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    annotate_description_attachments(connection, rows)
    return rows


def _stated_scopes(*urls) -> tuple[str, ...]:
    """Employer ATS postings that unverified links name. Evidence that jobs differ, nothing more."""
    from src.posting_association import scoped_posting_key
    from src.verified_posting_identity import verified_posting_key_from_url

    scopes = {scoped_posting_key(verified_posting_key_from_url(url), url) for url in urls if url}
    return tuple(sorted(scope for scope in scopes if "|tenant:" in scope))


def _company_page(row) -> str:
    """The company's own page that the saved description was read from, or "" when that is not certain."""
    from src.enrichment.company_pages import same_page_key
    from src.verified_posting_identity import description_hash
    page = not row["manual_description_active"] and same_page_key(
        row["company_name"], row["description_source"], row["company_page"])
    return page if page and row["description_hash"] == description_hash(row["description"]) else ""


def _page_id(url) -> str:
    """The last part of a page's path, where these sites put the job ID. A malformed URL has none."""
    try:
        return urlsplit(url or "").path.rstrip("/").rsplit("/", 1)[-1].casefold()
    except ValueError:
        return ""


def _link_proven(rows) -> set[str]:
    """Old records whose own link is shown to open the job on their card.

    Either the page read from that link names the same company and title, or the fixed
    parser later bound the same job ID to the same company and title. A page naming
    another job, or an ID stored under two employers, proves nothing.
    """
    from src.enrichment.job_identity import employer_name_comparison_key

    def words(title):
        return re.findall(r"[^\W_]+", re.sub(r"^\s*\[[^\]]*\]", "", title or "").casefold())

    by_id = defaultdict(list)
    for row in rows:
        if row["source_job_id"]:
            by_id[row["source"].casefold(), row["source_job_id"].strip().casefold()].append(row)
    proven = set()
    for (_, job_id), members in by_id.items():
        if len({employer_name_comparison_key(row["company_name"] or "") for row in members}) > 1:
            continue
        fixed = {(company_key(row["company_name"]), title_words(row["title"], row["location"]))
                 for row in members if not possibly_mispaired(row["source"], row["discovered_at"])}
        for row in members:
            company, page = company_key(row["company_name"]), _page_id(row["page_url"])
            if not company:
                continue
            if row["page_title"] and page == job_id:
                own, read = words(row["title"]), words(row["page_title"])
                shorter = min(len(own), len(read))
                if company_key(row["page_company"]) == company and shorter and own[:shorter] == read[:shorter]:
                    proven.add(row["record_key"])
            elif (company, title_words(row["title"], row["location"])) in fixed:
                proven.add(row["record_key"])
    return proven


def _one_card(cards) -> bool:
    """Whether every record of a shared job ID shows the same company, title, place and period."""
    if len({(company, title) for company, title, _, _ in cards}) > 1 or not (cards[0][0] and cards[0][1].key):
        return False
    places = {where for _, _, where, _ in cards}
    dates = sorted(seen for _, _, _, seen in cards)
    return (all(a == b or same_place(a, b) for a in places for b in places)
            and all(later - earlier <= TITLE_WINDOW for earlier, later in zip(dates, dates[1:])))


def _build(rows, stored, pairs, separations, now):
    from src.description_quality import assess_description_quality
    from src.residency_eligibility import configured_residency
    from src.similar_role_history import PostingObservation, _alert_time, _utc

    proven, result, cards, p11 = _link_proven(rows), {}, {}, defaultdict(list)
    for row in rows:
        key = row["record_key"]
        known = stored.get(key, {})
        if known.get("evidence_hash") == row["evidence_hash"]:
            seen = known["alert_at"].astimezone(timezone.utc)
            described = known["has_description"] or known["description_withheld"]
        else:
            seen = (_alert_time(row["email_date"]) or _utc(row["discovered_at"])
                    or datetime(1970, 1, 1, tzinfo=timezone.utc))
            rejected = row["enrichment_status"] == "resolution_rejected" and not row["manual_description_active"]
            described = bool(row["description"]) and not rejected and assess_description_quality(row["description"]).full_jd
        unproven = (possibly_mispaired(row["source"], row["discovered_at"]) and key not in proven
                    and known.get("link_proven_at") is None)
        # What the user pasted never came from the link.
        withheld = bool(unproven and described and not row["manual_description_active"]
                        and not names_company(row["description"], row["company_name"]))
        words = (card_title_words(row["source"], row["title"], row["location"]) if unproven
                 else title_words(row["title"], row["location"]))
        cards[key] = company_key(row["company_name"]), words, place(row["location"], row["title"]), seen
        p11[row["posting_group"]].append(row)
        result[key] = dict(
            record_key=key, job_group=row["posting_group"], posting_group=row["posting_group"], match_reason=None,
            similarity=None, matched_record_key=None, detail=None, matched_at=None, alert_at=seen,
            has_description=described and not withheld, link_unproven=unproven, description_withheld=withheld,
            link_proven_at=known.get("link_proven_at"), applied_at=known.get("applied_at"),
            evidence_hash=row["evidence_hash"])

    # The units: P11 groups, except that a shared job ID never holds different cards together.
    copies, group_of = defaultdict(list), {}
    for group, members in p11.items():
        split = (len(members) > 1 and any(result[row["record_key"]]["link_unproven"] for row in members)
                 and not _one_card([cards[row["record_key"]] for row in members]))
        for row in members:
            key = row["record_key"]
            item = result[key]
            unproven = item["link_unproven"]
            unit = _CARD + key if split and unproven else group
            group_of[key] = item["posting_group"] = item["job_group"] = unit
            company, words, where, seen = cards[key]
            evidence = dict(contested=False, description=None, scope=None, company=None, location=None) if unproven else dict(
                contested=row["contested"], description=row["description"], scope=row["sharing_scope"],
                company=row["official_company"], location=row["official_location"])
            observation = PostingObservation(
                key, unit, row["source_key"], evidence["contested"], False, row["company_name"], row["title"],
                row["location"], evidence["description"], row["discovered_at"], row["email_date"], row["action"],
                _utc(row["action_at"]), evidence["scope"], evidence["company"], evidence["location"])
            copies[unit].append(Copy(
                observation, company, words, where, seen,
                row["description"] if item["has_description"] and not unproven else "",
                () if unproven or row["sharing_scope"] else _stated_scopes(row["apply_url"], row["stated_official_url"]),
                _company_page(row) if item["has_description"] and not unproven else ""))
    postings = [make_posting(group, members, any(copy.observation.contested for copy in members))
                for group, members in copies.items()]
    matcher = Matcher(
        postings, now=now, residency=configured_residency(),
        confirmed={pair for pair, status in pairs.items() if status == "active"},
        removed={pair for pair, status in pairs.items() if status == "removed"},
        separated=[(group_of[a], group_of[b]) for a, b in separations
                   if a in group_of and b in group_of and group_of[a] != group_of[b]])
    found = matcher.run()

    members = defaultdict(list)
    for item in result.values():
        members[item["posting_group"]].append(item)
    for group, items in members.items():
        items.sort(key=lambda item: (item["link_unproven"], item["alert_at"], item["record_key"]))
        first, match = items[0], found.matches.get(group)
        for item in items:
            item["job_group"] = found.jobs.get(group, group)
        for item in items[1:]:
            item.update(match_reason=URL, matched_record_key=first["record_key"],
                        detail="same job ID, company, title and place" if item["link_unproven"]
                        else "same official posting" if group.startswith("scoped:") else "same site and job ID or link")
        if match:
            own, other = ((match.left, match.right) if group_of[match.left] == group else (match.right, match.left))
            detail = match.detail + (" · companies: {} = {}".format(*match.companies) if match.companies else "")
            first.update(match_reason=match.reason, similarity=match.similarity, matched_record_key=other, detail=detail)
    for key, item in result.items():
        previous = stored.get(key, {})
        same = all(previous.get(name) == item[name] for name in ("match_reason", "matched_record_key"))
        if item["match_reason"]:
            item["matched_at"] = previous.get("matched_at") if same and previous.get("matched_at") else now
    return result, found


_COLUMNS = {
    "record_key": "VARCHAR", "job_group": "VARCHAR", "posting_group": "VARCHAR", "match_reason": "VARCHAR",
    "similarity": "DOUBLE", "matched_record_key": "VARCHAR", "detail": "VARCHAR", "matched_at": "TIMESTAMPTZ",
    "alert_at": "TIMESTAMPTZ", "has_description": "BOOLEAN", "link_unproven": "BOOLEAN",
    "description_withheld": "BOOLEAN", "link_proven_at": "TIMESTAMPTZ", "applied_at": "TIMESTAMPTZ", "evidence_hash": "UBIGINT",
}


def _stored(connection):
    cursor = connection.execute(f"SELECT {', '.join(_COLUMNS)} FROM job_groups")
    return {row[0]: dict(zip(_COLUMNS, row)) for row in cursor.fetchall()}


def refresh(*, now=None, force=False):
    """Bring the stored groups up to date. Returns the matching result, or None if current.

    Loads that share one opened database (``database.database_kept_open``) do it once."""
    if now is None and not force:
        return database.kept("job groups", _refresh)
    return _refresh(now=now, force=force)


def _refresh(*, now=None, force=False):
    from src import candidate_assessments, closed_jobs
    now = now or _now()
    with _REFRESH, database.get_connection() as connection:
        initialize(connection)
        closed_jobs.initialize(connection)
        candidate_assessments.retire_scores_of_emptied_descriptions(connection)
        if not force and is_current(connection, now):
            closed_jobs.read_saved_descriptions(connection, now)
            return None
        stored = _stored(connection)
        pairs = {(a, b): status for a, b, status in connection.execute(
            "SELECT company_a, company_b, status FROM confirmed_company_pairs").fetchall()}
        separations = connection.execute("SELECT record_key_a, record_key_b FROM job_separations").fetchall()
        rows, found = _build(_records(connection), stored, pairs, separations, now)
        changed = [row for key, row in rows.items() if stored.get(key) != row]
        gone = [key for key in stored if key not in rows]
        connection.execute("BEGIN TRANSACTION")
        try:
            connection.execute("DELETE FROM job_groups WHERE record_key IN (SELECT unnest(?::VARCHAR[]))",
                               [[row["record_key"] for row in changed] + gone])
            if changed:
                connection.execute(
                    f"INSERT INTO job_groups ({', '.join(_COLUMNS)}) SELECT "
                    + ", ".join(f"unnest(?::{kind}[])" for kind in _COLUMNS.values()),
                    [[row[name] for row in changed] for name in _COLUMNS])
            for (a, b), match in found.company_pairs.items():
                connection.execute(
                    "INSERT INTO confirmed_company_pairs VALUES (?, ?, 'active', ?, ?, ?, ?, NULL) ON CONFLICT DO NOTHING",
                    [a, b, match.left, match.right, match.similarity, now])
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        closed_jobs.read_saved_descriptions(connection, now)
        return found


# --- The user's corrections ------------------------------------------------------------

def separate(record_key: str) -> bool:
    """Permanently keep this copy's posting apart from the job's other postings."""
    with database.get_connection() as connection:
        others = [row[0] for row in connection.execute("""
            SELECT min(other.record_key) FROM job_groups own JOIN job_groups other USING(job_group)
            WHERE own.record_key = ? AND other.posting_group <> own.posting_group
            GROUP BY other.posting_group""", [record_key]).fetchall()]
        for other in others:
            a, b = sorted((record_key, other))
            connection.execute("INSERT INTO job_separations VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
                               [a, b, _now()])
    if others:
        refresh(force=True)
    return bool(others)


def remove_company_pair(left: str, right: str) -> None:
    """Stop treating two names as one company. The pair is not learned again."""
    with database.get_connection() as connection:
        connection.execute("UPDATE confirmed_company_pairs SET status = 'removed', removed_at = ? "
                           "WHERE company_a = ? AND company_b = ?",
                           [_now(), *company_pair(left, right)])
    refresh(force=True)


def company_pairs(connection) -> list[dict]:
    if not _exists(connection, "confirmed_company_pairs"):
        return []
    cursor = connection.execute("""
        SELECT p.company_a, p.company_b, p.similarity, p.confirmed_at, a.title AS title_a, b.title AS title_b
        FROM confirmed_company_pairs p LEFT JOIN raw_jobs a ON a.record_key = p.record_key_a
        LEFT JOIN raw_jobs b ON b.record_key = p.record_key_b
        WHERE p.status = 'active' ORDER BY p.company_a, p.company_b""")
    return [dict(zip((column[0] for column in cursor.description), row)) for row in cursor.fetchall()]


def mark_link_proven(record_keys) -> int:
    """Give old Glassdoor and JobRight records full matching again, one record at a time."""
    with database.get_connection() as connection:
        initialize(connection)
    refresh()
    with database.get_connection() as connection:
        lifted = connection.execute(
            "UPDATE job_groups SET link_proven_at = ? WHERE link_unproven AND record_key IN (SELECT unnest(?::VARCHAR[]))"
            " RETURNING record_key", [_now(), list(record_keys)]).fetchall()
    if lifted:
        refresh(force=True)
    return len(lifted)


def note_overwritten_applications(connection, rows) -> None:
    """Keep the date of each application whose recorded action becomes Removed.

    ``rows`` are the (record_key, status, updated_at) about to be written. Setting a record
    back to New withdraws its application.
    """
    if not active(connection):
        return
    if removed := [row[0] for row in rows if row[1] == "removed"]:
        connection.execute("""
            UPDATE job_groups SET applied_at = s.updated_at FROM application_status s
            WHERE s.record_key = job_groups.record_key AND s.status = 'applied'
              AND s.record_key IN (SELECT unnest(?::VARCHAR[]))""", [removed])
    if renewed := [row[0] for row in rows if row[1] == "new"]:
        connection.execute("UPDATE job_groups SET applied_at = NULL WHERE record_key IN (SELECT unnest(?::VARCHAR[]))",
                           [renewed])


def application_dates(connection, record_keys) -> tuple:
    """(record_key, applied_at) as stored now, for an Undo to put back."""
    if not record_keys or not active(connection):
        return ()
    return tuple(connection.execute(
        "SELECT record_key, applied_at FROM job_groups WHERE record_key IN (SELECT unnest(?::VARCHAR[]))",
        [list(record_keys)]).fetchall())


def restore_application_dates(connection, dates) -> None:
    if dates and active(connection):
        connection.executemany("UPDATE job_groups SET applied_at = ? WHERE record_key = ?",
                               [[applied_at, key] for key, applied_at in dates])


def whole_jobs(connection, record_keys) -> list[str]:
    """The records and every other copy in their job groups."""
    keys = list(dict.fromkeys(record_keys))
    if not keys or not active(connection):
        return keys
    copies = [key for key, in connection.execute("""
        SELECT record_key FROM job_groups WHERE job_group IN (
            SELECT job_group FROM job_groups WHERE record_key IN (SELECT unnest(?::VARCHAR[])))
        ORDER BY record_key""", [keys]).fetchall()]
    return list(dict.fromkeys(keys + copies))


# --- Reading ---------------------------------------------------------------------------

def register_job_states(connection) -> None:
    """``job_states``: one row per job, with my action and its waiting state.

    My action is Applied while any copy's own record is Applied; otherwise it is the latest.
    """
    connection.execute(f"""
        CREATE OR REPLACE TEMP VIEW job_states AS
        WITH copies AS MATERIALIZED (
            SELECT g.*, s.status, s.updated_at, r.source
            FROM job_groups g JOIN raw_jobs r USING(record_key) LEFT JOIN application_status s USING(record_key)
        ), action AS (
            SELECT job_group, record_key, posting_group, status, updated_at, source FROM copies
            WHERE status IS NOT NULL
            QUALIFY row_number() OVER (PARTITION BY job_group
                                       ORDER BY {_ACTION_ORDER}) = 1
        ), applied AS (
            SELECT job_group, coalesce(CASE WHEN status = 'applied' THEN updated_at END, applied_at) AS job_applied_at,
                   source AS job_applied_source
            FROM copies WHERE status = 'applied' OR applied_at IS NOT NULL
            QUALIFY row_number() OVER (PARTITION BY job_group ORDER BY job_applied_at DESC NULLS LAST, record_key) = 1
        ), jobs AS (
            SELECT job_group, count(DISTINCT posting_group) AS postings, bool_or(has_description) AS job_has_description,
                   bool_or(has_description AND NOT link_unproven) AS job_shares_description,
                   max(alert_at) AS job_latest_alert_at,
                   coalesce(bool_or(status IN {_HANDLED_SQL} OR applied_at IS NOT NULL), false) AS ever_acted
            FROM copies GROUP BY job_group
        )
        SELECT jobs.*, action.record_key AS action_record_key, action.posting_group AS action_posting_group,
               action.status AS action_status, action.updated_at AS action_at, action.source AS action_source,
               applied.job_applied_at, applied.job_applied_source,
               job_latest_alert_at < TIMESTAMPTZ '{_now().isoformat()}' - INTERVAL {ARCHIVE_AFTER.days} DAY AS no_recent_alert,
               NOT ever_acted AND NOT job_has_description AND no_recent_alert AS job_archived
        FROM jobs LEFT JOIN action USING(job_group) LEFT JOIN applied USING(job_group)
    """)


def overlay_status_view(connection, posting_view: str, view: str) -> None:
    """Apply my action on a job to every copy, over the P11 posting statuses.

    A P11 status never crosses between the different cards of one shared job ID.
    """
    register_job_states(connection)
    connection.execute(f"""
        CREATE OR REPLACE TEMP VIEW {view} AS
        WITH linked AS (
            SELECT p.*, g.job_group, g.posting_group, g.link_unproven, g.description_withheld,
                   state.* EXCLUDE (job_group, postings, ever_acted, job_has_description, job_shares_description,
                                    no_recent_alert),
                   g.job_group IS NOT NULL AND (state.action_status IS NOT NULL
                       OR g.posting_group IS DISTINCT FROM source.posting_group
                          AND (starts_with(g.posting_group, '{_CARD}') OR starts_with(source.posting_group, '{_CARD}'))
                   ) AS by_job
            FROM {posting_view} p
            LEFT JOIN job_groups g USING(record_key)
            LEFT JOIN job_states state ON state.job_group = g.job_group
            LEFT JOIN job_groups source ON source.record_key = p.application_status_record_key
        )
        SELECT record_key, local_key, group_scope, application_status_group,
               CASE WHEN by_job THEN false ELSE application_status_conflict END AS application_status_conflict,
               CASE WHEN by_job THEN coalesce(action_status, 'new') ELSE application_status END AS application_status,
               CASE WHEN NOT by_job THEN application_status_scope
                    WHEN coalesce(action_status, 'new') = 'new' AND action_record_key IS DISTINCT FROM record_key
                        THEN 'default'
                    WHEN action_record_key = record_key OR application_status_record_key = action_record_key
                         AND application_status_scope = 'exact' THEN 'exact'
                    WHEN action_posting_group = posting_group THEN 'verified_posting'
                    ELSE 'same_job' END AS application_status_scope,
               CASE WHEN by_job THEN action_source ELSE application_status_source END AS application_status_source,
               CASE WHEN by_job THEN action_record_key ELSE application_status_record_key END
                   AS application_status_record_key,
               CASE WHEN by_job THEN action_at ELSE application_status_updated_at END AS application_status_updated_at,
               job_group, job_group AS job_card, job_latest_alert_at, coalesce(job_archived, false) AS job_archived,
               job_applied_at, job_applied_source, coalesce(link_unproven, false) AS link_unproven,
               coalesce(description_withheld, false) AS description_withheld
        FROM linked
    """)


def same_texts(connection, record_keys) -> dict[str, tuple]:
    """For each copy in these records' jobs: its job, company and full description, as one comparable value.

    Copies with equal values were scored on the same thing, so one saved score serves them all,
    whether or not their links are proven. A text that may be another job's is left out.
    """
    if not record_keys or not active(connection):
        return {}
    jobs = {group for group, in connection.execute(
        "SELECT DISTINCT job_group FROM job_groups WHERE record_key IN (SELECT unnest(?::VARCHAR[]))",
        [list(record_keys)]).fetchall()}
    rows = database.kept("described copies", lambda: connection.execute("""
        SELECT g.record_key, g.job_group, r.company_name, md5(r.description)
        FROM job_groups g JOIN raw_jobs r USING(record_key)
        WHERE g.has_description AND trim(coalesce(r.description, '')) <> ''
    """).fetchall())
    return {key: (group, company, text) for key, group, name, text in rows
            if group in jobs and (company := company_key(name))}


def completed_copies(connection, completed: set[str]) -> set[str]:
    """Records of a job one of whose own copies already has a saved assessment.

    An assessment of an unproven link's description serves only the copies with that same text.
    """
    if not completed or not active(connection):
        return set()
    texts = same_texts(connection, completed)
    scored = {texts[key] for key in completed if key in texts}
    return {key for key, text in texts.items() if text in scored} | {key for key, in connection.execute("""
        SELECT record_key FROM job_groups WHERE job_group IN (
            SELECT job_group FROM job_groups WHERE NOT link_unproven AND record_key IN (SELECT unnest(?::VARCHAR[])))
    """, [list(completed)]).fetchall()}


def assessed_by(connection, record_key: str) -> list[str]:
    """The records whose saved assessment also counts for this record, itself included."""
    if not active(connection):
        return [record_key]
    texts = same_texts(connection, [record_key])
    same = [key for key, text in texts.items() if text == texts.get(record_key)]
    return list(dict.fromkeys([record_key, *same, *(row[0] for row in connection.execute("""
        SELECT other.record_key FROM job_groups own JOIN job_groups other USING(job_group)
        WHERE own.record_key = ? AND other.record_key <> own.record_key AND NOT other.link_unproven""",
        [record_key]).fetchall())]))


def separate_cards(connection) -> set[str]:
    """Records taken out of their P11 group: a different card that only shares its job ID."""
    if not active(connection):
        return set()
    return {key for key, in connection.execute(
        f"SELECT record_key FROM job_groups WHERE starts_with(posting_group, '{_CARD}')").fetchall()}


def row_key_sql(connection, record_key="record_key", local_key="local_key") -> str:
    """The key one source posting's rows and scores share; a separate card keeps its own."""
    if not active(connection):
        return local_key
    return (f"CASE WHEN {record_key} IN (SELECT record_key FROM job_groups WHERE starts_with(posting_group, '{_CARD}')) "
            f"THEN '{_CARD}' || {record_key} ELSE {local_key} END")


def withheld_descriptions(connection) -> set[str]:
    """Records whose stored description may belong to another job, so it is not used."""
    if not active(connection):
        return set()
    return {key for key, in connection.execute("SELECT record_key FROM job_groups WHERE description_withheld").fetchall()}


def usable(connection, jobs) -> list[dict]:
    """Rows that may be screened or scored: not on a description that may be another job's, nor a closed job,
    nor a job of the job board search that its filters leave out."""
    from src import closed_jobs
    from src.ats_search import store as board_search
    excluded = (withheld_descriptions(connection) | closed_jobs.closed_records(connection)
                | board_search.hidden_records(connection))
    unproven = unproven_records(connection)
    return [dict(job, link_unproven=job["record_key"] in unproven) for job in jobs if job["record_key"] not in excluded]


def unproven_records(connection) -> set[str]:
    if not active(connection):
        return set()
    return {key for key, in connection.execute("SELECT record_key FROM job_groups WHERE link_unproven").fetchall()}


# --- Searching each job once -----------------------------------------------------------

def attach_search_state(connection, jobs) -> None:
    """Attach each row's job, its link state and what holds it out of the search queues.

    A job with a full description and no alert for ``ARCHIVE_AFTER`` is held like an archived
    one, but it stays on the Jobs page and is still scored. A new alert ends either hold.
    """
    if not jobs or not active(connection):
        return
    from src import closed_jobs
    closures = closed_jobs.states(connection)
    register_job_states(connection)
    names = ("job_group", "job_postings", "job_shares_description", "link_unproven", "description_withheld", "job_hold")
    states = {row[0]: dict(zip(names, row[1:])) for row in connection.execute(f"""
        SELECT g.record_key, g.job_group, state.postings, state.job_shares_description, g.link_unproven,
               g.description_withheld,
               CASE WHEN state.action_status IN {_HANDLED_SQL} THEN 'handled' WHEN state.job_archived THEN 'archived'
                    WHEN state.job_has_description AND state.no_recent_alert THEN 'no_recent_alert' END
        FROM job_groups g JOIN job_states state USING(job_group)""").fetchall()}
    units = dict(connection.execute("SELECT record_key, posting_group FROM job_groups").fetchall())
    for job in jobs:
        if state := states.get(job["record_key"]):
            job.update(state)
            closure = closures.get(job["record_key"], closed_jobs.DEFAULTS)
            job["copy_closed"] = closure["copy_closed"]
            if closure["job_closed"]:
                job["job_hold"] = job["job_hold"] or "closed"
            if _other_card(units, job["record_key"], job.get("application_status_record_key")):
                job.update(application_status="new", application_status_record_key=None)


def _other_card(units, record_key, action_key) -> bool:
    """The P11 action came from another card that only shares this record's job ID."""
    own, other = units.get(record_key), units.get(action_key)
    return bool(own and other and own != other and (own.startswith(_CARD) or other.startswith(_CARD)))


def action_of_another_card(connection, record_key, action_key) -> bool:
    if not action_key or action_key == record_key or not active(connection):
        return False
    units = dict(connection.execute("SELECT record_key, posting_group FROM job_groups WHERE record_key IN (?, ?)",
                                    [record_key, action_key]).fetchall())
    return _other_card(units, record_key, action_key)


def one_search_per_job(jobs, expired=lambda job: False):
    """The rows that may still be searched, so that copies never repeat a search.

    Handled, closed and archived jobs, and described jobs without a recent alert, are
    left alone. When a copy already has the full description, only that copy can still need
    its employer link, and nothing is left to find once any copy's link is verified. An expired copy does not stop the others. A
    copy whose own link is unproven is searched only when no other copy can be.
    """
    from src.actionability import trusted_key

    jobs = [job for job in jobs if not job.get("job_hold")]
    spread = defaultdict(list)
    for job in jobs:
        if (job.get("job_postings") or 0) > 1:
            spread[job["job_group"]].append(job)
    dropped = set()
    for members in spread.values():
        gone = {job["application_status_group"] for job in members if expired(job)}
        kept = [job for job in members if job["application_status_group"] not in gone] or members
        kept = [job for job in kept if not job.get("link_unproven")] or kept
        kept = [job for job in kept if not job.get("copy_closed")] or kept     # closed on its own site only
        if members[0]["job_shares_description"]:
            described = [job for job in kept if job.get("description_state") == "FULL_JD"]
            kept = [] if any(trusted_key(job) for job in members) else described
        keep = {id(job) for job in kept}
        dropped |= {id(job) for job in members if id(job) not in keep}
    return [job for job in jobs if id(job) not in dropped]


def handled(connection, record_key: str) -> str | None:
    """Applied or Removed when that is my action on this record's job, read fresh."""
    if not active(connection):
        return None
    row = connection.execute(f"""
        WITH actions AS (
            SELECT s.status, s.updated_at, s.record_key FROM job_groups own JOIN job_groups other USING(job_group)
            JOIN application_status s ON s.record_key = other.record_key WHERE own.record_key = ?
        ) SELECT status FROM actions ORDER BY {_ACTION_ORDER} LIMIT 1""", [record_key]).fetchone()
    return row[0] if row and row[0] in ("applied", "removed") else None


# --- The Repeats view ------------------------------------------------------------------

def repeats(connection) -> list[dict]:
    """Every job with more than one stored copy, newest match first, with its reasons."""
    if not active(connection):
        return []
    columns, rows = database.fetch_rows(connection, """
        SELECT g.job_group, g.posting_group, g.record_key, g.match_reason, g.similarity, g.matched_record_key, g.detail,
               g.matched_at, g.alert_at, g.has_description, g.link_unproven, r.source, r.title, r.company_name, r.location,
               s.status, s.updated_at AS action_at,
               other.title AS matched_title, other.company_name AS matched_company, other.source AS matched_source
        FROM job_groups g JOIN raw_jobs r USING(record_key) LEFT JOIN application_status s USING(record_key)
        LEFT JOIN raw_jobs other ON other.record_key = g.matched_record_key
        QUALIFY count(*) OVER (PARTITION BY g.job_group) > 1
        ORDER BY g.job_group, g.posting_group, g.match_reason = 'url' NULLS FIRST, g.alert_at, g.record_key""")
    jobs = defaultdict(list)
    for row in rows:
        copy = dict(zip(columns, row))
        jobs[copy["job_group"]].append(copy)
    result = [dict(job_group=group, copies=copies,
                   postings=len({copy["posting_group"] for copy in copies}),
                   reasons=sorted({copy["match_reason"] for copy in copies if copy["match_reason"]}),
                   latest=max(copy["alert_at"] for copy in copies)) for group, copies in jobs.items()]
    return sorted(result, key=lambda job: (job["latest"], job["job_group"]), reverse=True)


def unproven_links(connection) -> dict[str, int]:
    if not active(connection):
        return {}
    return dict(connection.execute("SELECT r.source, count(*) FROM job_groups g JOIN raw_jobs r USING(record_key) "
                                   "WHERE g.link_unproven GROUP BY r.source ORDER BY r.source").fetchall())


def main(arguments=None) -> None:
    parser = argparse.ArgumentParser(description="Groups of copies of one job.")
    parser.add_argument("--proven", nargs="+", metavar="RECORD_KEY", default=[],
                        help="records whose link was checked or corrected: use all matching rules for them again")
    options = parser.parse_args(arguments)
    if options.proven:
        print(f"Records with full matching again: {mark_link_proven(options.proven)}")
    else:
        refresh()
    with database.get_connection() as connection:
        print("Records matched by their card only:", unproven_links(connection) or "none")


if __name__ == "__main__":
    main()
