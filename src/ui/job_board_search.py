"""The screen of the job board search: the checkbox, the four boxes, its own button and "Filtered out"."""
from __future__ import annotations

import sys

from src.ats_search import filters, settings, store
from src.ats_search.boards import LEFT_OUT, SITES

FLAG = "--skip-ats-search"
CHECKBOX = "Search job boards in this run"
BUTTON = "Search job boards now"
LABELS = {"roles": "Roles", "must_have": "Must have (any one)", "nice_to_have": "Nice to have",
          "skip_if_required": "Skip if required"}
HELP = {"roles": "Job titles to search for. Levels such as Senior, Sr. or II do not matter unless you type one.",
        "must_have": "A job stays when its full description mentions at least one of these.",
        "nice_to_have": "Never removes a job. With the same score, jobs that mention more of these come first.",
        "skip_if_required": "Removes a job only when its description clearly requires one of these. "
                            "Preferred, optional or one of several choices stays."}
PAGE_SIZE = 25


def skipped_by_flag() -> bool:
    return FLAG in sys.argv[1:]


def _key(name) -> str:
    return f"ats-search-{name}"


def _save(st, name) -> None:
    settings.save(**{name: st.session_state[_key(name)]})
    if name == "nice_to_have":                      # only the order and the cards change
        st.session_state["jobs_snapshot_version"] = st.session_state.get("jobs_snapshot_version", 0) + 1


def _remembered(st, name) -> None:
    if _key(name) not in st.session_state:
        st.session_state[_key(name)] = getattr(settings.load(), name)


def checkbox(st) -> bool:
    """Whether the daily run searches the job boards. Remembered between runs."""
    if skipped_by_flag():
        st.sidebar.caption(f"Job board search is off: the app was started with {FLAG}.")
        return False
    _remembered(st, "enabled")
    return st.sidebar.checkbox(CHECKBOX, key=_key("enabled"), on_change=_save, args=(st, "enabled"),
                               help="After the email alerts and descriptions, right before scoring. Off uses no credits for it.")


def render_search(st) -> bool:
    """The four boxes. Returns whether the button was clicked."""
    st.caption("One entry per line, or separated by commas. Upper and lower case, extra spaces and repeats do not matter.")
    columns = st.columns(2)
    for index, name in enumerate(settings.BOXES):
        _remembered(st, name)
        columns[index % 2].text_area(LABELS[name], key=_key(name), help=HELP[name], on_change=_save, args=(st, name))
    empty = not settings.entries(st.session_state[_key("roles")])
    clicked = st.button(BUTTON, type="primary", disabled=empty,
                        help="Runs only this search, also when the checkbox is off, and repeats today's searches.")
    if empty:
        st.info("Type at least one role to search the job boards.")
    st.caption("Searched: " + ", ".join(site.name for site in SITES.values()) + ".")
    st.caption("Not searched: " + "; ".join(f"{name} ({why})" for name, why in LEFT_OUT.items()) + ".")
    return clicked


def render_filtered_out(st, rows, keep) -> None:
    """``keep(posting_key)``: the "Keep this one" click."""
    if not rows:
        st.info("No job was filtered out.")
        return
    counts = {kind: sum(row["reason_kind"] == kind for row in rows) for kind in filters.KINDS}
    present = [kind for kind in (filters.MUST_HAVE, filters.SKIP, filters.LOCATION, filters.CLOSED, filters.UNREAD, filters.ROLE)
               if counts[kind]]
    chosen = st.selectbox("Reason", present, key="filtered-out-reason",
                          format_func=lambda kind: f"{filters.KINDS[kind]} ({counts[kind]})")
    text = settings.normalized(st.text_input("Search", key="filtered-out-search", placeholder="Company or title"))
    shown = [row for row in rows if row["reason_kind"] == chosen and all(
        word in settings.normalized(f"{row['title']} {row['company']}") for word in text.split())]
    pages = max((len(shown) + PAGE_SIZE - 1) // PAGE_SIZE, 1)
    page = 1
    if pages > 1:
        page = min(int(st.number_input("Page", min_value=1, max_value=pages, value=1, key=f"filtered-out-page-{chosen}")), pages)
    st.caption(f"{len(shown)} jobs, page {page} of {pages}")
    for row in shown[(page - 1) * PAGE_SIZE:page * PAGE_SIZE]:
        with st.container(border=True):
            details, actions = st.columns([5, 2])
            details.markdown(f"**{_plain(row['title']) or 'Title not read'}**")
            details.caption(" | ".join(filter(None, (_plain(row["company"]), _plain(row["location"]), SITES[row["site"]].name,
                                                     row["posted"] and f"Posted {row['posted']}"))))
            details.write(_plain(row["reason"]))
            actions.link_button("Open job", row["url"], width="stretch")
            actions.button("Keep this one", key=f"keep-{row['posting_key']}", on_click=keep, args=(row["posting_key"],), width="stretch")


def _plain(text) -> str:
    """Text from a job board, never read as formatting."""
    text = str(text or "")
    for sign in "\\`*_[]<>#$~":
        text = text.replace(sign, "\\" + sign)
    return text


def load_filtered_out() -> list[dict]:
    from src.database import get_connection
    with get_connection() as connection:
        return store.filtered_out(connection)
