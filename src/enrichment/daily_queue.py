"""Ordering and restart hints for daily enrichment. Neither grants eligibility."""
from collections import defaultdict, deque
import hashlib
import os
from pathlib import Path
import re
import tempfile

from src.enrichment.job_identity import _countries
from src.residency_eligibility import INELIGIBLE, _ON_SITE, _REMOTE, job_residency

# Ordinary work: US remote first, then onsite and hybrid in the candidate's own
# home area (equal priority), then everything else. The home area comes from the
# active resume (src/candidate_location.py); no place is hardcoded here.
GEOGRAPHY_LABELS = ("remote_us", "onsite_local", "hybrid_local", "other")
_GEOGRAPHY_RANK = {
    "remote_us": 0,
    "onsite_local": 1,
    "hybrid_local": 1,
    "other": 2,
}


def geographic_priority(job, residency, home=None):
    """Classify advertised work location for scheduling and reporting.

    ``home`` is the candidate's HomeArea, or None for no local preference.
    """
    location = str(job.get("location") or "").strip()
    if not location or job.get("residency_status") == INELIGIBLE:
        return "other"
    remote = _REMOTE.search(location)
    office_modes = _ON_SITE.findall(location)
    if not (remote or office_modes) or job_residency(job, residency).status == INELIGIBLE:
        return "other"
    if remote and re.search(r"\b(?:no|not|non)[\s‐‑–—-]+(?:fully\s+)?$", location[:remote.start()], re.I):
        return "other"
    if remote and not office_modes and _countries(location) == {"US"}:
        return "remote_us"
    if home is not None and len(office_modes) == 1 and not remote and not re.search(r"[;/|]", location):
        place = _ON_SITE.sub("", location).strip(" ,()-")
        if home.contains(place):
            return "hybrid_local" if office_modes[0].casefold() == "hybrid" else "onsite_local"
    return "other"


def search_age(job):
    return job["daily_paid_search_since"], str(job["record_key"])


def interleave(ordered):
    """Oldest due searches first, then ordinary geography/tier lanes. Rotate within each."""
    queues = defaultdict(lambda: defaultdict(deque))
    due = []
    for job in ordered:
        if "daily_paid_search_since" in job:
            due.append(job)
            continue
        lane = _GEOGRAPHY_RANK[job["geographic_priority"]], job.get("daily_queue_tier", 5)
        queues[lane][str(job.get("source") or "unknown").casefold()].append(job)
    for job in sorted(due, key=search_age):
        queues[(-1, 0)][str(job.get("source") or "unknown").casefold()].append(job)
    for lane in sorted(queues):
        turns = deque(queues[lane].values())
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
