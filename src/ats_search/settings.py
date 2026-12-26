"""The four boxes and the checkbox, remembered between runs in a small file beside the database.

What was typed is kept as typed. Comparisons use ``normalized``: case, extra spaces and repeats
never matter.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import json
import os
from pathlib import Path
import re
import tempfile
import unicodedata

BOXES = ("roles", "must_have", "nice_to_have", "skip_if_required")
FIRST_SEARCH_DAYS = 30


def normalized(text) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(text or "")).casefold().split())


def entries(text) -> tuple[str, ...]:
    """The entries of one box as typed, one per line or separated by commas, without repeats."""
    found = {}
    for part in re.split(r"[,\n\r]+", str(text or "")):
        if key := normalized(part):
            found.setdefault(key, " ".join(part.split()))
    return tuple(found.values())


@dataclass(frozen=True)
class Settings:
    roles: str = ""
    must_have: str = ""
    nice_to_have: str = ""
    skip_if_required: str = ""
    enabled: bool = True
    filtered_with: str = ""             # the boxes the saved postings were last filtered with

    def list(self, box: str) -> tuple[str, ...]:
        return entries(getattr(self, box))

    def key(self, box: str) -> tuple[str, ...]:
        """What a box means, so that retyping the same entries is not a change."""
        return tuple(sorted(normalized(entry) for entry in self.list(box)))

    @property
    def filter_key(self) -> str:
        return json.dumps([self.key(box) for box in ("roles", "must_have", "skip_if_required")], ensure_ascii=False)

    @property
    def filter_again(self) -> bool:
        """Whether a box changed since the saved postings were filtered. Without roles they stay as they are."""
        return bool(self.list("roles")) and self.filter_key != self.filtered_with


def path() -> Path:
    from src import database
    return Path(database.DATABASE_PATH).with_suffix(".ats-search.json")


def load() -> Settings:
    try:
        saved = json.loads(path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return Settings()
    if not isinstance(saved, dict):
        return Settings()
    boxes = {box: saved[box] for box in BOXES if isinstance(saved.get(box), str)}
    return Settings(**boxes, enabled=saved.get("enabled") is not False,
                    filtered_with=str(saved.get("filtered_with") or ""))


def save(**changes) -> Settings:
    """Change only what is given. The file is replaced whole, so a stopped run never leaves half of it."""
    settings = replace(load(), **changes)
    target = path()
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=target.parent, prefix=target.name, suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            json.dump(asdict(settings), file, ensure_ascii=False, indent=1)
        os.replace(name, target)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return settings


def first_search_days() -> int:
    """How far back the first search of a site or a new role goes (ATS_SEARCH_FIRST_DAYS)."""
    try:
        days = int(os.getenv("ATS_SEARCH_FIRST_DAYS", ""))
    except ValueError:
        return FIRST_SEARCH_DAYS
    return days if days > 0 else FIRST_SEARCH_DAYS
