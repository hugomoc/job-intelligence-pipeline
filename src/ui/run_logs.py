"""Run logs on screen: the latest run at the top of the page, and every saved run in Operations > Run logs.

Runs saved with step files (J-07): choose a run, then a step, with that step's totals at the top; find a
job's lines across all steps; download all logs as one zip. Older runs open as before: the end of each
log on screen and a button that downloads all of it.
"""
from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from src import run_journal
from src.run_summary import local_time
from src.workflow_observability import saved_runs

SHOWN_LINES = 300
FOUND_LINES = 500
NAMES = {"ingestion": "email ingestion", "enrichment": "description enrichment",
         "scoring": "AI scoring", "workflow": "daily workflow"}
KINDS = {"daily": "Daily run", "ingestion": "Email ingestion", "enrichment": "Description enrichment",
         "scoring": "AI scoring", "recent_hidden": "Recovery of hidden jobs", "scoring_drain": "Scoring drain",
         "enrichment_drain": "Description drain", "job_boards": "Job board search", "posting_check": "Posting check"}


def show_log(st, name, lines, *, place, file_name=None, title=None, note=None) -> None:
    """``place`` keeps the buttons of one log apart when it is on two tabs."""
    if not lines:
        return
    label = f"{NAMES[name]} log"
    with st.expander(title or label[0].upper() + label[1:]):
        if note:
            st.caption(note)
        if len(lines) > SHOWN_LINES:
            st.caption(f"The last {SHOWN_LINES} of {len(lines):,} lines. Download the log to read all of it.")
        st.code("\n".join(lines[-SHOWN_LINES:]), language="text")
    # "ignore": a download does not rerun the page, which would stop a run in progress.
    st.download_button(f"Download {label}", data=("\n".join(lines) + "\n").encode("utf-8", "replace"),
                       file_name=file_name or f"{name}.log", mime="text/plain", on_click="ignore",
                       key=f"download-{place}-{name}")


def run_file_name(name, run) -> str:
    return f"{name}-{run.id[:8]}.log" if run is not None else f"{name}.log"


def size_text(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MB" if size >= 1024 * 1024 else f"{max(size // 1024, 1)} KB"


def show_zip(st, directory, *, place) -> None:
    """"Download all logs (zip)" with its size, or why there is no zip yet."""
    directory = Path(directory)
    found = run_journal.find_zip(directory)
    if found is not None:
        try:
            data = found.read_bytes()
        except OSError as error:
            st.warning(f"The zip of all logs could not be read: {error.strerror or error}.")
            return
        st.download_button(f"Download all logs (zip, {size_text(len(data))})", data=data, file_name=found.name,
                           mime="application/zip", on_click="ignore", key=f"zip-{place}-{directory.name}")
        return
    if run_journal.still_working(directory):
        st.caption("The run is still working. Its zip of all logs is made when it ends.")
        return
    problem = run_journal.zip_problem(directory)
    if problem:
        st.warning(problem)
    else:
        st.caption("This run has no zip of all logs yet: it did not finish.")
    if st.button("Create the zip of all logs", key=f"make-zip-{place}-{directory.name}"):
        made = run_journal.finish_crashed(directory) if (directory / run_journal.RUNNING).exists() else (
            run_journal.make_zip(directory, run_journal.local_now())[0])
        if made is None:
            st.warning(run_journal.zip_problem(directory) or "The zip could not be made.")
        else:
            st.rerun()


def _last_lines(directory, code, count) -> tuple[list[str], int]:
    kept, total = deque(maxlen=count), 0
    for raw in run_journal.read_lines(directory, code):
        kept.append(raw)
        total += 1
    return list(kept), total


def _step_label(code) -> str:
    step = run_journal.BY_CODE.get(code, run_journal.ERRORS_STEP)
    return f"{code} · {step.title}"


def show_run_info(st, directory) -> None:
    """Which code ran and the settings that limited the run; a warning when the code may have been old."""
    info = run_journal.run_info(directory)
    if not info:
        return
    from src.code_version import lines as code_lines
    code = info.get("code") or {}
    for warning in code.get("warnings") or ():
        st.warning(warning)
    shown = [line for line in (code_lines(code) if code else ["Code: unknown."]) if line not in (code.get("warnings") or ())]
    settings = info.get("settings") or {}
    shown.append("Settings: " + ("; ".join(f"{name} {value}" for name, value in settings.items()) or "none recorded") + ".")
    st.caption("  \n".join(shown))


def show_step_logs(st, directory, run_id) -> None:
    directory = Path(directory)
    show_run_info(st, directory)
    show_zip(st, directory, place="operations")
    codes = run_journal.step_files(directory)
    if not codes:
        st.caption("This run has no step file yet.")
        return
    code = st.selectbox("Step", codes, key=f"run-step-{run_id}", format_func=_step_label)
    totals = run_journal.step_totals(directory, code)
    if totals:
        st.markdown(f"**{totals}**")
    elif code != run_journal.SUMMARY:
        st.caption("This step's totals are written when the run ends.")
    lines, total = _last_lines(directory, code, SHOWN_LINES)
    if total > SHOWN_LINES:
        st.caption(f"The last {SHOWN_LINES} of {total:,} lines. Download the step to read all of it.")
    st.code("\n".join(lines), language="text")
    st.download_button(f"Download {_step_label(code)}", on_click="ignore", mime="text/plain",
                       data=("\n".join(run_journal.read_lines(directory, code)) + "\n").encode("utf-8", "replace"),
                       file_name=f"{code}-{run_id[:8]}.log", key=f"download-step-{run_id}-{code}")
    wanted = st.text_input("Find a job: type a title or a company", key=f"find-job-{run_id}")
    if wanted.strip():
        found = run_journal.find_job(directory, wanted)
        if not found:
            st.caption("No line of this run is about such a job.")
        else:
            st.caption(f"{len(found):,} lines from all steps, in time order"
                       + (f"; the first {FOUND_LINES} are shown" if len(found) > FOUND_LINES else "") + ".")
            st.code("\n".join(line.raw for line in found[:FOUND_LINES]), language="text")


def show_saved_logs(st) -> None:
    """The logs saved in the run folders, so they are still here after a click or a restart."""
    runs = saved_runs()
    if not runs:
        st.caption("No log has been saved yet.")
        return
    chosen = runs[st.selectbox("Run", range(len(runs)), key="run-log-choice", format_func=lambda index: (
        f"{local_time(runs[index]['started'])} · {KINDS.get(runs[index]['kind'], 'Run')}")) or 0]
    if chosen.get("steps"):
        show_step_logs(st, chosen["directory"], chosen["id"])
        return
    for name in NAMES:
        if name in chosen["logs"]:
            try:
                lines = chosen["logs"][name].read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError as error:
                st.caption(f"The {NAMES[name]} log could not be read: {error.strerror}.")
                continue
            show_log(st, name, lines, place="operations", file_name=f"{name}-{chosen['id'][:8]}.log")


def show_run_results(st, workflow) -> None:
    """At the end of a run: a log problem and which code ran. Its numbers and zip are at the top of the page."""
    journal = getattr(workflow, "journal", None)
    if journal is None:
        return
    if journal.problems:
        st.warning("The log of this run is incomplete: " + "; ".join(journal.problems) + ". The run itself went on.")
    show_run_info(st, journal.directory)


def has_zip(directory) -> bool:
    return directory is not None and run_journal.find_zip(Path(directory)) is not None


def zip_covers(started_at) -> bool:
    """Whether the scoring that began then belongs to a saved run whose zip holds its log."""
    if started_at is None:
        return False
    try:
        moment = started_at if started_at.tzinfo else started_at.replace(tzinfo=timezone.utc)
        for run in saved_runs():
            files = run_journal.parts(run["directory"], "11-ai-scoring")
            if files and has_zip(run["directory"]) and datetime.fromisoformat(run["started"]) <= moment and (
                    moment.timestamp() <= max(path.stat().st_mtime for path in files)):
                return True
    except (OSError, ValueError):
        pass
    return False


def show_latest_run(st, *, place="top") -> None:
    """The latest finished run, above everything else: its date, its main numbers and the zip of all its logs.

    Everything is read from the run's folder, so it is the same after a click, a refresh or a restart."""
    from src.run_journal_summary import saved_numbers
    runs = saved_runs()
    working = [run for run in runs if run_journal.still_working(run["directory"])]
    finished = next((run for run in runs if run not in working), None)
    if working:
        st.info(f"The run started {local_time(working[0]['started'])} is still working. Its numbers and its zip of all "
                "logs are shown here when it ends.")
    if finished is None:
        return
    st.markdown(f"**Latest finished run: {local_time(finished['started'])} · {KINDS.get(finished['kind'], 'Run')}**")
    if not finished.get("steps"):
        st.caption("This run has no zip of all logs. Its logs are in Operations, under Run logs.")
        return
    numbers = saved_numbers(finished["directory"])
    if numbers:
        shown = list(numbers.items())
        for first in range(0, len(shown), 3):                 # three in a row, so that no label is cut
            for column, (label, value) in zip(st.columns(3), shown[first:first + 3]):
                column.metric(label, f"{value:,}")
    else:
        st.caption("This run has no totals: it did not finish, or its summary could not be written.")
    show_zip(st, finished["directory"], place=place)
