"""Bulk Remove on the Jobs page: tick cards, mark them all Removed at once, Undo the batch.

The job list is drawn in a Streamlit fragment, so ticking a box reruns only the list: the
jobs are not reloaded and the filters are not recomputed. Every other action on a card
(single Apply/Remove, pasting a description, rescoring) still reruns the whole page, as it
did before this list became a fragment.
"""
from __future__ import annotations

import streamlit as st

from src.repositories import recommendation_repository as repo
from src.ui.jobs_snapshot import apply_status_change, invalidate_data

TICK_PREFIX = "bulk-remove-tick-"
VIEW_KEY = "bulk_remove_view"
RESULT_KEY = "bulk_remove_result"
ERROR_KEY = "bulk_remove_error"
_FULL_RUN = "_bulk_remove_full_run"
_TICK_RUN = "_bulk_remove_tick_run"
BAR_KEY = "bulk-remove-bar"
# The keyed bar sits in a wrapper of its own size; the wrapper sticks within the job list.
_STICKY_CSS = f"""<style>
div:has(> .st-key-{BAR_KEY}) {{
    position: sticky; top: 3.75rem; z-index: 990; background-color: #ffffff;
    padding: 0.4rem 0; border-bottom: 1px solid rgba(128, 128, 128, 0.25);
}}
@media (prefers-color-scheme: dark) {{ div:has(> .st-key-{BAR_KEY}) {{ background-color: #0e1117; }} }}
</style>"""


def tick_key(record_key: str) -> str:
    return TICK_PREFIX + record_key


def ticked_keys(state, visible_keys) -> list[str]:
    """Ticked jobs among those on screen only, so a job out of view is never removed."""
    return [key for key in visible_keys if state.get(tick_key(key))]


def clear_ticks(state) -> None:
    for key in [key for key in state.keys() if str(key).startswith(TICK_PREFIX)]:
        del state[key]


def sync_view(state, view) -> None:
    """Clear the ticks whenever the page, a filter, the page size or the resume changes."""
    if state.get(VIEW_KEY) != view:
        clear_ticks(state)
        state[VIEW_KEY] = view


def _note_tick() -> None:
    st.session_state[_TICK_RUN] = True


def render_tick(job: dict) -> None:
    st.checkbox("Select", key=tick_key(job["record_key"]), on_change=_note_tick,
                help="Tick jobs, then use Mark as Removed to remove them all at once.")


def remove_ticked(visible_keys) -> None:
    """Callback: one bulk save, then patch the session snapshot (no reload)."""
    state = st.session_state
    keys = ticked_keys(state, visible_keys)
    state.pop(ERROR_KEY, None)
    try:
        batch = repo.remove_application_statuses(keys, reviewable_jobs=state.get("jobs_snapshot", []))
    except Exception:
        # The save is all or nothing; reload once in case the outcome is uncertain. Ticks stay for a retry.
        invalidate_data(state, "bulk remove error")
        state[ERROR_KEY] = "Could not remove the selected jobs. Nothing was changed. Please retry."
        return
    backlog_before = (state.get("scoring_backlog_snapshot") or {}).get("status")
    apply_status_change(state, batch.change, "removed")
    state[RESULT_KEY] = {"batch": batch, "undone": None, "backlog_before": backlog_before,
                         "backlog_after": (state.get("scoring_backlog_snapshot") or {}).get("status")}
    clear_ticks(state)


def undo_last() -> None:
    state = st.session_state
    result = state.get(RESULT_KEY)
    if not result or result.get("undone") is not None:
        return
    state.pop(ERROR_KEY, None)
    try:
        undo = repo.undo_bulk_removal(result["batch"], reviewable_jobs=state.get("jobs_snapshot", []))
    except Exception:
        invalidate_data(state, "bulk remove undo error")
        state[ERROR_KEY] = "Undo failed. Nothing was changed. Please retry."
        return
    cached = state.get("scoring_backlog_snapshot")
    # Restoring New drops the sidebar's unscored count for a full recount. When Undo restores the
    # whole batch and the count is still the one this batch set, the count before it is exact.
    exact = (not undo.changed_since and cached is not None and result.get("backlog_before") is not None
             and cached["status"] is result.get("backlog_after"))
    apply_status_change(state, undo.change, "new")
    if exact and "scoring_backlog_snapshot" not in state:
        cached["status"] = result["backlog_before"]
        state["scoring_backlog_snapshot"] = cached
    result["undone"] = undo


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" + ("" if count == 1 else "s")


def result_message(result) -> tuple[str, str]:
    """(kind, text) for the last batch."""
    batch, undo = result["batch"], result.get("undone")
    if undo is not None:
        text = f"{_plural(len(undo.restored), 'job')} restored."
        if undo.changed_since:
            text += f" {_plural(len(undo.changed_since), 'job')} left as is: changed again after removing."
        return "info", text
    text = f"{_plural(len(batch.removed), 'job')} removed."
    if batch.skipped_applied:
        text += f" {len(batch.skipped_applied)} skipped: marked Applied."
    if batch.already_removed:
        text += f" {len(batch.already_removed)} already removed."
    if batch.not_found:
        text += f" {len(batch.not_found)} not found."
    return "success", text


def _render_result(state) -> None:
    if state.get(ERROR_KEY):
        st.error(state[ERROR_KEY])
    result = state.get(RESULT_KEY)
    if not result:
        return
    kind, text = result_message(result)
    message, undo = st.columns([5, 1], vertical_alignment="center")
    with message:
        (st.success if kind == "success" else st.info)(text)
    with undo:
        if result.get("undone") is None and result["batch"].removed:
            st.button("Undo", key="bulk-remove-undo", on_click=undo_last, width="stretch")


def _render_bar(state, visible_keys) -> None:
    count = len(ticked_keys(state, visible_keys))
    st.markdown(_STICKY_CSS, unsafe_allow_html=True)
    with st.container(key=BAR_KEY):
        st.button(f"Mark as Removed ({count})", key="bulk-remove-button", disabled=count == 0,
                  on_click=remove_ticked, args=(tuple(visible_keys),))


@st.fragment
def _job_list(items, history, render_card) -> None:
    state = st.session_state
    full_run, tick_run = state.pop(_FULL_RUN, False), state.pop(_TICK_RUN, False)
    if not full_run and not tick_run:
        # A card action other than a tick (or a bulk save): keep its full-page rerun.
        st.rerun()
    visible_keys = [job["record_key"] for job in items]
    _render_result(state)
    if items:
        _render_bar(state, visible_keys)
    for job in items:
        render_card(job, history.get(job["record_key"]), select=render_tick)


def render_job_list(state, items, history, render_card, view) -> None:
    """Draw the page's cards with ticks, the bulk Remove bar and the last batch's Undo."""
    sync_view(state, view)
    state[_FULL_RUN] = True
    _job_list(items, history, render_card)
