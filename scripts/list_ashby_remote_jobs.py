"""List saved Ashby jobs whose location is a place and "Remote" (J-21). It only reads.

    python scripts/list_ashby_remote_jobs.py --database path/to/jobs.duckdb

Before J-21 a hybrid or on-site Ashby job was saved as "Boston, ...; Remote - United States". A job
that really is remote looks the same, so only its page can tell them apart: one page read for each
posting listed here. The database is opened read-only, nothing is requested and nothing is changed.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import duckdb

_POSTING = re.compile(r"https?://jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?=[/?#]|$)", re.I)


def place_and_remote(location) -> bool:
    """'Boston, Massachusetts, United States; Remote - United States', not 'Remote' or 'Austin (Remote)'."""
    remote = [bool(re.search(r"\bremote\b", part, re.I)) for part in str(location or "").split(";") if part.strip()]
    return any(remote) and not all(remote)


def _has_table(connection, name) -> bool:
    return bool(connection.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = ?", [name]).fetchone()[0])


def saved_jobs(connection) -> list[dict]:
    """One row for each saved job, with the posting its location was read from."""
    status = ("(SELECT max(status) FROM application_status s WHERE s.record_key = j.record_key)"
              if _has_table(connection, "application_status") else "NULL")
    scored = ("EXISTS (SELECT 1 FROM resume_job_scores s WHERE s.record_key = j.record_key)"
              if _has_table(connection, "resume_job_scores") else "false")
    rows = connection.execute(f"""
        SELECT j.record_key, j.company_name, j.title, j.location, e.official_job_url, e.final_url,
               e.official_resolved_location, e.resolved_candidate_location, coalesce({status}, 'new'), {scored}
        FROM job_enrichment_attempts e JOIN raw_jobs j USING (record_key)
        WHERE concat_ws(' ', e.official_job_url, e.final_url) ILIKE '%jobs.ashbyhq.com/%'
        ORDER BY lower(j.company_name), lower(j.title), j.record_key""").fetchall()
    found = []
    for key, company, title, alert, official_url, final_url, official, read, status, scored in rows:
        posting = _POSTING.match(official_url or "") or _POSTING.match(final_url or "")
        saved = next((text for text in (official, read) if place_and_remote(text)), None)
        if posting and saved:
            found.append(dict(record_key=key, company=company, title=title, alert=alert, saved=saved, status=status,
                              scored=bool(scored), posting=posting[2].casefold(),
                              url=f"https://jobs.ashbyhq.com/{posting[1]}/{posting[2]}"))
    return found


def report(jobs) -> str:
    lines = []
    for job in jobs:
        lines += [f"{job['company']} | {job['title']} | {job['status']}{', scored' if job['scored'] else ''}",
                  f"    saved: {job['saved']}", f"    alert: {job['alert'] or 'no location'}", f"    {job['url']}"]
    new = [job for job in jobs if job["status"] == "new"]
    lines += ["" if jobs else "No such job.",
              f"Saved jobs listed: {len(jobs)} ({len(new)} new, {sum(job['scored'] for job in new)} of those with a score)",
              f"Page reads needed to correct all of them: {len({job['posting'] for job in jobs})}",
              f"Page reads needed for the new ones only: {len({job['posting'] for job in new})}",
              "Nothing was changed."]
    return "\n".join(lines)


def main(arguments=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--database", type=Path, required=True, help="the application database, or a copy of it")
    path = parser.parse_args(arguments).database.expanduser()
    if not path.is_file():
        print(f"Database not found: {path}", file=sys.stderr)
        return 1
    try:
        with duckdb.connect(str(path), read_only=True) as connection:
            print(report(saved_jobs(connection)))
    except duckdb.IOException as error:
        print(f"The database cannot be read now. Close the app or wait for the run to end, then try again.\n{error}",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
