"""What one enrichment run did, in plain words: built once, saved with the run, shown in the app.

Each run has one JSON file in a folder beside the daily queue's cursor, so each database has
its own runs and the database schema is unchanged. The file is written when the run starts
and replaced when it ends, so a run that was cut off says so instead of being missing.
It holds counts, site names and times only: no job, link, search text or personal data.
"""
from __future__ import annotations

import json
import os
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

from src.enrichment.rate_limit_cooldown import is_linkedin_url
from src.run_lock import still_running

NOT_FINISHED = "The run has not finished: it is still running, or the app or this computer stopped."
STILL_RUNNING = "The run is still in progress."
INTERRUPTED = "The run was interrupted: the app or this computer stopped before it finished."
PUT_OFF = {
    "pending_paid_search": "Search limit used up",
    "provider_deferred": "Search provider unavailable",
    "host_cooldown": "A site limited us",
    "persistence_error": "Could not be saved",
}
NOT_REACHED = ("rate_limit", "unfinished")
BOARD_NAMES = {"greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby", "smartrecruiters": "SmartRecruiters",
               "icims": "iCIMS", "workday": "Workday", "workable": "Workable", "jazzhr": "JazzHR", "avature": "Avature",
               "careerplug": "CareerPlug", "manatal": "careers-page.com", "oracle": "Oracle Cloud", "paylocity": "Paylocity",
               "dayforce": "Dayforce", "bamboohr": "BambooHR", "jobvite": "Jobvite", "eightfold": "Eightfold",
               "teamtailor": "Teamtailor", "gem": "Gem"}
COMPANY_SITE = "Company's own site"
FAR_STEPS = {"searches": "descriptions and links", "google_listings": "Google job listings", "scoring": "AI scoring"}


def folder() -> Path:
    from src.enrichment.daily_queue import checkpoint_path
    return checkpoint_path().with_suffix(".runs")


def board_name(url) -> str:
    from src.enrichment.official_job_resolver import ats_type_for_url
    platform = ats_type_for_url(str(url))
    return BOARD_NAMES.get(platform, str(platform).capitalize()) if platform else COMPANY_SITE


def local_time(value) -> str:
    return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M") if value else ""


def why_ended(reason, *, selected, outside_limit, error=None) -> str:
    if reason == "time_limit":
        return "The time limit was reached."
    if reason == "global_rate_limit":
        from src.enrichment.host_pauses import STOP_HOSTS
        return f"{STOP_HOSTS} different sites limited us within a minute, so the run stopped early."
    if reason == "interruption":
        if isinstance(error, Exception):
            return f"An error stopped the run ({type(error).__name__})."
        return "The run was interrupted, for example because it was stopped or the page was reloaded."
    if not selected:
        return "No job was waiting."
    return (f"All {selected} selected jobs were processed; the batch size left {outside_limit} for a later run."
            if outside_limit else f"All {selected} selected jobs were processed.")


def _sites(guard, cooldown=None) -> dict:
    """The parts that posting checks after enrichment can still change."""
    limited = []
    for row in guard.report():
        pause = f"Until {local_time(guard.paused_until(row['host']))}"
        if is_linkedin_url(f"https://{row['host']}/"):
            pause = f"Until {local_time(cooldown.until_iso())}" if cooldown is not None and cooldown.until else ""
        limited.append(dict(site=row["host"], times_limited=row["responses"], jobs_put_off=row["jobs_deferred"],
                            jobs_went_on=row["guesses_skipped"], pause=pause))
    return dict(limited_sites=sorted(limited, key=lambda row: (-row["times_limited"], row["site"])),
                requests=[dict(site=host or "unknown", requests=count)
                          for host, count in sorted(guard.requests.items(), key=lambda item: (-item[1], item[0]))])


class RunSummary:
    """One run's file. Saving never fails the run."""

    def __init__(self, *, run_id=None, kind="daily", selected=0, search_limit=0, guard=None):
        started = datetime.now(timezone.utc)
        self.data = dict(run_id=run_id or uuid.uuid4().hex, kind=kind,
                         started=started.isoformat(timespec="seconds"), finished=None, why=NOT_FINISHED,
                         selected=selected, searches=dict(used=0, limit=search_limit))
        self.path = folder() / f"{started:%Y%m%dT%H%M%S%f}-{self.data['run_id']}.json"
        self.guard, self.cooldown = guard, None
        self.save()

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False, encoding="utf-8") as file:
                json.dump(self.data, file)
            os.replace(file.name, self.path)
        except OSError:
            pass

    def finish(self, *, reason, coverage, budget, client=None, error=None) -> dict:
        """``coverage``: the queue's report for a daily run; empty for a scoped one."""
        guard, selected = self.guard, self.data["selected"]
        counts = coverage["postings"] if coverage else guard.put_off
        processed = guard.jobs_processed
        outside = coverage["postings"]["manual_limit"] if coverage else 0
        stopped = (sum(counts[name] for name in NOT_REACHED) if coverage else max(selected - processed, 0))
        self.cooldown = getattr(client, "linkedin_cooldown", None)
        search_counts = getattr(client, "public_search_metrics", {}).get("serper", {})
        self.data.update(
            finished=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            why=why_ended(reason, selected=selected, outside_limit=outside, error=error),
            processed=processed,
            put_off={label: counts[name] for name, label in PUT_OFF.items() if counts.get(name)},
            not_reached=stopped + outside,
            descriptions=dict(sorted(guard.descriptions.items(), key=lambda item: (-item[1], item[0]))),
            searches=dict(used=budget.attempted, limit=budget.maximum),
            search_links_dropped=int(search_counts.get("goto_links_dropped", 0)),
            boards=dict(sorted(guard.boards.items(), key=lambda item: (-item[1], item[0]))),
            **_sites(guard, self.cooldown))
        self.save()
        return self.data

    def add_far_from_home(self, step, count) -> None:
        """How many jobs one step left out because the user will not move there. ``step``: a key of FAR_STEPS."""
        self.data.setdefault("far_from_home", {})[step] = count
        self.save()

    def add_google_listings(self, report) -> None:
        """What the JSearch step after enrichment did (jsearch_copies): counts only."""
        self.data["google_listings"] = report
        self.save()

    def add_job_boards(self, report) -> None:
        """What the job board search did (src.ats_search.run): counts, site names and dates only."""
        self.data["job_boards"] = report
        if self.data["finished"] is None:                        # the search ran alone
            self.data.update(finished=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                             why="The job board search ended.")
        self.save()

    def add_posting_checks(self) -> None:
        """The checks of current postings use the same guard after the summary was built."""
        self.data.update(_sites(self.guard, self.cooldown))
        self.save()


def saved_runs(limit=10) -> list[dict]:
    """The latest runs, newest first. A damaged file is left out."""
    runs = []
    try:
        paths = sorted(folder().glob("*.json"), reverse=True)
    except OSError:
        return runs
    for path in paths:
        if len(runs) == limit:
            break
        try:
            run = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(run, dict) and run.get("started") and run.get("why"):
                runs.append(run)
        except (OSError, ValueError):
            continue
    return runs


def why_text(run) -> str:
    if run.get("finished"):
        return run["why"]
    return STILL_RUNNING if still_running(datetime.fromisoformat(run["started"])) else INTERRUPTED


KINDS = {"daily": "Daily enrichment", "recent_hidden": "Recovery of hidden jobs", "posting_check": "Lookups before posting checks",
         "job_boards": "Job board search"}


def run_label(run) -> str:
    return f"{local_time(run['started'])} · {KINDS.get(run.get('kind'), 'Run')}"


def far_text(counts) -> str:
    """For example "Skipped because they are far from home: 3 jobs for descriptions and links, 1 for AI scoring"."""
    parts = [f"{counts[step]} for {name}" for step, name in FAR_STEPS.items() if counts.get(step)]
    if parts:
        number, _, rest = parts[0].partition(" ")
        parts[0] = f"{number} job{'' if number == '1' else 's'} {rest}"
    return "Skipped because they are far from home: " + (", ".join(parts) or "none")


def _site_row(row) -> dict:
    searched = row["searched"] or "Not searched today"
    return {"Site": row["site"], "Dates searched": searched + (" (not all)" if row["search_failed"] and row["found"] else ""),
            "Found": row["found"],
            **{name: row["removed"].get(kind, 0) for kind, name in (
                ("closed", "Closed"), ("location", "Location"), ("role", "Role"), ("must_have", "Must have"),
                ("skip_if_required", "Skip if required"), ("unread", "Could not be read"))},
            "Still to read": row["waiting"], "Already in the app": row["already"], "Updated": row["updated"], "New": row["new"]}


def render_job_boards(st, boards) -> None:
    st.markdown("**Job board search**")
    if boards["status"] == "done":
        used = "; ".join(f"{name.capitalize()}: {count}" for name, count in boards["credits"].items())
        st.write(f"Search credits used: {used}. Company boards read: {boards['boards_read']}")
        st.dataframe([_site_row(row) for row in boards["sites"]], hide_index=True)
    for note in boards["notes"]:
        st.write(note)


def render(st, run) -> None:
    """``st``: the Streamlit module or any container."""
    st.markdown(f"**Why the run ended:** {why_text(run)}")
    if run.get("job_boards"):
        render_job_boards(st, run["job_boards"])
    if "processed" not in run:
        return
    columns = st.columns(4)
    columns[0].metric("Jobs processed", run["processed"])
    columns[1].metric("Put off", sum(run["put_off"].values()))
    columns[2].metric("Not reached", run["not_reached"])
    columns[3].metric("Searches used", f"{run['searches']['used']} of {run['searches']['limit']}")
    if run["put_off"]:
        st.write("Put off until a later run: " + "; ".join(f"{why}: {count}" for why, count in run["put_off"].items()))
    if "far_from_home" in run:
        st.write(far_text(run["far_from_home"]))
    if run.get("search_links_dropped"):
        st.write(f"Search results left out because Google hid the real link: {run['search_links_dropped']}")
    if listings := run.get("google_listings"):
        st.markdown("**Descriptions from Google job listings (JSearch)**")
        st.write(f"Asked: {listings['asked']}; accepted: {listings['accepted']}; still waiting: {listings['waiting']}; "
                 f"requests this month: {listings['month_used']} of {listings['month_limit']}")
        if listings["rejected"]:
            st.write("Rejected: " + "; ".join(f"{why}: {count}" for why, count in listings["rejected"].items()))
        if listings["stopped"]:
            st.write(listings["stopped"])
    st.markdown("**Sites that limited us**")
    if run["limited_sites"]:
        st.dataframe([{"Site": row["site"], "Times limited": row["times_limited"], "Jobs put off": row["jobs_put_off"],
                       "Jobs that went on without it": row["jobs_went_on"], "Pause": row["pause"]}
                      for row in run["limited_sites"]], hide_index=True)
    else:
        st.caption("None.")
    for title, rows in (
            ("Descriptions found, by source", [{"Source": name, "Descriptions": n} for name, n in run["descriptions"].items()]),
            ("Jobs found, by job board", [{"Job board": name, "Jobs": n} for name, n in run["boards"].items()]),
            ("Requests, by site", [{"Site": row["site"], "Requests": row["requests"]} for row in run["requests"]])):
        st.markdown(f"**{title}**")
        if rows:
            st.dataframe(rows, hide_index=True)
        else:
            st.caption("None.")
