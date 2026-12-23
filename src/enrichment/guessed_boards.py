"""Guessed job-board addresses that answered 404, remembered for 14 days across runs.

A guess is a board tried only because the company might use it. Only a direct 404 is kept:
a 429, 403, 5xx, timeout, redirect or empty list says nothing about whether the board exists.
A board that the employer published, or whose platform is known, never consults this memory.

One JSON line per answer, in a file beside the daily queue's cursor (so each database has
its own). The file is only a saving of requests: when it cannot be read or written, the
boards are simply asked again.
"""
from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

REMEMBERED_FOR = timedelta(days=14)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def default_path() -> Path:
    from src.enrichment.daily_queue import checkpoint_path
    return checkpoint_path().with_suffix(".guessed-boards")


def _address(url) -> str:
    """Host and path: a board's address without the words of one search."""
    parts = urlsplit(str(url))
    return ((parts.hostname or "").rstrip(".") + parts.path.rstrip("/")).casefold()


class GuessedBoards:
    def __init__(self, path: Path | None = None):
        self.path = path or default_path()
        self.platform: str | None = None                # set while a guess is being asked
        self.missing: dict[tuple[str, str], datetime] = {}
        self._tidy = True                               # rewrite once, without old or damaged lines
        try:
            lines = self.path.read_bytes().splitlines()
        except OSError:
            lines = []
        for line in lines:
            try:
                row = json.loads(line)
                at = datetime.fromisoformat(row["at"])
                if at <= _now():
                    self.missing[(row["platform"], row["board"])] = at
            except (ValueError, KeyError, TypeError):
                continue

    @contextmanager
    def guessing(self, platform: str):
        self.platform = platform
        try:
            yield
        finally:
            self.platform = None

    def not_found(self, platform: str, url) -> bool:
        at = self.missing.get((platform, _address(url)))
        return at is not None and _now() - at < REMEMBERED_FOR

    def remember(self, platform: str, url) -> None:
        now = _now()
        self.missing[(platform, _address(url))] = now
        try:
            if self._tidy:
                self._rewrite(now)
                self._tidy = False
                return
            with self.path.open("a", encoding="utf-8") as file:
                file.write(self._line(platform, _address(url), now))
        except OSError:
            pass

    @staticmethod
    def _line(platform, board, at) -> str:
        return json.dumps(dict(platform=platform, board=board, at=at.isoformat(timespec="seconds"))) + "\n"

    def _rewrite(self, now) -> None:
        self.missing = {key: at for key, at in self.missing.items() if now - at < REMEMBERED_FOR}
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.NamedTemporaryFile("w", dir=self.path.parent, delete=False, encoding="utf-8") as file:
            file.writelines(self._line(*key, at) for key, at in self.missing.items())
        os.replace(file.name, self.path)


def guessed_boards_of(client) -> GuessedBoards | None:
    memory = getattr(client, "guessed_boards", None)
    return memory if isinstance(memory, GuessedBoards) else None
