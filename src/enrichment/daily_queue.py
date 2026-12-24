"""Ordering and restart hints for daily enrichment. Neither grants eligibility."""
from collections import defaultdict, deque
import hashlib
import os
from pathlib import Path
import re
import tempfile

from src import work_location
from src.work_location import GROUP_ORDER, GROUPS, Candidate

# Ordinary work follows the order of the Jobs page (user decision, December 23, 2026): the
# location group, then the highest AI score, then the newest. The home area and the country
# come from the active resume (src/candidate_location.py); no place is hardcoded here.
GEOGRAPHY_LABELS = GROUPS


def location_group(members, candidate):
    """The location group of one job, read from all its copies. For scheduling and reporting."""
    return work_location.classify(
        [work_location.evidence(job, candidate.residency) for job in members], candidate).group


def geographic_priority(job, residency, home=None):
    """The location group of one record alone. ``home``: the HomeArea, or None for no address."""
    return location_group([job], Candidate.of(residency, home))


def search_age(job):
    return job["daily_paid_search_since"], str(job["record_key"])


def newest_first(job):
    first = job.get("daily_queue_first_discovered_at")
    return -first.timestamp() if first is not None else float("inf")


def location_order(job):
    """The location group, the highest AI score, then the newest."""
    score = job.get("daily_queue_ai_score")
    return GROUP_ORDER[job["geographic_priority"]], score is None, -(score or 0), newest_first(job)


def interleave(ordered):
    """Oldest due paid searches first, then ordinary work in location order.

    Sources take turns among due searches. Ordinary jobs that tie on group, score and
    discovery time keep the tier order and the source turns.
    """
    due = sorted((job for job in ordered if "daily_paid_search_since" in job), key=search_age)
    yield from _source_turns(due, lambda job: 0)
    ordinary = [job for job in ordered if "daily_paid_search_since" not in job]
    yield from sorted(_source_turns(ordinary, lambda job: (
        GROUP_ORDER[job["geographic_priority"]], job.get("daily_queue_tier", 5))), key=location_order)


def _source_turns(jobs, lane):
    queues = defaultdict(lambda: defaultdict(deque))
    for job in jobs:
        queues[lane(job)][str(job.get("source") or "unknown").casefold()].append(job)
    for key in sorted(queues):
        turns = deque(queues[key].values())
        while turns:
            queue = turns.popleft()
            for _ in range(min(3, len(queue))):
                yield queue.popleft()
            if queue:
                turns.append(queue)


def token(group, home=None):
    """Restart token. Includes the home area so a changed resume location
    reorders the queue immediately instead of resuming the previous order."""
    value = str(group) if home is None else f"{group}|{home.key}"
    return hashlib.sha256(value.encode()).hexdigest()


def checkpoint_path():
    from src.database import DATABASE_PATH, DEFAULT_DATABASE_PATH
    if DATABASE_PATH == DEFAULT_DATABASE_PATH:
        return Path.home() / ".local/state/job-intelligence/daily-enrichment.cursor"
    return Path(DATABASE_PATH).with_suffix(".daily-enrichment.cursor")


class Continuation:
    """Local single-runner FIFO of unvisited groups. Never store job payloads.

    An atomic header holds the scheduled order. Append one receipt per dispatched
    outcome. A torn receipt can only move a still-eligible job forward on restart.
    """
    def __init__(self, path):
        self.path = path
        self.warning = False
        self.file = None

    def remaining(self):
        try:
            with self.path.open("rb") as file:
                header = file.readline()
                if not header.endswith(b"\n"):
                    raise ValueError
                keys = header.decode("ascii").split()
                if any(not re.fullmatch("[0-9a-f]{64}", k) for k in keys):
                    raise ValueError
                index = 0
                for line in file:
                    if line != b"+\n" or index >= len(keys):
                        self.warning = True
                        break
                    index += 1
                return keys[index:]
        except FileNotFoundError:
            return []
        except (ValueError, OSError):
            self.warning = True
            return []

    def start(self, jobs):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as tmp:
                try:
                    tmp.write((" ".join(j["queue_token"] for j in jobs) + "\n").encode())
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    os.replace(tmp.name, self.path)
                finally:
                    Path(tmp.name).unlink(missing_ok=True)
            self.file = self.path.open("ab", buffering=0)
        except OSError:
            self.warning = True

    def advance(self):
        if self.file is not None:
            try:
                self.file.write(b"+\n")
                os.fsync(self.file.fileno())
            except OSError:
                self.warning = True
                self.close()

    def close(self):
        if self.file is not None:
            try:
                self.file.close()
            except OSError:
                self.warning = True
            self.file = None
