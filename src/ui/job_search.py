"""Search on the Jobs page: company and title words, over the jobs already loaded."""
from __future__ import annotations

from collections import Counter
from html import unescape
import unicodedata

from src.ui.job_copies import STATUS_LABELS, hide_far_jobs, with_copies
from src.ui.job_visibility import (REVIEW_BUCKET_LOW_FIT, REVIEW_BUCKET_NEEDS_REVIEW, REVIEW_BUCKET_RECOMMENDED,
                                   classify_job_review_bucket)

BUCKETS = {REVIEW_BUCKET_LOW_FIT: "Low fit", REVIEW_BUCKET_NEEDS_REVIEW: "Needs review",
           REVIEW_BUCKET_RECOMMENDED: "Recommended"}

FAR = "hidden as far from home"


def _plain(text) -> str:
    """Lower case, without accents or HTML entities."""
    letters = unicodedata.normalize("NFKD", unescape(str(text or "")))
    return "".join(letter for letter in letters if not unicodedata.combining(letter)).casefold()


def search_jobs(jobs, typed):
    """Jobs with every typed word in the company or title of one of their copies."""
    words = _plain(typed).split()
    if not words:
        return jobs
    return [job for job in jobs if any(
        all(word in text for word in words)
        for text in (_plain(f"{copy.get('title') or ''} {copy.get('company_name') or ''}") for copy in with_copies(job)))]


def _place(label, job, evaluation) -> str:
    if label == "Status":
        from src.closed_jobs import is_closed
        return "in " + (STATUS_LABELS.get(job.get("application_status")) or ("Closed" if is_closed(job) else "New"))
    if label == "Review view":
        bucket = job.get("job_review_bucket") or classify_job_review_bucket(
            job, **(dict(actionability_config=evaluation[0], now=evaluation[1]) if evaluation else {}))
        return "in " + BUCKETS.get(bucket, "another Review view")
    return f"hidden by {label}"


def hidden_note(steps, waiting=(), archived=(), evaluation=None, show_far=True) -> str:
    """How many matches each filter hides, and where they are.

    ``steps``: (filter name, the matches it left), in the order the filters are applied.
    A match counts once, at the first filter that hides it. Far from home comes before every
    filter, so all the matches behind that switch are counted together.
    """
    steps = [(label, *hide_far_jobs(jobs, show_far)) for label, jobs in steps]
    waiting, waiting_far = hide_far_jobs(waiting, show_far)
    archived, archived_far = hide_far_jobs(archived, show_far)
    hidden = Counter({FAR: len(steps[0][2])})
    steps = [(label, shown) for label, shown, _ in steps]
    for (_, before), (label, after) in zip(steps, steps[1:]):
        kept = {job["record_key"] for job in after}
        hidden.update(_place(label, job, evaluation) for job in before if job["record_key"] not in kept)
    hidden.update({"in Waiting for description": len(waiting), "in its Archived list": len(archived),
                   f"{FAR} in Waiting for description": len(waiting_far), f"{FAR} in its Archived list": len(archived_far)})
    return ", ".join(f"{count} more {where}" for where, count in hidden.items() if count)
