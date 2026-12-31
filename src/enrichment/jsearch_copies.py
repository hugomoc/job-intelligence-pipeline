"""Descriptions from Google's public job listings, read through JSearch (user decision, December 24, 2026).

Some alert sites refuse our requests, and some alert links are protected. When the company site,
the job boards and the public search gave no description either, JSearch is asked once for the
job. It answers with data: neither the alert's site nor any address in the answer is ever opened.

A listing supplies the description only, under the rules of ``readable_copies``: the same company,
the same full title, a compatible place and a full text that does not say the job is closed. Its
link is not even stored. Without JSEARCH_API_KEY the step is off. The key is never printed, logged
or saved, so an error is reported by its type, never by its text.

Fields and prices: https://www.openwebninja.com/api/jsearch/docs (one page = one request).

    python -m src.enrichment.jsearch_copies --test 30     asks for 30 jobs of a backup copy, saves nothing
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import tempfile
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from src import database
from src.enrichment.job_description import JobDescriptionResult, count_words

API_URL = "https://api.openwebninja.com/jsearch/search-v2"
KEY_ENV = "JSEARCH_API_KEY"
PER_RUN_ENV, PER_MONTH_ENV = "JSEARCH_MAX_REQUESTS_PER_RUN", "JSEARCH_MAX_REQUESTS_PER_MONTH"
PER_RUN, PER_MONTH = 10, 190
SOURCE = "copy_jsearch"
TABLE = "jsearch_requests"
ANSWERS = "jsearch_answers"         # what JSearch returned, so a corrected rule needs no new request
_KEPT_FIELDS = ("job_title", "employer_name", "job_city", "job_state", "job_country", "job_location",
                "job_is_remote", "job_publisher", "job_description")
COUNTER = "jsearch_requests.json"   # beside the database: requests per month, by runs and by the test command
ALERT_DAYS = 14
SAME_TEXT = 0.5                     # two sites shorten or format one text differently
SPECIFIC_TITLE_WORDS = 4            # with the same company and place, such a title names one job
TIMEOUT_SECONDS = 60                # advised by JSearch's help pages
FAILURES_IN_A_ROW = 3
REFUSALS = {401: "the key is missing or wrong", 403: "the key has no JSearch subscription",
            429: "the quota is used up"}
NO_RESULTS, NO_ANSWER, REFUSED = "no results", "JSearch did not answer", "refused by JSearch"
# From the least to the most alike: a job without an accepted listing reports its closest one.
_REASONS = ("another company", "another title", "location not confirmed", "no full description", "the job is closed")


def _number(name, default) -> int:
    try:
        return max(int(os.environ.get(name, "").strip()), 0)
    except ValueError:
        return default


def limits() -> tuple[int, int]:
    """(requests per run, requests per calendar month)."""
    return _number(PER_RUN_ENV, PER_RUN), _number(PER_MONTH_ENV, PER_MONTH)


# --- One job and its listings -------------------------------------------------------------

@dataclass(frozen=True)
class Decision:
    reason: str                                 # '' when a listing was accepted
    result: JobDescriptionResult | None = None
    publisher: str = ""
    words: int = 0


def query(job) -> str:
    """Title, company, and the city or "remote"."""
    from src.work_location import REMOTE, read_location, title_modes
    location = str(job.get("location") or "")
    if REMOTE in read_location(location).modes | title_modes(job.get("title")):
        place = "remote"
    else:
        place = re.sub(r"\([^)]*\)", " ", location).split(",")[0]
    return " ".join(f"{job.get('title') or ''} {job.get('company_name') or ''} {place}".split())


def _listings(answer) -> list[dict]:
    """The jobs in ``data.jobs`` or in ``data``."""
    try:
        data = answer.json().get("data")
    except (ValueError, AttributeError):
        return []
    jobs = data.get("jobs") if isinstance(data, dict) else data
    return [item for item in jobs if isinstance(item, dict)] if isinstance(jobs, list) else []


def _result(listing) -> JobDescriptionResult:
    from src.work_location import country_label
    text = lambda name: str(listing.get(name) or "").strip()          # noqa: E731
    remote, country = listing.get("job_is_remote") is True, text("job_country").upper()
    place = ", ".join(part for part in (text("job_city"), text("job_state")) if part) or text("job_location")
    if country and country != "US":
        place = ", ".join(part for part in (place, country_label(country)) if part)
    elif country and not place:
        place = "United States"
    if remote:
        place = f"{place} (Remote)" if place else "Remote"
    description = text("job_description")
    return JobDescriptionResult(
        requested_url=API_URL, final_url=None, status="enriched", http_status=200, extraction_method=SOURCE,
        description=description, word_count=count_words(description), error_message=None,
        resolved_title=text("job_title"), resolved_company=text("employer_name"), resolved_location=place,
        # Google builds its listings from the JobPosting data of the page.
        resolved_location_source="jobposting_json_ld")


def _plain_title(title) -> str:
    """"Data Engineer III Jobs" is "Data Engineer III": BeBee adds the last word."""
    return re.sub(r"\s+jobs?\s*$", "", str(title or ""), flags=re.I)


_CARE = frozenset({"health", "healthcare", "hospital", "hospitals", "clinic", "clinics", "medical", "center", "system"})


def _care_provider(name) -> str:
    """"Sentara Hospitals" and "Sentara Health" are one employer: the name before the care words, or ''."""
    from src.duplicate_jobs import company_key
    words = company_key(name).split()
    own = [word for word in words if word not in _CARE]
    return " ".join(own) if len(own) < len(words) and len("".join(own)) >= 5 else ""


def _rejection(job, result) -> str:
    from src.enrichment.closed_notice import UNKNOWN, saved_text_state
    from src.enrichment.official_job_resolver import incomplete_description
    from src.enrichment.readable_copies import content_rejection
    job = dict(job, title=_plain_title(job.get("title")))
    if (own := _care_provider(job.get("company_name"))) and own == _care_provider(result.resolved_company):
        job["company_name"] = result.resolved_company
    if reason := content_rejection(job, replace(result, resolved_title=_plain_title(result.resolved_title))):
        return next((known for known in _REASONS if reason.startswith(known)), reason)
    if incomplete_description(result) or result.description.endswith(("...", "…")):
        return "no full description"            # too short, or a snippet
    return "" if saved_text_state(result.description).state == UNKNOWN else "the job is closed"


def _same_text(left, right) -> bool:
    from src.enrichment.job_identity import description_similarity
    return (left.casefold().split() == right.casefold().split()
            or (description_similarity(left, right) or 0) >= SAME_TEXT)


def decide(job, listings) -> Decision:
    """The one text for this job, or why there is none."""
    accepted, closest = [], None
    for listing in listings:
        result, publisher = _result(listing), str(listing.get("job_publisher") or "").strip()
        reason = _rejection(job, result)
        found = Decision(reason, None if reason else result, publisher, result.word_count)
        if not reason:
            accepted.append(found)
        elif closest is None or _REASONS.index(reason) > _REASONS.index(closest.reason):
            closest = found
    if not accepted:
        return closest or Decision(NO_RESULTS)
    from src.enrichment.job_identity import title_main_words
    best = max(accepted, key=lambda found: found.words)         # the first of the longest
    if (len(title_main_words(_plain_title(job.get("title")), (job.get("location"),))) < SPECIFIC_TITLE_WORDS
            and any(not _same_text(best.result.description, other.result.description) for other in accepted)):
        return Decision("different texts", None, best.publisher, best.words)
    return best


# --- Which jobs ----------------------------------------------------------------------------

def _asked(connection) -> set[str]:
    """Every copy of the jobs asked before."""
    if not database.table_exists(connection, TABLE):
        return set()
    asked = {key for key, in connection.execute(f"SELECT record_key FROM {TABLE}").fetchall()}
    if database.table_exists(connection, "job_groups"):
        asked |= {key for key, in connection.execute(
            f"SELECT other.record_key FROM {TABLE} JOIN job_groups own USING (record_key)"
            " JOIN job_groups other ON other.job_group = own.job_group").fetchall()}
    return asked


def qualifying(rows, *, candidate, asked=frozenset(), now=None, far_from_home=False) -> list[dict]:
    """One record per job that may be asked: remote and near home first, then the newest alert.

    ``rows``: the enrichment inventory, which already leaves out closed and archived jobs. The
    normal steps are finished when the job's search ended (an agency has none) and its site
    refused us or its link is protected. A search cooldown, or a guessed job board that is still
    to be checked, does not make the job wait (PROJECT_CONTROL.md, section 2). ``far_from_home``
    gives the jobs that are left out only because the user will not move there.
    """
    from src.enrich_jobs import as_utc_datetime, confirmed_expired, paid_search_pending, prior_public_search_concluded
    from src.enrichment.daily_queue import location_group
    from src.enrichment.readable_copies import latest_alert
    from src.enrichment.retrieval_policy import POLICY_SKIPPED, protected_alert_url
    from src.enrichment.staffing_agencies import is_staffing_agency
    from src.job_title_filter import classify_job_title
    from src.targeted_enrichment import _unhandled_members, processing_groups
    from src.work_location import GROUP_ORDER
    now = now or datetime.now(timezone.utc)
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    first_groups = GROUP_ORDER["local_type_unknown"]        # remote, hybrid and on-site near home come before it
    found = []
    for members in processing_groups(rows).values():
        tried = [job for job in _unhandled_members(members) if job.get("previous_status")]
        if (not tried or any(job["record_key"] in asked or job["description_state"] == "FULL_JD"
                             or confirmed_expired(job) or paid_search_pending(job) for job in members)):
            continue
        job = max(tried, key=lambda j: (as_utc_datetime(j.get("previous_attempted_at")) or oldest, j["record_key"]))
        if bool(job.get("far_from_home")) is not far_from_home:
            continue
        alert = latest_alert(members)
        if (classify_job_title(job.get("title")).category != "STRONG_MATCH" or not job.get("company_name")
                or alert is None or alert < now - timedelta(days=ALERT_DAYS)
                or job["previous_status"] == "resolution_rejected"
                or not (prior_public_search_concluded(job) or is_staffing_agency(job["company_name"]))
                or not (job["previous_status"] in ("blocked", POLICY_SKIPPED) or protected_alert_url(job["apply_url"]))):
            continue
        later = GROUP_ORDER[location_group(members, candidate)] > first_groups
        found.append((later, -alert.timestamp(), job["record_key"], job))
    return [job for *_, job in sorted(found, key=lambda item: item[:3])]


def _kept_answers() -> dict[str, list[dict]]:
    with database.get_connection() as connection:
        if not database.table_exists(connection, ANSWERS):
            return {}
        return {key: json.loads(found) for key, found in connection.execute(
            f"SELECT record_key, listings FROM {ANSWERS}").fetchall()}


def _waiting_jobs(resume_hash) -> tuple[list[dict], list[dict], int]:
    """(jobs to ask, jobs asked before that still have no description, jobs skipped as far from home)."""
    from src.candidate_location import candidate_for_resume
    from src.enrich_jobs import load_jobs_to_enrich
    rows = load_jobs_to_enrich(limit=None, minimum_words=80, source=None, retry_failed=True, force=False,
                               resume_hash=resume_hash, deduplicate=False, inventory_only=True)
    with database.get_connection() as connection:
        asked = _asked(connection)
    candidate = candidate_for_resume(resume_hash)
    waiting = qualifying(rows, candidate=candidate, asked=asked)
    far_jobs = qualifying(rows, candidate=candidate, asked=asked, far_from_home=True)
    from src import run_journal_steps
    run_journal_steps.far_listed(far_jobs)              # the same count, listed for the run log (J-07 addition)
    far = len(far_jobs)
    if not asked:
        return waiting, [], far
    fresh = {job["record_key"] for job in waiting}
    return waiting, [job for job in qualifying(rows, candidate=candidate) if job["record_key"] not in fresh], far


# --- Requests and their limits ---------------------------------------------------------------

def _client() -> httpx.Client:
    return httpx.Client(timeout=TIMEOUT_SECONDS, follow_redirects=False)


def _counter() -> Path:
    return Path(database.DATABASE_PATH).parent / COUNTER


def _month(when=None) -> str:
    return (when or datetime.now(timezone.utc)).astimezone().strftime("%Y-%m")


def _counted() -> dict:
    try:
        saved = json.loads(_counter().read_text(encoding="utf-8"))
        return {str(month): int(count) for month, count in saved.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def month_used() -> int:
    """This month's requests: the counter, or the saved jobs when the counter was lost."""
    with database.get_connection() as connection:
        saved = connection.execute(f"SELECT asked_at FROM {TABLE}").fetchall() if database.table_exists(
            connection, TABLE) else []
    return max(_counted().get(_month(), 0), sum(_month(when) == _month() for when, in saved))


def _count(used) -> None:
    """Saved before the request is sent, so a request is never missing from the limit."""
    with tempfile.NamedTemporaryFile("w", dir=_counter().parent, delete=False, encoding="utf-8") as file:
        json.dump({**_counted(), _month(): used}, file)
    os.replace(file.name, _counter())


def _save(job, decision, listings=None) -> bool:
    """Remember that the job was asked and what came back, and keep an accepted text. Never a link.

    Without ``listings`` a kept answer was read again: the time of its request stays.
    """
    from src.enrich_jobs import update_job_description
    from src.verified_posting_identity import description_hash
    accepted = decision.result is not None and update_job_description(job, decision.result, replace_incomplete=True)
    with database.get_connection() as connection:
        connection.execute(f"CREATE TABLE IF NOT EXISTS {TABLE} (record_key VARCHAR PRIMARY KEY,"
                           " asked_at TIMESTAMPTZ NOT NULL, result VARCHAR NOT NULL, publisher VARCHAR)")
        connection.execute(f"CREATE TABLE IF NOT EXISTS {ANSWERS} (record_key VARCHAR PRIMARY KEY, listings VARCHAR NOT NULL)")
        connection.execute("BEGIN TRANSACTION")
        outcome = ["accepted" if accepted else decision.reason or "not saved", decision.publisher if accepted else None]
        if listings is None:
            connection.execute(f"UPDATE {TABLE} SET result = ?, publisher = ? WHERE record_key = ?",
                               [*outcome, job["record_key"]])
        else:
            connection.execute(f"INSERT OR REPLACE INTO {TABLE} VALUES (?, ?, ?, ?)",
                               [job["record_key"], datetime.now(timezone.utc), *outcome])
            connection.execute(f"INSERT OR REPLACE INTO {ANSWERS} VALUES (?, ?)", [
                job["record_key"], json.dumps([{name: item.get(name) for name in _KEPT_FIELDS} for item in listings])])
        if accepted:
            connection.execute(
                "UPDATE job_enrichment_attempts SET description_source = ?, description_word_count = ?,"
                " description_hash = ? WHERE record_key = ?",
                [SOURCE, decision.words, description_hash(decision.result.description), job["record_key"]])
        connection.execute("COMMIT")
    return accepted


def _ask(jobs, key, *, most, save, report, tell=None) -> None:
    """One request per job until a limit or a refusal. ``report`` stays true if anything fails."""
    per_month = report["month_limit"]
    failures = 0
    with _client() as client:
        for job in jobs:
            if report["asked"] >= most:
                break
            if report["month_used"] >= per_month:
                report["stopped"] = f"The monthly limit of {per_month} requests was reached."
                break
            _count(report["month_used"] + 1)
            report["month_used"] += 1
            report["asked"] += 1
            report["waiting"] -= 1
            try:
                answer = client.get(API_URL, params={"query": query(job), "country": "us", "num_pages": "1"},
                                    headers={"x-api-key": key})
            except httpx.HTTPError:
                answer = None
            if answer is not None and answer.status_code in REFUSALS:
                decision = Decision(REFUSED)
                report["stopped"] = (f"JSearch refused a request (HTTP {answer.status_code}: "
                                     f"{REFUSALS[answer.status_code]}).")
            elif answer is None or answer.status_code >= 500:
                decision = Decision(NO_ANSWER)
                failures += 1
                if failures == FAILURES_IN_A_ROW:
                    report["stopped"] = f"JSearch did not answer {FAILURES_IN_A_ROW} times in a row."
            else:
                failures = 0
                listings = _listings(answer)
                decision = decide(job, listings)
                if save and not _save(job, decision, listings) and decision.result is not None:
                    decision = Decision("not saved")
            if decision.result is not None:
                report["accepted"] += 1
            else:
                report["rejected"][decision.reason] = report["rejected"].get(decision.reason, 0) + 1
            if tell:
                tell(job, decision)
            if report["stopped"]:
                break


def run(*, resume_hash) -> dict | None:
    """The step of the daily run, after enrichment and before scoring. It never fails the run."""
    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        return None
    per_run, per_month = limits()
    report = dict(asked=0, accepted=0, rejected={}, waiting=0, far_from_home=0, stopped="", month_used=0,
                  month_limit=per_month)
    try:
        report["month_used"] = month_used()
        jobs, asked_before, report["far_from_home"] = _waiting_jobs(resume_hash)
        report["waiting"] = len(jobs)
        kept = _kept_answers() if asked_before else {}
        from src import run_journal_steps          # readable run logs (J-07), reporting only
        for job in asked_before:                # free: the rules may have changed since
            decision = decide(job, kept.get(job["record_key"], ()))
            if decision.result is not None and _save(job, decision):
                report["accepted"] += 1
                run_journal_steps.google_listing(job, decision, reused=True)
        _ask(jobs, key, most=per_run, save=True, report=report, tell=run_journal_steps.google_listing)
    except Exception as error:                  # its text could hold the request, so only its type is shown
        report["stopped"] = f"An error stopped this step ({type(error).__name__})."
        from src import run_journal
        run_journal.error(type(error).__name__ + " (its text is not shown: it could hold the request)",
                          step="09-google-listings", what="asking Google job listings", job={})
    return report


def line(report) -> str:
    """The report in one line, for the run log."""
    rejected = "; ".join(f"{reason}: {count}" for reason, count in report["rejected"].items()) or "none"
    return (f"Google job listings (JSearch): asked {report['asked']}, accepted {report['accepted']}, "
            f"rejected ({rejected}), still waiting {report['waiting']}, "
            f"this month {report['month_used']}/{report['month_limit']}"
            + (f". {report['stopped']}" if report["stopped"] else ""))


# --- The card ----------------------------------------------------------------------------------

def attach_publishers(connection, jobs) -> None:
    keys = {job["record_key"]: job for job in jobs if job.get("description_source") == SOURCE}
    if keys and database.table_exists(connection, TABLE):
        for key, publisher in connection.execute(
                f"SELECT record_key, publisher FROM {TABLE} WHERE publisher IS NOT NULL").fetchall():
            if key in keys:
                keys[key]["jsearch_publisher"] = publisher


def card_note(job) -> str | None:
    if job.get("description_source") != SOURCE:
        return None
    publisher = " ".join(re.sub(r"[^\w\s.,&'/-]|_", " ", str(job.get("jsearch_publisher") or "")).split())[:60]
    return "Description from Google job listings" + (f" (via {publisher})" if publisher else "")


# --- The test command ----------------------------------------------------------------------------

def main_checkout() -> Path:
    """The folder with the real data and .env, also when this file is in a separate worktree."""
    root = Path(__file__).resolve().parents[2]
    pointer = root / ".git"
    if pointer.is_file():                       # gitdir: <main checkout>/.git/worktrees/<name>
        git_folder = Path(pointer.read_text(encoding="utf-8").partition("gitdir:")[2].strip())
        if git_folder.parent.name == "worktrees":
            return git_folder.parents[2]
    return root


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Ask JSearch about jobs of a backup copy and save nothing.")
    parser.add_argument("--test", type=int, required=True, metavar="N", help="how many jobs to ask, one request each")
    wanted = parser.parse_args(argv).test
    if wanted < 1:
        parser.error("N must be 1 or more")
    from dotenv import load_dotenv
    root = main_checkout()
    load_dotenv(root / ".env")
    key = os.environ.get(KEY_ENV, "").strip()
    if not key:
        print(f"{KEY_ENV} is not set in {root / '.env'}. Nothing was asked.")
        return 1
    backups = sorted((root / "data" / "backups").glob("*.duckdb"), key=lambda path: path.stat().st_mtime)
    if not backups:
        print(f"No backup was found in {root / 'data' / 'backups'}. Nothing was asked.")
        return 1
    # In the same folder as the real database, so runs and tests share one request counter.
    copy = root / "data" / f"jsearch-test-copy-{os.getpid()}.duckdb"
    os.environ[database.FORBID_DEFAULT_DATABASE_ENV] = "1"
    previous, database.DATABASE_PATH = database.DATABASE_PATH, copy
    report = dict(asked=0, accepted=0, rejected={}, waiting=0, stopped="", month_used=0, month_limit=limits()[1])
    totals: dict[str, Counter] = {}

    def tell(job, decision):
        source = str(job.get("source") or "unknown")
        outcome = "accepted" if decision.result is not None else decision.reason
        totals.setdefault(source, Counter()).update(["asked", outcome])
        print(" | ".join((job["title"], job["company_name"], source, outcome, decision.publisher or "-",
                          f"{decision.words} words")), flush=True)
    try:
        print(f"Copying {backups[-1].name} and selecting jobs (about 30 seconds)...", flush=True)
        shutil.copyfile(backups[-1], copy)
        from src.score_backlog import load_latest_resume_hash
        report["month_used"] = month_used()
        jobs, _, _ = _waiting_jobs(load_latest_resume_hash(""))
        report["waiting"] = len(jobs)
        print(f"{len(jobs)} jobs qualify; asking up to {min(wanted, len(jobs))}.\n", flush=True)
        _ask(jobs, key, most=wanted, save=False, report=report, tell=tell)
    except Exception as error:
        report["stopped"] = f"An error stopped the test ({type(error).__name__})."
    finally:
        database.DATABASE_PATH = previous
        for leftover in copy.parent.glob(copy.name + "*"):
            leftover.unlink()
    print("\nTotals per source")
    for source, counts in sorted(totals.items()):
        rejected = "; ".join(f"{reason}: {count}" for reason, count in counts.items()
                             if reason not in ("asked", "accepted"))
        print(f"{source}: asked {counts['asked']}, accepted {counts['accepted']}" + (f" ({rejected})" if rejected else ""))
    print(line(report) + "\nNothing was saved except the number of requests.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
