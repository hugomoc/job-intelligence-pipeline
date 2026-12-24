"""Run logs on screen: the end of a long log, and a button that downloads all of it."""
from __future__ import annotations

from src.run_summary import local_time
from src.workflow_observability import saved_runs

SHOWN_LINES = 300
NAMES = {"ingestion": "email ingestion", "enrichment": "description enrichment",
         "scoring": "AI scoring", "workflow": "daily workflow"}
KINDS = {"daily": "Daily run", "ingestion": "Email ingestion", "enrichment": "Description enrichment",
         "scoring": "AI scoring", "recent_hidden": "Recovery of hidden jobs"}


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


def show_saved_logs(st) -> None:
    """The logs saved in the run folders, so they are still here after a click or a restart."""
    runs = saved_runs()
    if not runs:
        st.caption("No log has been saved yet.")
        return
    chosen = runs[st.selectbox("Run", range(len(runs)), key="run-log-choice", format_func=lambda index: (
        f"{local_time(runs[index]['started'])} · {KINDS.get(runs[index]['kind'], 'Run')}")) or 0]
    for name in NAMES:
        if name in chosen["logs"]:
            try:
                lines = chosen["logs"][name].read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError as error:
                st.caption(f"The {NAMES[name]} log could not be read: {error.strerror}.")
                continue
            show_log(st, name, lines, place="operations", file_name=f"{name}-{chosen['id'][:8]}.log")
