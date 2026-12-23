"""Stored groups of copies of one real job, above the P11 posting identity.

Approved exception to PROJECT_CONTROL.md section 3, for display, status and scoring only.
``src/duplicate_jobs.py`` decides which postings are one job; this module stores the result
and answers three questions for the rest of the application: which action applies to a
copy, whether a job is waiting or archived, and which copy may be searched.

Records, official links, verification and the P11 associations are never changed. Groups
are rebuilt from the stored evidence whenever it changes, so a new description or link is
always reconsidered. Without the tables every caller keeps its P11 behavior.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timedelta, timezone
import threading

from src import database
from src.description_attachment import ATTACHMENT_TABLE
from src.duplicate_jobs import (
    TITLE_WINDOW, URL, Copy, Matcher, company_key, company_pair, make_posting, place, possibly_mispaired, title_words,
)

ARCHIVE_AFTER = timedelta(days=45)
_HANDLED_SQL = "('applied', 'removed')"
_REFRESH = threading.Lock()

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
        excluded BOOLEAN NOT NULL,
        title_link_corrected_at TIMESTAMPTZ,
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
    return bool(connection.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'main' AND table_name = ?",
        [table]).fetchone()[0])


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
            "status", "official_url_status", "official_job_url", "verified_posting_key", "verified_posting_key_source",
            "verified_posting_key_trust", "final_url", "official_resolved_company", "official_resolved_location",
        ) if name in present]
        joins += " LEFT JOIN job_enrichment_attempts e ON e.record_key = r.record_key"
    if _exists(connection, ATTACHMENT_TABLE):
        fields.append("a.status")
        joins += f" LEFT JOIN {ATTACHMENT_TABLE} a ON a.record_key = r.record_key"
    values = ", ".join(f"f{index} := {name}" for index, name in enumerate(fields))
    return f"(SELECT r.record_key, hash(struct_pack({values})) AS evidence_hash FROM raw_jobs r{joins})"


def is_current(connection, now=None) -> bool:
    now = now or datetime.now(timezone.utc)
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
               AND max(s.updated_at) FILTER (WHERE s.status IN {_HANDLED_SQL} AND NOT g.excluded) < ?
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
    attempts = "LEFT JOIN job_enrichment_attempts e ON e.record_key = r.record_key" if has_attempts else ""
    cursor = connection.execute(f"""
        SELECT r.record_key, g.posting_group, r.source, p.source_key, p.conflicting_posting_identity AS contested,
               p.sharing_scope AS sharing_scope, r.company_name, r.title, r.location, r.description, r.discovered_at,
               r.email_date, s.status AS action, s.updated_at AS action_at, {official}, {status} AS enrichment_status,
               r.apply_url, {stated} AS stated_official_url, v.evidence_hash
        FROM raw_jobs r
        JOIN posting_associations p ON p.record_key = r.record_key
        JOIN posting_groups g ON g.record_key = r.record_key
        JOIN {_evidence_relation(connection)} v ON v.record_key = r.record_key
        LEFT JOIN application_status s ON s.record_key = r.record_key
        {attempts}
    """)
    columns = [column[0] for column in cursor.description]
    columns[14:16] = ["official_company", "official_location"]
    rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    annotate_description_attachments(connection, rows)
    return rows


def _stated_scopes(*urls) -> tuple[str, ...]:
    """Employer ATS postings that unverified links name. Evidence that jobs differ, nothing more."""
    from src.posting_association import scoped_posting_key
    from src.verified_posting_identity import verified_posting_key_from_url

    scopes = {scoped_posting_key(verified_posting_key_from_url(url), url) for url in urls if url}
    return tuple(sorted(scope for scope in scopes if "|tenant:" in scope))


def _build(rows, stored, pairs, separations, now):
    from src.description_quality import assess_description_quality
    from src.residency_eligibility import configured_residency
    from src.similar_role_history import PostingObservation, _alert_time, _utc

    copies, group_of, result = defaultdict(list), {}, {}
    for row in rows:
        key = row["record_key"]
        known = stored.get(key, {})
        if known.get("evidence_hash") == row["evidence_hash"]:
            seen, described = known["alert_at"].astimezone(timezone.utc), known["has_description"]
        else:
            seen = (_alert_time(row["email_date"]) or _utc(row["discovered_at"])
                    or datetime(1970, 1, 1, tzinfo=timezone.utc))
            rejected = row["enrichment_status"] == "resolution_rejected" and not row["manual_description_active"]
            described = bool(row["description"]) and not rejected and assess_description_quality(row["description"]).full_jd
        corrected = stored.get(key, {}).get("title_link_corrected_at")
        excluded = possibly_mispaired(row["source"], row["discovered_at"]) and corrected is None
        group_of[key] = row["posting_group"]
        result[key] = dict(
            record_key=key, job_group=row["posting_group"], posting_group=row["posting_group"], match_reason=None,
            similarity=None, matched_record_key=None, detail=None, matched_at=None, alert_at=seen,
            has_description=described, excluded=excluded, title_link_corrected_at=corrected,
            applied_at=stored.get(key, {}).get("applied_at"), evidence_hash=row["evidence_hash"])
        if excluded:
            continue
        observation = PostingObservation(
            key, row["posting_group"], row["source_key"], row["contested"], False, row["company_name"], row["title"],
            row["location"], row["description"], row["discovered_at"], row["email_date"], row["action"],
            _utc(row["action_at"]), row["sharing_scope"], row["official_company"], row["official_location"])
        copies[row["posting_group"]].append(Copy(
            observation, company_key(row["company_name"]), title_words(row["title"], row["location"]),
            place(row["location"]), seen, row["description"] if described else "",
            () if row["sharing_scope"] else _stated_scopes(row["apply_url"], row["stated_official_url"])))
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
        items.sort(key=lambda item: (item["excluded"], item["alert_at"], item["record_key"]))
        first, match = items[0], found.matches.get(group)
        for item in items:
            item["job_group"] = found.jobs.get(group, group)
        for item in items[1:]:
            item.update(match_reason=URL, matched_record_key=first["record_key"],
                        detail="same official posting" if group.startswith("scoped:") else "same site and job ID or link")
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
    "alert_at": "TIMESTAMPTZ", "has_description": "BOOLEAN", "excluded": "BOOLEAN",
    "title_link_corrected_at": "TIMESTAMPTZ", "applied_at": "TIMESTAMPTZ", "evidence_hash": "UBIGINT",
}


def _stored(connection):
    cursor = connection.execute(f"SELECT {', '.join(_COLUMNS)} FROM job_groups")
    return {row[0]: dict(zip(_COLUMNS, row)) for row in cursor.fetchall()}


def refresh(*, now=None, force=False):
    """Bring the stored groups up to date. Returns the matching result, or None if current."""
    now = now or datetime.now(timezone.utc)
    with _REFRESH, database.get_connection() as connection:
        initialize(connection)
        if not force and is_current(connection, now):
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
                               [a, b, datetime.now(timezone.utc)])
    if others:
        refresh(force=True)
    return bool(others)


def remove_company_pair(left: str, right: str) -> None:
    """Stop treating two names as one company. The pair is not learned again."""
    with database.get_connection() as connection:
        connection.execute("UPDATE confirmed_company_pairs SET status = 'removed', removed_at = ? "
                           "WHERE company_a = ? AND company_b = ?",
                           [datetime.now(timezone.utc), *company_pair(left, right)])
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


def mark_title_link_corrected(record_keys) -> int:
    """Lift the exclusion of old Glassdoor and JobRight records, one record at a time."""
    with database.get_connection() as connection:
        initialize(connection)
    refresh()
    with database.get_connection() as connection:
        lifted = connection.execute(
            "UPDATE job_groups SET title_link_corrected_at = ? WHERE excluded AND record_key IN (SELECT unnest(?::VARCHAR[]))"
            " RETURNING record_key", [datetime.now(timezone.utc), list(record_keys)]).fetchall()
    if lifted:
        refresh(force=True)
    return len(lifted)


def note_overwritten_application(connection, record_key: str, status: str) -> None:
    """Keep the date of an application whose recorded action becomes Removed.

    Called before the write. Setting the record back to New withdraws the application.
    """
    if not active(connection):
        return
    if status == "removed":
        connection.execute("""
            UPDATE job_groups SET applied_at = s.updated_at FROM application_status s
            WHERE s.record_key = job_groups.record_key AND s.status = 'applied' AND s.record_key = ?""", [record_key])
    elif status == "new":
        connection.execute("UPDATE job_groups SET applied_at = NULL WHERE record_key = ?", [record_key])


# --- Reading ---------------------------------------------------------------------------

def register_job_states(connection) -> None:
    """``job_states``: one row per job, with my latest action and its waiting state."""
    connection.execute(f"""
        CREATE OR REPLACE TEMP VIEW job_states AS
        WITH copies AS MATERIALIZED (
            SELECT g.*, s.status, s.updated_at, r.source
            FROM job_groups g JOIN raw_jobs r USING(record_key) LEFT JOIN application_status s USING(record_key)
        ), latest AS (
            SELECT job_group, record_key, posting_group, status, updated_at, source FROM copies
            WHERE status IS NOT NULL AND NOT excluded
            QUALIFY row_number() OVER (PARTITION BY job_group ORDER BY updated_at DESC NULLS LAST, record_key) = 1
        ), applied AS (
            SELECT job_group, coalesce(CASE WHEN status = 'applied' THEN updated_at END, applied_at) AS job_applied_at,
                   source AS job_applied_source
            FROM copies WHERE status = 'applied' OR applied_at IS NOT NULL
            QUALIFY row_number() OVER (PARTITION BY job_group ORDER BY job_applied_at DESC NULLS LAST, record_key) = 1
        ), jobs AS (
            SELECT job_group, count(DISTINCT posting_group) AS postings, bool_or(has_description) AS job_has_description,
                   max(alert_at) AS job_latest_alert_at,
                   coalesce(bool_or(status IN {_HANDLED_SQL} OR applied_at IS NOT NULL), false) AS ever_acted
            FROM copies GROUP BY job_group
        )
        SELECT jobs.*, latest.record_key AS action_record_key, latest.posting_group AS action_posting_group,
               latest.status AS action_status, latest.updated_at AS action_at, latest.source AS action_source,
               applied.job_applied_at, applied.job_applied_source,
               NOT ever_acted AND NOT job_has_description
                   AND job_latest_alert_at < current_timestamp - INTERVAL {ARCHIVE_AFTER.days} DAY AS job_archived
        FROM jobs LEFT JOIN latest USING(job_group) LEFT JOIN applied USING(job_group)
    """)


def overlay_status_view(connection, posting_view: str, view: str) -> None:
    """Apply my latest action on a job to every copy, over the P11 posting statuses.

    An excluded record keeps its own action, and a posting whose only action came from an
    excluded record keeps its P11 status and its own card: neither reaches the job.
    """
    register_job_states(connection)
    connection.execute(f"""
        CREATE OR REPLACE TEMP VIEW {view} AS
        WITH linked AS (
            SELECT p.*, g.job_group, g.posting_group, state.* EXCLUDE (job_group, postings, ever_acted),
                   own.record_key IS NOT NULL AS own_excluded_action,
                   coalesce(source.excluded, false) AND p.application_status <> 'new' AS excluded_action
            FROM {posting_view} p
            LEFT JOIN job_groups g USING(record_key)
            LEFT JOIN job_states state ON state.job_group = g.job_group
            LEFT JOIN job_groups source ON source.record_key = p.application_status_record_key
            LEFT JOIN application_status own ON own.record_key = p.record_key AND g.excluded
                AND own.status IN {_HANDLED_SQL}
        ), decided AS (
            SELECT *, action_status IS NOT NULL AND NOT own_excluded_action AS by_job FROM linked
        )
        SELECT record_key, local_key, group_scope, application_status_group,
               CASE WHEN by_job THEN false ELSE application_status_conflict END AS application_status_conflict,
               CASE WHEN by_job THEN action_status ELSE application_status END AS application_status,
               CASE WHEN NOT by_job THEN application_status_scope
                    WHEN action_record_key = record_key OR application_status_record_key = action_record_key
                         AND application_status_scope = 'exact' THEN 'exact'
                    WHEN action_status = 'new' THEN 'default'
                    WHEN action_posting_group = posting_group THEN 'verified_posting'
                    ELSE 'same_job' END AS application_status_scope,
               CASE WHEN by_job THEN action_source ELSE application_status_source END AS application_status_source,
               CASE WHEN by_job THEN action_record_key ELSE application_status_record_key END
                   AS application_status_record_key,
               CASE WHEN by_job THEN action_at ELSE application_status_updated_at END AS application_status_updated_at,
               job_group,
               CASE WHEN own_excluded_action OR NOT by_job AND excluded_action THEN NULL ELSE job_group END AS job_card,
               job_latest_alert_at, coalesce(job_archived, false) AS job_archived, job_applied_at, job_applied_source
        FROM decided
    """)


def completed_copies(connection, completed: set[str]) -> set[str]:
    """Records of a job one of whose own copies already has a saved assessment."""
    if not completed or not active(connection):
        return set()
    return {key for key, in connection.execute("""
        SELECT record_key FROM job_groups WHERE NOT excluded AND job_group IN (
            SELECT job_group FROM job_groups WHERE NOT excluded AND record_key IN (SELECT unnest(?::VARCHAR[])))
    """, [list(completed)]).fetchall()}


def job_copies(connection, record_key: str) -> list[str]:
    """The record keys counted as copies of this record's job, itself included."""
    if not active(connection):
        return [record_key]
    return [row[0] for row in connection.execute("""
        SELECT other.record_key FROM job_groups own JOIN job_groups other USING(job_group)
        WHERE own.record_key = ? AND NOT own.excluded AND NOT other.excluded""", [record_key]).fetchall()] or [record_key]


# --- Searching each job once -----------------------------------------------------------

def attach_search_state(connection, jobs) -> None:
    """Attach each row's job and whether it is handled or archived."""
    if not jobs or not active(connection):
        return
    register_job_states(connection)
    states = {row[0]: row[1:] for row in connection.execute(f"""
        SELECT g.record_key, g.job_group, state.postings, state.job_has_description,
               CASE WHEN state.action_status IN {_HANDLED_SQL} THEN 'handled' WHEN state.job_archived THEN 'archived' END
        FROM job_groups g JOIN job_states state USING(job_group)""").fetchall()}
    for job in jobs:
        if state := states.get(job["record_key"]):
            job["job_group"], job["job_postings"], job["job_has_description"], job["job_hold"] = state


def one_search_per_job(jobs, expired=lambda job: False):
    """The rows that may still be searched, so that copies never repeat a search.

    Handled and archived jobs are left alone. When a copy already has the full
    description, only that copy can still need its employer link, and nothing is left to
    find once any copy's link is verified. An expired copy does not stop the others.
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
        if members[0]["job_has_description"]:
            described = [job for job in kept if job.get("description_state") == "FULL_JD"]
            kept = [] if any(trusted_key(job) for job in members) else described
        keep = {id(job) for job in kept}
        dropped |= {id(job) for job in members if id(job) not in keep}
    return [job for job in jobs if id(job) not in dropped]


def handled(connection, record_key: str) -> bool:
    """Whether my latest action on this record's job is Applied or Removed, read fresh."""
    if not active(connection):
        return False
    row = connection.execute("""
        SELECT s.status FROM job_groups own JOIN job_groups other USING(job_group)
        JOIN application_status s ON s.record_key = other.record_key
        WHERE own.record_key = ? AND NOT other.excluded
        ORDER BY s.updated_at DESC NULLS LAST, s.record_key LIMIT 1""", [record_key]).fetchone()
    return bool(row and row[0] in ("applied", "removed"))


# --- The Repeats view ------------------------------------------------------------------

def repeats(connection) -> list[dict]:
    """Every job with more than one stored copy, newest match first, with its reasons."""
    if not active(connection):
        return []
    cursor = connection.execute("""
        SELECT g.job_group, g.posting_group, g.record_key, g.match_reason, g.similarity, g.matched_record_key, g.detail,
               g.matched_at, g.alert_at, g.has_description, g.excluded, r.source, r.title, r.company_name, r.location,
               s.status, s.updated_at AS action_at,
               other.title AS matched_title, other.company_name AS matched_company, other.source AS matched_source
        FROM job_groups g JOIN raw_jobs r USING(record_key) LEFT JOIN application_status s USING(record_key)
        LEFT JOIN raw_jobs other ON other.record_key = g.matched_record_key
        QUALIFY count(*) OVER (PARTITION BY g.job_group) > 1
        ORDER BY g.job_group, g.posting_group, g.match_reason = 'url' NULLS FIRST, g.alert_at, g.record_key""")
    columns = [column[0] for column in cursor.description]
    jobs = defaultdict(list)
    for row in cursor.fetchall():
        copy = dict(zip(columns, row))
        jobs[copy["job_group"]].append(copy)
    result = [dict(job_group=group, copies=copies,
                   postings=len({copy["posting_group"] for copy in copies}),
                   reasons=sorted({copy["match_reason"] for copy in copies if copy["match_reason"]}),
                   latest=max(copy["alert_at"] for copy in copies)) for group, copies in jobs.items()]
    return sorted(result, key=lambda job: (job["latest"], job["job_group"]), reverse=True)


def excluded_records(connection) -> dict[str, int]:
    if not active(connection):
        return {}
    return dict(connection.execute("SELECT r.source, count(*) FROM job_groups g JOIN raw_jobs r USING(record_key) "
                                   "WHERE g.excluded GROUP BY r.source ORDER BY r.source").fetchall())


def main(arguments=None) -> None:
    parser = argparse.ArgumentParser(description="Groups of copies of one job.")
    parser.add_argument("--corrected", nargs="+", metavar="RECORD_KEY", default=[],
                        help="records whose title and link were corrected: include them in matching again")
    options = parser.parse_args(arguments)
    if options.corrected:
        print(f"Records included again: {mark_title_link_corrected(options.corrected)}")
    else:
        refresh()
    with database.get_connection() as connection:
        print("Records left out of matching:", excluded_records(connection) or "none")


if __name__ == "__main__":
    main()
