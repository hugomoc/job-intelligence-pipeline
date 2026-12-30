"""Views over the copies of one job: list placement, sources, waiting jobs and repeats."""

from __future__ import annotations

from datetime import datetime, timezone

from src.closed_jobs import is_closed, not_checked
from src.ui.date_filters import matches_date_range, pacific_date

STATUS_LABELS = {"applied": "Applied", "removed": "Removed"}
REASON_LABELS = {"url": "Same link", "jd": "Same description", "title": "Same title words",
                 "page": "Same page on the company's site"}
_OLDEST = datetime.min.replace(tzinfo=timezone.utc)


def latest_alert(job) -> datetime:
    value = job.get("job_latest_alert_at") or job.get("sent_at") or job.get("discovered_at")
    if not isinstance(value, datetime):
        return _OLDEST
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def split_jobs(jobs):
    """(main list, waiting for a description, archived). Only a full description is enough."""
    main = [job for job in jobs if job.get("description_state") == "FULL_JD"]
    others = sorted((job for job in jobs if job.get("description_state") != "FULL_JD"), key=latest_alert, reverse=True)
    return (main, [job for job in others if not job.get("job_archived")],
            [job for job in others if job.get("job_archived")])


def matches_status(job, selected) -> bool:
    """The Status filter. A closed job that is still New is listed under Closed only."""
    status = job.get("application_status", "new")
    if selected == "All":
        return True
    if selected == "Closed":
        return is_closed(job)
    return status == selected.casefold() and not (status == "new" and is_closed(job))


def hide_far_jobs(jobs, show):
    """(shown, hidden). The user will not move there (decisions, December 28 and 30, 2026): open New jobs
    that are hybrid or on-site far from the resume's home wait behind a switch. Applied, Removed and Closed stay."""
    far = [] if show else [job for job in jobs if job.get("far_from_home") and matches_status(job, "New")]
    if not far:
        return jobs, []
    hidden = set(map(id, far))
    return [job for job in jobs if id(job) not in hidden], far


def far_note(count) -> str:
    return f"{count} job{'' if count == 1 else 's'} far from home {'is' if count == 1 else 'are'} hidden"


def closed_note(job) -> str | None:
    """Closed, Possibly closed or Not checked, from the pages opened for this job."""
    if job.get("job_closed"):
        return f"{job.get('job_closed_note') or 'Closed'} ({pacific_date(job['job_closed_at'])})"
    if job.get("job_possibly_closed"):
        return "Possibly closed"
    return "Not checked: its links are protected and are never opened automatically" if not_checked(job) else None


def with_copies(job):
    return [job, *job.get("job_copies", ())]


def job_sources(job) -> list[str]:
    return sorted({str(copy.get("source") or "unknown") for copy in with_copies(job)})


def any_copy_in_range(job, start, end) -> bool:
    return any(matches_date_range(copy, start, end) for copy in with_copies(job))


def applied_note(job) -> str | None:
    """Always say that I applied, whatever the latest action is."""
    if not job.get("job_applied_at"):
        return None
    return f"You applied on {pacific_date(job['job_applied_at'])} via {job.get('job_applied_source') or 'another source'}"


LINK_WARNING = "Link may open a different job"


def render_copies(st, job) -> None:
    """Every other source of the job, each with its own stored link."""
    from src.ui.job_links import select_job_open_target

    copies = sorted(job.get("job_copies", ()), key=lambda copy: latest_alert({"sent_at": copy.get("sent_at")}), reverse=True)
    if not copies:
        return
    with st.expander(f"Other copies of this job ({len(copies)})"):
        for copy in copies:
            target = select_job_open_target(copy)
            text = " · ".join(str(value) for value in (
                copy.get("source"), copy.get("company_name"), copy.get("title"), copy.get("location"),
                pacific_date(copy.get("sent_at")), LINK_WARNING if copy.get("link_unproven") else None,
                "Closed on this site" if copy.get("copy_closed") else
                "Possibly closed" if copy.get("copy_possibly_closed") else None) if value)
            details, link = st.columns([5, 1])
            details.caption(text)
            if target.url:
                link.link_button(target.label, target.url)
            else:
                link.caption(target.label)


def render_waiting(st, waiting, archived, render_job, page_sizes, paginate, earlier_roles, relevant,
                   show_far=False) -> None:
    """Jobs without a full description, newest alert first. Low-fit jobs stay out, as in the Jobs tab."""
    st.caption("These jobs have no complete description yet. A job you never acted on is archived once its latest "
               "alert is more than 45 days old: it is no longer searched, and a new alert brings it back.")
    columns = st.columns([1.2, 1.2, 1, 1, 3])
    view = columns[0].selectbox("Show", ["Waiting", "Archived"], key="waiting-view")
    status = columns[1].selectbox("Status", ["New", "Applied", "Removed", "Closed", "All"], key="waiting-status")
    size = columns[2].selectbox("Jobs per page", list(page_sizes), key="waiting-page-size")
    low_fit = columns[4].checkbox("Include low fit", key="waiting-low-fit")
    jobs = archived if view == "Archived" else waiting
    jobs = [job for job in jobs if matches_status(job, status)]
    found = len(jobs)
    if not low_fit:
        jobs = relevant(jobs)       # only the list being shown: this runs on every click
    low = found - len(jobs)
    jobs, far = hide_far_jobs(jobs, show_far)
    total = max(1, -(-len(jobs) // int(size)))
    if st.session_state.get("waiting-page", 1) > total:
        st.session_state["waiting-page"] = total
    page = columns[3].number_input("Page", min_value=1, max_value=total, step=1, key="waiting-page")
    shown = paginate(jobs, int(page), int(size))
    hidden = f" {low} low-fit jobs hidden." if low else ""
    if far:
        hidden += f" {far_note(len(far))}; the switch is in the Jobs tab."
    st.caption(f"{len(jobs)} jobs. Page {int(page)} of {total}.{hidden}")
    if not jobs:
        st.info("No jobs here.")
    history = earlier_roles(shown.items)
    for job in shown.items:
        render_job(job, history.get(job["record_key"]))


def match_text(copy) -> str:
    """Why this copy counts as the same job, in plain words."""
    reason = copy.get("match_reason")
    if not reason:
        return "First copy of this job"
    parts = [REASON_LABELS[reason], copy.get("detail") or ""]
    if copy.get("matched_record_key"):
        parts.append(f"matched with {copy.get('matched_source')}: {copy.get('matched_title')} "
                     f"({copy.get('matched_company')})")
    if copy.get("matched_at"):
        parts.append(f"on {pacific_date(copy['matched_at'])}")
    return " · ".join(part for part in parts if part)


def filter_repeats(jobs, reason, text):
    needle = text.strip().casefold()
    code = next((code for code, label in REASON_LABELS.items() if label == reason), None)
    return [job for job in jobs
            if (code is None or code in job["reasons"])
            and (not needle or any(needle in f"{copy['title']} {copy['company_name']}".casefold() for copy in job["copies"]))]


def render_repeats(st, jobs, pairs, rows_by_key, unproven, separate, remove_pair) -> None:
    from src.ui.job_links import select_job_open_target

    st.caption("Every job stored more than once, and why each copy matched. Separating a copy is permanent. "
               "Copies with the same link share one posting and cannot be separated here.")
    if unproven:
        st.caption("Matched only by company, title, place and date, because their link may open a different job: "
                   + ", ".join(f"{source} {count}" for source, count in unproven.items()))
    if pairs:
        with st.expander(f"Company names confirmed as the same ({len(pairs)})"):
            for pair in pairs:
                text, action = st.columns([5, 1])
                text.caption(f"{pair['company_a']} = {pair['company_b']} · confirmed by the description of "
                             f"{pair['title_a']} ({round(100 * (pair['similarity'] or 0))}% the same)")
                action.button("Remove pair", key=f"remove-pair-{pair['company_a']}|{pair['company_b']}",
                              on_click=remove_pair, args=(pair["company_a"], pair["company_b"]))
    columns = st.columns([1.3, 3, 1])
    reason = columns[0].selectbox("Reason", ["All", *REASON_LABELS.values()], key="repeats-reason")
    text = columns[1].text_input("Title or company", key="repeats-search")
    found = filter_repeats(jobs, reason, text)
    total = max(1, -(-len(found) // 20))
    if st.session_state.get("repeats-page", 1) > total:
        st.session_state["repeats-page"] = total
    page = columns[2].number_input("Page", min_value=1, max_value=total, step=1, key="repeats-page")
    st.caption(f"{len(found)} jobs with copies. Page {int(page)} of {total}.")
    for job in found[(int(page) - 1) * 20:int(page) * 20]:
        first = job["copies"][0]
        with st.expander(f"{first['title']} — {first['company_name']} ({len(job['copies'])} copies)"):
            for copy in job["copies"]:
                details, link, action = st.columns([6, 1.2, 1.2])
                status = STATUS_LABELS.get(copy["status"])
                details.write(" · ".join(str(value) for value in (
                    copy["source"], copy["title"], copy["company_name"], copy["location"], pacific_date(copy["alert_at"]),
                    f"{status} {pacific_date(copy['action_at'])}" if status else None) if value))
                details.caption(match_text(copy) + (f" · {LINK_WARNING}" if copy.get("link_unproven") else ""))
                row = rows_by_key.get(copy["record_key"])
                target = select_job_open_target(row) if row else None
                if target and target.url:
                    link.link_button(target.label, target.url)
                if copy["match_reason"] != "url" and job["postings"] > 1:
                    action.button("Separate", key=f"separate-{copy['record_key']}", on_click=separate,
                                  args=(copy["record_key"],), help="Permanently keep this copy as a different job.")
