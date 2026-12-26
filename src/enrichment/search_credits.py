"""The application's own count of the search credits it used, per calendar month.

A request is counted before it is sent, so none is ever missing from the count. The count holds
numbers only, in a small file beside the database.

The search for job descriptions leaves the last ``RESERVED_FOR_BOARDS`` Tavily credits of the month
to the job board search (user decision, December 25, 2026).
"""
from __future__ import annotations

from datetime import datetime
import json
import os
from pathlib import Path
import tempfile

COUNTER = "search_credits.json"
MONTHLY_ENV = "TAVILY_MONTHLY_CREDITS"
MONTHLY = 1000                      # Tavily's free plan
RESERVED_FOR_BOARDS = 100
BOARDS, DESCRIPTIONS = "boards", "descriptions"


def _path() -> Path:
    from src import database
    return Path(database.DATABASE_PATH).parent / COUNTER


def _month() -> str:
    return datetime.now().astimezone().strftime("%Y-%m")


def _saved() -> dict:
    try:
        saved = json.loads(_path().read_text(encoding="utf-8"))
        return {str(month): {str(name): int(count) for name, count in counts.items()}
                for month, counts in saved.items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def monthly_limit() -> int:
    try:
        return max(int(os.environ.get(MONTHLY_ENV, "").strip()), 0)
    except ValueError:
        return MONTHLY


def used(provider: str, purpose: str | None = None) -> int:
    """This month's requests to one provider, for one purpose or for both."""
    counts = _saved().get(_month(), {})
    return sum(counts.get(f"{provider}_{name}", 0) for name in ((purpose,) if purpose else (BOARDS, DESCRIPTIONS)))


def available(provider: str, purpose: str) -> bool:
    """Only Tavily has a monthly limit here; Serper itself says when its credits are gone."""
    if provider != "tavily":
        return True
    kept = RESERVED_FOR_BOARDS if purpose == DESCRIPTIONS else 0
    return used("tavily") < monthly_limit() - kept


def count(provider: str, purpose: str, credits: int = 1) -> None:
    saved, name = _saved(), f"{provider}_{purpose}"
    month = saved.setdefault(_month(), {})
    month[name] = month.get(name, 0) + credits
    target = _path()
    target.parent.mkdir(parents=True, exist_ok=True)       # as the database itself does
    with tempfile.NamedTemporaryFile("w", dir=target.parent, delete=False, encoding="utf-8") as file:
        json.dump(saved, file)
    os.replace(file.name, target)
