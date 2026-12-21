"""Ordering and restart hints for daily enrichment. Neither grants eligibility."""
from collections import defaultdict, deque
import hashlib
import os
from pathlib import Path
import re
import tempfile

from src.enrichment.job_identity import _countries, _city_state
from src.residency_eligibility import INELIGIBLE, _ON_SITE, _REMOTE, job_residency

_GEOGRAPHY_RANK = {
    "remote_us": 0,
    "onsite_san_diego": 1,
    "hybrid_san_diego": 1,
    "other": 2,
}
_METRO = frozenset((
    "san diego", "san diego county", "la jolla", "carlsbad", "chula vista",
    "coronado", "del mar", "el cajon", "encinitas", "escondido", "imperial beach",
    "la mesa", "lemon grove", "national city", "oceanside", "poway", "san marcos",
    "santee", "solana beach", "vista",
))


def geographic_priority(job, residency):
    """Classify advertised work location for scheduling and reporting."""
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
    if len(office_modes) == 1 and not remote and not re.search(r"[;/|]", location):
        place = _ON_SITE.sub("", location).strip(" ,()-")
        city = _city_state(place)
        if (city and city[1] == "CA" and city[0] in _METRO) or place.casefold() in {
                "san diego", "san diego county", "san diego metropolitan area",
                "san diego metro area", "greater san diego area", "la jolla"}:
            return "hybrid_san_diego" if office_modes[0].casefold() == "hybrid" else "onsite_san_diego"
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


def token(group):
    return hashlib.sha256(str(group).encode()).hexdigest()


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
