"""The "Nice to have" skills each job on the page mentions: shown on its card, and the order of equal scores."""
from __future__ import annotations

from src.ats_search import settings
from src.ats_search.filters import mentioned

FIELD = "nice_to_have"


def attach(jobs) -> None:
    entries = settings.load().list("nice_to_have")
    for job in jobs:
        job.pop(FIELD, None)
        if entries and (found := mentioned(job.get("description"), entries)):
            job[FIELD] = found


def card_line(job) -> str:
    return f"Nice to have: {', '.join(job[FIELD])}" if job.get(FIELD) else ""
