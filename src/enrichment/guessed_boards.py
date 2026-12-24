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


def established_boards(job: dict) -> set[tuple[str, str]]:
    """Board addresses (platform, tenant) that are not a guess for this job: published by the
    employer's page, in the ownership registry, its verified link or its own alert link.

    A posting found earlier on a guessed board does not make that board established.
    """
    from src.employer_ownership_registry import CONTRADICTED
    from src.verified_posting_identity import recruitment_scope
    proof = job.get("employer_careers_provenance") or {}
    links = [job.get("official_job_url"), proof.get("careers_url"), proof.get("published_destination"),
             None if job.get("link_unproven") else job.get("apply_url")]
    boards = {recruitment_scope(str(link)) for link in links if link}
    boards |= {(lead.get("provider"), str(lead.get("tenant") or "").casefold())
               for lead in job.get("untrusted_ats_leads") or ()}
    boards |= {(entry.get("scope_provider"), str(entry.get("scope_id") or "").casefold())
               for entry in (job.get("employer_registry_snapshot") or {}).get("entries", ())
               if entry.get("validity_state") != CONTRADICTED}
    return {(platform, tenant) for platform, tenant in boards
            if platform and tenant and platform not in ("host", "shared_platform")}


def is_guessed_board(job: dict, url, platform: str) -> bool:
    """A posting address on a board that only a guess from the company name led to.
    Workday is only asked at an address that is already known, so it is never a guess."""
    from src.verified_posting_identity import recruitment_scope
    return platform != "workday" and recruitment_scope(str(url)) not in established_boards(job)


def alert_own_description(job: dict) -> str | None:
    """The alert's own description: the text the alert came with, or the text later read from
    the alert's own link. Not a description taken from another page or pasted by hand."""
    if job.get("manual_description_active"):
        return None
    text = job.get("description") or job.get("raw_description") or None
    if not job.get("description_updated_at"):
        return text
    read_from, own = job.get("resolved_candidate_url"), job.get("apply_url")
    return text if read_from and own and _address(read_from) == _address(own) else None


def guessed_listing_rejected(job: dict, candidate) -> str:
    """Why a guessed board's listing is dropped before it is opened ('' to keep it).

    Only what the listing itself shows: a title with other main words, or a location that
    conflicts. When the alert has its own full description, the listing is kept so the
    posting's text can still be compared.
    """
    from src.description_quality import MINIMUM_FULL_DESCRIPTION_WORDS
    from src.enrichment.job_identity import location_compatibility, same_title_main_words
    if len(str(alert_own_description(job) or "").split()) >= MINIMUM_FULL_DESCRIPTION_WORDS:
        return ""
    if candidate.title and not same_title_main_words(job.get("title"), candidate.title,
                                                     (job.get("location"), candidate.location)):
        return "title main words differ"
    # The listing's location is a hint, used here only to drop a clear conflict.
    if candidate.location and location_compatibility(
            job.get("location"), candidate.location, "jobposting_json_ld")[0] == "mismatch":
        return "location conflicts"
    return ""
