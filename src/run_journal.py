"""Readable run logs: one file per step, written while the run works (J-07; user approval, December 29, 2026).

Every run folder (``workflow_observability``) holds one numbered file per step, an ``errors`` file and a
short ``00-summary``. Each line has the local time with its time zone, the step and an event ID; a line
about a job also has the job's record key, title and company::

    2026-12-29 16:15:02.123-08:00 | 05-ats | E000042 | job 533e…bc | Data Analyst | RVO Health | …

A line is written with one ``write`` call as soon as the work is done, so a stop, a crash or a killed
process keeps every complete line. At 16 MB a file goes on in ``<name>.part2.log``; nothing is ever cut.
An error is written to its step's file and to ``errors.log`` with the same event ID.

This is reporting only. Nothing here opens a page, asks a provider or changes a decision, a stored status
or a saved row, and nothing here may fail the run: every problem is noted and the run goes on.
Keys, tokens, passwords, email bodies, resume text and private tracking links never reach a file.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import threading
import time
from functools import lru_cache
from urllib.parse import parse_qsl, urlencode, urlsplit
import zipfile

PART_LIMIT = 16 * 1024 * 1024          # each part of a step file, of errors.log and of events.jsonl
LOG_SUFFIX = ".log"
ERRORS = "errors"
SUMMARY = "00-summary"
RUNNING = "running.json"               # while the run works: which process writes this folder
ZIP_PROBLEM = "zip-problem.txt"        # why there is no zip, for the page
SEPARATOR = " | "


@dataclass(frozen=True)
class Step:
    code: str
    title: str
    about: str


# In the order of the run. The proposed order changed in two places (see PROJECT_CONTROL.md, J-07):
# the checks of closed postings run after AI scoring and the missing-requirements check, and the dbt
# refresh, which runs right after scoring saves, is reported in 14-finish as asked.
STEPS = (
    Step(SUMMARY, "Summary", "Results per job, totals, costs and the time of each step."),
    Step("01-emails", "Emails", "Reads each email folder and each email: the jobs in it are added, already "
         "stored or filtered out."),
    Step("02-duplicates", "Duplicates", "Joins copies of one job, and says why."),
    Step("03-selection", "Selection", "Chooses the jobs this run works on, and says why the others are left out."),
    Step("04-company-site", "Company site", "Looks for the posting on the company's own site."),
    Step("05-ats", "Job sites", "Looks for the posting on job sites such as Workday and Greenhouse, guessed "
         "ones included."),
    Step("06-web-search", "Web search", "Paid searches: query, results, links used or rejected, credits."),
    Step("07-alert-link", "Alert link", "Reads the alert's own page (before any copy, decision of December 28)."),
    Step("08-other-copies", "Other copies", "Built In, Dice and other public copies of the job, for the "
         "description only."),
    Step("09-google-listings", "Google job listings", "Asks JSearch (Google job listings) for jobs that are "
         "still without a description."),
    Step("10-job-board-search", "Job board search", "Searches the job boards by role: each site, its dates "
         "and results."),
    Step("11-ai-scoring", "AI scoring", "Screens and scores jobs with AI: each AI call, and each job that is "
         "not scored, with the reason."),
    Step("12-missing-requirements", "Missing requirements", "Asks AI which requirements of a newly scored job "
         "are missing from the resume."),
    Step("13-closed-jobs", "Closed postings", "Checks whether recommended postings are still open."),
    Step("14-finish", "Finish", "The dbt refresh, which runs right after scoring saves, and the final counts."),
)
STEP_CODES = tuple(step.code for step in STEPS)
BY_CODE = {step.code: step for step in STEPS}
ERRORS_STEP = Step(ERRORS, "Errors", "Every error of every step, also written in its own step's file.")

# The steps each command runs; the other step files say that this command does not run them.
COMMAND_STEPS = {
    "daily": STEP_CODES,
    "ingestion": ("01-emails", "14-finish"),
    "enrichment": ("02-duplicates", "03-selection", "04-company-site", "05-ats", "06-web-search", "07-alert-link",
                   "08-other-copies", "09-google-listings", "14-finish"),
    "recent_hidden": ("02-duplicates", "03-selection", "04-company-site", "05-ats", "06-web-search",
                      "07-alert-link", "08-other-copies", "11-ai-scoring", "12-missing-requirements",
                      "13-closed-jobs", "14-finish"),
    "scoring": ("11-ai-scoring", "14-finish"),
    "scoring_drain": ("11-ai-scoring", "14-finish"),
    "enrichment_drain": ("03-selection", "04-company-site", "05-ats", "06-web-search", "07-alert-link",
                         "08-other-copies", "14-finish"),
    "job_boards": ("10-job-board-search", "14-finish"),
    "posting_check": ("03-selection", "04-company-site", "05-ats", "06-web-search", "07-alert-link",
                      "08-other-copies", "13-closed-jobs", "14-finish"),
}
COMMAND_NAMES = {"daily": "Daily run", "ingestion": "Email ingestion", "enrichment": "Description enrichment",
                 "recent_hidden": "Recovery of hidden jobs", "scoring": "AI scoring",
                 "scoring_drain": "Scoring drain", "enrichment_drain": "Description drain",
                 "job_boards": "Job board search", "posting_check": "Posting check"}

# The settings that limit a run (J-07 addition). Only these names are ever written, so a key or a token
# can never be; each value is a number, on/off or a short text that is still cleaned of private values.
SETTINGS = ("maximum jobs", "search limit", "search provider order", "JSearch per run", "JSearch per month",
            "scoring limit", "scoring cap for all unscored", "screening limit", "time limit of the run (seconds)",
            "time limit of one job's lookup (seconds)", "retry wait (days)", "first pause of a site (seconds)",
            "retries of failed lookups", "job board search", "AI scoring model", "AI fallback model",
            "screening model", "missing-requirements model", "scoring prompt version", "screening prompt version",
            "Tavily credits per month")
RUN_INFO = "run-info.json"
FAR_STEPS = (("description recovery", "03-selection"), ("paid search", "03-selection"),
             ("Google job listings (JSearch)", "09-google-listings"), ("AI scoring", "11-ai-scoring"))

# Per-step results of a job.
SUCCEEDED, FAILED, SKIPPED = "succeeded", "failed", "skipped"

# The four results of a job. One never implies another; "not checked" when the run did not look.
NOT_CHECKED = "not checked"
DESCRIPTION_RESULTS = ("complete", "partial", "missing", "deferred", NOT_CHECKED)
SCORED, HAD_SCORE, TITLE_SKIP, NOT_SCORED = ("scored by AI", "already had a score", "SKIP by title, no AI call",
                                             "not scored")
LINK_RESULTS = ("verified", "matched but not verified", "permitted original alert", "protected", "unavailable",
                NOT_CHECKED)
POSTING_RESULTS = ("open", "closed", NOT_CHECKED)
ASSESSMENT_RESULTS = (SCORED, HAD_SCORE, TITLE_SKIP, NOT_SCORED, NOT_CHECKED)

# Why a job is not resolved, in plain words. GUESSED_SKIPPED is never a main reason.
SEARCH_NO_MATCH = "search completed, no matching posting"
SEARCH_REUSED = "earlier search reused"
RETRY_WAIT = "waiting for the next retry"
SEARCH_LIMIT = "search limit used up"
SEARCH_PROVIDER = "search provider unavailable"
SITE_RATE_LIMITED = "known job site rate-limited"
GUESSED_SKIPPED = "guessed job site skipped, recovery went on"
OWNERSHIP = "employer ownership not established"
UNSUPPORTED = "unsupported posting address or identity"
MISMATCH = "title, company or location does not match"
AMBIGUOUS = "several postings matched equally well"
PROTECTED_LINK = "protected application or tracking link"
PAGE_BLOCKED = "page blocked"
CLOSED = "closed or expired posting"
UNREADABLE = "description could not be read from the page"
SAVE_REFUSED = "the save was refused"
UNCLEAR = "unclear"
NEVER_MAIN = frozenset({GUESSED_SKIPPED})

# The counters of section 6, each with its definition.
COUNTERS = {
    "job_observations": "Job observations read from emails: every job a parser read from an email in this run, "
                        "copies and jobs already stored included.",
    "unique_postings": "Unique postings: the distinct jobs among those observations (copies of one job, as the "
                       "Jobs page groups them, count once).",
    "duplicate_records_grouped": "Duplicate records grouped: records this run joined to another copy of the same "
                                 "job (02-duplicates).",
    "descriptions_updated": "Descriptions updated: saved descriptions whose text changed, from any step "
                            "(company site, job sites, search, alert link, copies, Google job listings).",
    "made_complete": "Incomplete descriptions made complete: updated records whose description was incomplete "
                     "before and complete after (each record counts).",
    "newly_recovered_complete": "Newly recovered complete descriptions: jobs, as shown on the Jobs page, that had "
                                "no complete description before this run and have one now; copies count once. "
                                "This is the main recovery number.",
    "newly_verified": "Newly verified application links: jobs whose link became verified in this run "
                      "(copies count once).",
    "newly_matched": "Newly matched application links: jobs whose link became matched but not verified in this run "
                     "(copies count once).",
}

_CURRENT = ContextVar("run_journal_current", default=None)
_STEP = ContextVar("run_journal_step", default=None)
_JOB = ContextVar("run_journal_job", default=None)
_TIMING = ContextVar("run_journal_timing", default=())
_PURPOSE = ContextVar("run_journal_ai_purpose", default=None)


def local_now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def stamp(moment: datetime | None = None) -> str:
    """``2026-12-29 16:15:02.123-08:00``: local time with its offset."""
    moment = (moment or local_now()).astimezone()
    text = moment.isoformat(sep=" ", timespec="milliseconds")
    return text


# --- Private values ---------------------------------------------------------------------------------

_SECRET_NAME = re.compile(r"(?:KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)", re.I)
_URL = re.compile(r"(?i)\b(?:https?|ftp)://[^\s<>\"'|]+")
_EMAIL = re.compile(r"(?i)\b[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}\b")
_AUTH = re.compile(r"(?i)\b(?:bearer|basic)\s+[^\s,;\"']+")
_ASSIGNED = re.compile(
    r"(?i)(\b(?:authorization|api[-_ ]?key|access[-_ ]?token|refresh[-_ ]?token|token|password|passwd|secret|"
    r"credentials?|signature|sig|session[-_ ]?id|auth[-_ ]?token|contact[-_ ]?id|tracking[-_ ]?id)\b[\"']?\s*[:=]\s*)"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;|]+)")
_KEY_SHAPES = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{10,}|rk-[A-Za-z0-9_-]{10,}|AKIA[A-Z0-9]{16}|AIza[0-9A-Za-z_-]{20,}"
                         r"|eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)\b")
# A run of 20 or more letters and digits that mixes both: a token, an ID that may be private, a key.
_OPAQUE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9]{20,}(?![A-Za-z0-9])")
_HASH = re.compile(r"[0-9a-f]{64}")


def _secrets() -> list[str]:
    return [value for name, value in os.environ.items() if len(value) >= 8 and _SECRET_NAME.search(name)]


def _is_opaque(value: str) -> bool:
    # A record key or another sha256 digest is not private; a plain word is not opaque.
    return not _HASH.fullmatch(value) and bool(re.search(r"\d", value)) and bool(re.search(r"[A-Za-z]", value))


def _remove_opaque(text: str) -> tuple[str, int]:
    removed = 0

    def replace(match):
        nonlocal removed
        if _is_opaque(match.group(0)):
            removed += 1
            return "[removed]"
        return match.group(0)
    return _OPAQUE.sub(replace, text), removed


def safe_link(value) -> str:
    """The address of a page, without private parts: no query except posting IDs, no tracking tokens.

    A protected alert or tracking link is never written whole."""
    return _safe_link(str(value or "").strip())


@lru_cache(maxsize=8192)
def _safe_link(text: str) -> str:
    from src.enrichment.retrieval_diagnostics import sanitize_url
    if not text:
        return ""
    try:
        from src.enrichment.retrieval_policy import protected_alert_url
        if protected_alert_url(text):
            host = urlsplit(text).hostname or "unknown site"
            return f"https://{host}/[tracking link removed]"
    except Exception:
        pass
    cleaned = sanitize_url(text)
    if not cleaned or cleaned == "<malformed>":
        return "[malformed link removed]"
    parts = urlsplit(cleaned)
    path, _ = _remove_opaque(parts.path)
    query = urlencode([(key, value) for key, value in parse_qsl(parts.query) if not _is_opaque(value)])
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{parts.hostname}{port}{path}" + (f"?{query}" if query else "")


def scrub(text, secrets=None) -> tuple[str, int]:
    """``text`` without private values, and how many were removed. ``secrets``: the values of the
    environment's key, token and password variables (a journal reads them once, at its start)."""
    message = " ".join(str(text if text is not None else "").split())
    removed = 0
    for secret in (_secrets() if secrets is None else secrets):
        if secret in message:
            removed += message.count(secret)
            message = message.replace(secret, "[secret removed]")

    def link(match):
        nonlocal removed
        original = match.group(0).rstrip(".,;:)")
        tail = match.group(0)[len(original):]
        cleaned = safe_link(original)
        if cleaned != original:
            removed += 1
        return cleaned + tail

    message = _URL.sub(link, message)
    for pattern, replacement in ((_EMAIL, "[email removed]"), (_AUTH, "[authorization removed]"),
                                 (_KEY_SHAPES, "[key removed]")):
        message, count = pattern.subn(replacement, message)
        removed += count
    message, count = _ASSIGNED.subn(r"\1[removed]", message)
    removed += count
    message, count = _remove_opaque(message)
    removed += count
    return message.replace(SEPARATOR, " / "), removed


def _field(value, default="") -> str:
    text = " ".join(str(value if value not in (None, "") else default).split())
    return text.replace(SEPARATOR, " / ").replace("|", "/")


# --- Files ------------------------------------------------------------------------------------------

def part_name(stem: str, number: int, suffix: str = LOG_SUFFIX) -> str:
    return f"{stem}{suffix}" if number == 1 else f"{stem}.part{number}{suffix}"


def parts(directory: Path, stem: str, suffix: str = LOG_SUFFIX) -> list[Path]:
    """Every part of one file, in order."""
    found, number = [], 1
    while (path := Path(directory) / part_name(stem, number, suffix)).exists():
        found.append(path)
        number += 1
    return found


def read_lines(directory: Path, stem: str, suffix: str = LOG_SUFFIX):
    """The complete lines of every part. An unfinished last line (a sudden stop) is left out."""
    for path in parts(directory, stem, suffix):
        with path.open("rb") as file:
            for raw in file:
                if raw.endswith(b"\n"):
                    yield raw[:-1].decode("utf-8", "replace")


class _Stream:
    """One file and its parts; each line is one ``write`` call, so a killed process keeps whole lines."""

    def __init__(self, directory: Path, stem: str, suffix: str = LOG_SUFFIX, limit: int | None = None):
        self.directory, self.stem, self.suffix = directory, stem, suffix
        self.limit = limit or PART_LIMIT
        self.number, self.size, self.fd = 0, 0, None
        self._open_next()

    def _open_next(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
        self.number += 1
        path = self.directory / part_name(self.stem, self.number, self.suffix)
        self.fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        self.size = os.fstat(self.fd).st_size

    def write(self, data: bytes) -> None:
        if self.size and self.size + len(data) > self.limit:
            self._open_next()
        view = memoryview(data)
        while view:
            written = os.write(self.fd, view)
            view = view[written:]
        self.size += len(data)

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


# --- What a run learns about each job ------------------------------------------------------------------

@dataclass
class Reason:
    words: str
    detail: str = ""
    objective: str = "description"        # description, link or assessment

    def text(self) -> str:
        return self.words + (f" ({self.detail})" if self.detail else "")


@dataclass
class JobOutcome:
    record_key: str
    title: str = ""
    company: str = ""
    source: str = ""
    group: str = ""                       # the job as the Jobs page shows it (copies share it)
    posting_key: str = ""                 # its exact posting key, as the scoring queue counts it
    description: str = NOT_CHECKED
    description_from: str = ""
    link: str = NOT_CHECKED
    posting: str = NOT_CHECKED
    assessment: str = NOT_CHECKED
    assessment_detail: str = ""           # "81% REVIEW" for an AI score; the title gap for a SKIP without AI
    reasons: list = field(default_factory=list)
    main: Reason | None = None
    worked: bool = False                  # looked up, scored or checked in this run; not only read from an email
    looked_up: bool = False               # its turn in the description steps (03 to 08) came

    def add_reason(self, reason: Reason) -> None:
        if not any(r.words == reason.words and r.objective == reason.objective and r.detail == reason.detail
                   for r in self.reasons):
            self.reasons.append(reason)


@dataclass
class StepState:
    started: datetime | None = None
    last: datetime | None = None
    seconds: float = 0.0
    lines: int = 0
    jobs_in: dict = field(default_factory=dict)        # record key -> (title, company)
    results: dict = field(default_factory=dict)        # record key -> SUCCEEDED / FAILED / SKIPPED
    notes: list = field(default_factory=list)          # totals of work that is not about one job
    closed: bool = False


@dataclass
class ProviderUse:
    kind: str                     # "search", "listings" or "ai"
    sent: int = 0
    reused: int = 0
    not_sent: int = 0
    credits: float | None = None  # as reported by the provider
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    failed: int = 0
    unit_note: str = ""


def _add(value, amount):
    if amount is None:
        return value
    return amount if value is None else value + amount


class Journal:
    """One run's step files. A problem with a file is noted, never raised."""

    def __init__(self, directory: Path, *, kind: str, run_id: str, started: datetime | None = None):
        self.directory = Path(directory)
        self.kind = kind
        self.run_id = run_id
        self.started = (started or datetime.now(timezone.utc)).astimezone()
        self.monotonic = time.monotonic()
        self.lock = threading.RLock()
        self.seq = 0
        self.streams: dict[str, _Stream] = {}
        self.steps = {code: StepState() for code in (*STEP_CODES, ERRORS)}
        self.jobs: dict[str, JobOutcome] = {}
        self.counters = Counter()
        self.counted = defaultdict(set)
        self.providers: dict[str, ProviderUse] = {}
        self.emails: list[dict] = []
        self.problems: list[str] = []
        self.removed = 0
        self.errors = 0
        self.finished = False
        self.outcome = None
        self.zip_path: Path | None = None
        self.zip_problem: str | None = None
        self.prices = None
        self.secrets = _secrets()                    # read once: they are set before a run starts
        self.description_step: dict[str, str] = {}   # record key -> the step its description came from
        self.last_step: dict[str, str] = {}          # record key -> the last step that wrote about it
        self.observed: set[str] = set()              # record keys read from emails in this run
        self.joined: set[str] = set()                # records whose join is already in 02-duplicates
        self.group_of: dict[str, str] = {}           # record key -> its stored job group, where a queue gave it
        self.far: dict[str, dict] = {name: {} for name, _ in FAR_STEPS}   # far from home: what each step left out
        self.sites: dict[str, Counter] = defaultdict(Counter)            # postings checked, by job site
        self.unrecognized = Counter()                                    # postings on sites not recognized
        self.left_out: dict[str, tuple[str, str]] = {}   # record key -> (why it was not worked on, and of a copy, why
        self.not_reached = ""                            # the job it copies was left out); else this reason
        self.settings: dict[str, object] = {}
        self.code: dict = {}
        try:
            from src.code_version import at_run_start
            self.code = at_run_start()
        except Exception as error:
            self._problem(f"the code version could not be read ({type(error).__name__})")
        self.write_run_info()
        try:
            (self.directory / RUNNING).write_text(json.dumps(dict(
                pid=os.getpid(), run_id=run_id, kind=kind, started=self.started.isoformat())), encoding="utf-8")
            os.chmod(self.directory / RUNNING, 0o600)
        except OSError as error:
            self._problem(f"the running marker could not be written ({error.strerror or error})")

    # Which code and which settings (J-07 addition).
    def setting(self, name: str, value) -> None:
        """One setting that limits the run; a name outside ``SETTINGS`` is never written."""
        if name not in SETTINGS:
            return
        if isinstance(value, bool):
            shown = "on" if value else "off"
        elif isinstance(value, (int, float)) and value is not None:
            shown = value
        elif value is None:
            shown = "none"
        else:
            shown, removed = scrub(str(value)[:120], self.secrets)
            self.removed += removed
        with self.lock:
            if self.settings.get(name) != shown:
                self.settings[name] = shown
                self.write_run_info()

    def write_run_info(self) -> None:
        """run-info.json: the code facts and the settings, for the page and the zip."""
        try:
            data = json.dumps(dict(run_id=self.run_id, kind=self.kind, started=self.started.isoformat(),
                                   code=self.code, settings=self.settings), indent=1)
            target = self.directory / RUN_INFO
            temporary = self.directory / (RUN_INFO + ".partial")
            temporary.write_text(data, encoding="utf-8")
            os.chmod(temporary, 0o600)
            os.replace(temporary, target)
        except Exception as error:
            self._problem(f"{RUN_INFO} could not be written ({type(error).__name__}: {error})")

    def info_lines(self) -> list[str]:
        from src.code_version import lines as code_lines
        found = code_lines(self.code) if self.code else ["Code: unknown."]
        found.append("Settings: " + ("; ".join(f"{name} {value}" for name, value in self.settings.items())
                                     or "none recorded") + ".")
        return found

    # Lines.
    def _problem(self, text: str) -> None:
        if text not in self.problems:
            self.problems.append(text)

    def _stream(self, code: str) -> _Stream:
        stream = self.streams.get(code)
        if stream is None:
            stream = self.streams[code] = _Stream(self.directory, code)
        return stream

    def _begin(self, code: str, moment: datetime) -> None:
        """The first lines of a step's file: what the step does and when it started."""
        state = self.steps[code]
        state.started = moment
        step = BY_CODE.get(code, ERRORS_STEP)
        self._write_line(code, f"Step {code}: {step.title}. {step.about}", moment=moment, count=False)
        self._write_line(code, f"{COMMAND_NAMES.get(self.kind, 'Run')} {self.run_id[:8]}, started "
                               f"{stamp(self.started)}. This step started {stamp(moment)}.", moment=moment,
                         count=False)

    def _write_line(self, code, text, *, job=None, moment=None, event=None, count=True) -> str:
        moment = moment or local_now()
        if event is None:
            self.seq += 1
            event = f"E{self.seq:07d}"
        cleaned, removed = scrub(text, self.secrets)
        self.removed += removed
        fields = [stamp(moment), code, event]
        if job is not None:
            title, removed_title = scrub(_field(job.get("title"), "Untitled job"), self.secrets)
            company, removed_company = scrub(_field(job.get("company_name") or job.get("company"), "Unknown company"),
                                             self.secrets)
            self.removed += removed_title + removed_company
            fields += [f"job {_field(job.get('record_key'), '-')}", title, company]
        line = SEPARATOR.join([*fields, cleaned]) + "\n"
        self._stream(code).write(line.encode("utf-8", "replace"))
        state = self.steps[code]
        state.last = moment
        if count:
            state.lines += 1
        return event

    def line(self, code: str, text: str, *, job: dict | None = None, event: str | None = None) -> str | None:
        """Write one line to ``code``'s file now; its event ID, or None when it could not be written."""
        if code not in self.steps:
            code = "14-finish"
        with self.lock:
            try:
                moment = local_now()
                if self.steps[code].started is None:
                    self._begin(code, moment)
                if job is not None and job.get("record_key"):
                    key = str(job["record_key"])
                    self.steps[code].jobs_in.setdefault(key, (job.get("title"), job.get("company_name")))
                    self._job(job)
                    if code in STEP_CODES[1:]:
                        self.last_step[key] = code
                return self._write_line(code, text, job=job, moment=moment, event=event)
            except Exception as error:
                self._problem(f"a line of {code} could not be written ({type(error).__name__}: {error})")
                return None

    def error(self, code: str, error, *, job: dict | None = None, caught: bool = True, what: str = "") -> None:
        """An error, in its step's file and in errors.log, with the same event ID."""
        kind = type(error).__name__ if isinstance(error, BaseException) else "Error"
        message = str(error) if isinstance(error, BaseException) else str(error)
        text = (f"Error ({'caught, the run went on' if caught else 'not caught'}) in {code}"
                + (f", {what}" if what else "") + f": {kind}: {message}")
        with self.lock:
            event = self.line(code, text, job=job)
            if event is not None:
                self.errors += 1
                self.line(ERRORS, text, job=job, event=event)

    def _job(self, job: dict) -> JobOutcome:
        key = str(job.get("record_key"))
        outcome = self.jobs.get(key)
        if outcome is None:
            outcome = self.jobs[key] = JobOutcome(key)
        outcome.title = outcome.title or str(job.get("title") or "")
        outcome.company = outcome.company or str(job.get("company_name") or job.get("company") or "")
        outcome.source = outcome.source or str(job.get("source") or "")
        outcome.group = outcome.group or str(job.get("job_group") or job.get("application_status_group")
                                             or job.get("exact_posting_key") or key)
        outcome.posting_key = outcome.posting_key or str(job.get("exact_posting_key") or key)
        return outcome

    # Step results and timing.
    def result(self, code: str, job: dict, result: str, text: str) -> None:
        """A job's result in one step (succeeded, failed or skipped), with its line."""
        with self.lock:
            self.line(code, text, job=job)
            try:
                self.steps[code].results[str(job.get("record_key"))] = result
            except Exception:
                pass

    def step_note(self, code: str, text: str) -> None:
        """A total of work that is not about one job (a folder, a search, a site), for the step's footer."""
        with self.lock:
            self.line(code, text)
            self.steps[code].notes.append(text)

    def add_time(self, code: str, seconds: float) -> None:
        with self.lock:
            if code in self.steps:
                self.steps[code].seconds += max(seconds, 0.0)

    # Results of jobs.
    def outcome_of(self, job: dict) -> JobOutcome:
        with self.lock:
            return self._job(job)

    def set_results(self, job: dict, *, description=None, link=None, posting=None, assessment=None,
                    description_from=None, reasons=(), worked=True) -> None:
        with self.lock:
            outcome = self._job(job)
            outcome.worked = outcome.worked or worked
            for name, value in (("description", description), ("link", link), ("posting", posting),
                                ("assessment", assessment), ("description_from", description_from)):
                if value is not None:
                    setattr(outcome, name, value)
            for reason in reasons:
                outcome.add_reason(reason)

    def count(self, name: str, amount: int = 1, *, unit: str | None = None) -> None:
        """A counter; with ``unit`` (a job group) it counts that unit once."""
        with self.lock:
            if unit is not None:
                if unit in self.counted[name]:
                    return
                self.counted[name].add(unit)
            self.counters[name] += amount

    def provider(self, name: str, kind: str, *, sent=0, reused=0, not_sent=0, failed=0, credits=None,
                 input_tokens=None, output_tokens=None, reasoning_tokens=None) -> None:
        with self.lock:
            use = self.providers.setdefault(name, ProviderUse(kind))
            use.sent += sent
            use.reused += reused
            use.not_sent += not_sent
            use.failed += failed
            use.credits = _add(use.credits, credits)
            use.input_tokens = _add(use.input_tokens, input_tokens)
            use.output_tokens = _add(use.output_tokens, output_tokens)
            use.reasoning_tokens = _add(use.reasoning_tokens, reasoning_tokens)

    def email(self, *, source: str, subject: str, group: str, reason: str = "") -> None:
        """An email that gave no jobs: not a job alert, job alert but no jobs read, could not be read, unclear."""
        with self.lock:
            cleaned, removed = scrub(subject, self.secrets)
            self.removed += removed
            self.emails.append(dict(source=source, subject=cleaned, group=group, reason=reason))

    # The end.
    def close_steps(self) -> None:
        """The last lines of each step: when it ended and its totals. A step that did nothing says so."""
        with self.lock:
            planned = COMMAND_STEPS.get(self.kind, STEP_CODES)
            for code in (*STEP_CODES[1:], ERRORS):
                state = self.steps[code]
                if state.closed:
                    continue
                try:
                    if state.started is None:
                        self._begin(code, local_now())
                        if code == ERRORS:
                            self._write_line(code, "No error in this run.", count=False)
                        elif code not in planned:
                            self._write_line(code, f"This step is not part of a {COMMAND_NAMES.get(self.kind, 'run')}."
                                                   " It did nothing.", count=False)
                        else:
                            self._write_line(code, "This step did nothing in this run: no job reached it.",
                                             count=False)
                    self._write_line(code, self.footer(code), count=False)
                    state.closed = True
                except Exception as error:
                    self._problem(f"the end of {code} could not be written ({type(error).__name__}: {error})")

    def footer(self, code: str) -> str:
        state = self.steps[code]
        if code == ERRORS:
            return f"Step ended {stamp(state.last or local_now())}. Errors: {self.errors}."
        results = Counter(state.results.values())
        missing = [key for key in state.jobs_in if key not in state.results]
        text = (f"Step ended {stamp(state.last or local_now())}. Jobs in: {len(state.jobs_in)}; "
                f"succeeded: {results[SUCCEEDED]}; failed: {results[FAILED]}; skipped: {results[SKIPPED]}; "
                f"no result of their own: {len(missing)}. Time in this step: {_duration(state.seconds)}.")
        if missing:
            text += (" Jobs without a result of their own here took part in it only through another step's work"
                     " (their lines above say what happened).")
        if state.notes:
            text += f" Other work: {len(state.notes)} line(s) above."
        return text

    def close(self) -> None:
        with self.lock:
            for stream in self.streams.values():
                try:
                    stream.close()
                except OSError as error:
                    self._problem(f"a file could not be closed ({error.strerror or error})")
            self.streams.clear()

    def finish(self, outcome: str, *, recorder_problem: str | None = None) -> None:
        """Close every step, write the summary, close the files and make the zip, in that order."""
        with self.lock:
            if self.finished:
                return
            self.finished = True
            self.outcome = outcome
            if recorder_problem:
                self._problem(recorder_problem)
            try:
                self.close_steps()
                from src.run_journal_summary import write_summary
                write_summary(self)
            except Exception as error:
                self._problem(f"the summary could not be written ({type(error).__name__}: {error})")
            self.close()
            try:
                (self.directory / RUNNING).unlink(missing_ok=True)
            except OSError:
                pass
            self.zip_path, self.zip_problem = make_zip(self.directory, self.started)


def _duration(seconds: float) -> str:
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return (f"{hours} h {minutes:02d} min" if hours else f"{minutes} min {seconds:02d} s" if minutes
            else f"{seconds} s")


# --- Module functions: the code of each step calls these; they never raise -------------------------

def current() -> Journal | None:
    journal = _CURRENT.get()
    if journal is not None:
        return journal
    try:
        from src.workflow_observability import CURRENT
        run = CURRENT.get()
        return getattr(run, "journal", None) if run is not None else None
    except Exception:
        return None


@contextmanager
def bound(journal: Journal | None):
    token = _CURRENT.set(journal)
    try:
        yield journal
    finally:
        _CURRENT.reset(token)


def current_step(default: str = "14-finish") -> str:
    return _STEP.get() or default


def current_job() -> dict | None:
    return _JOB.get()


@contextmanager
def in_step(code: str):
    """The lines written inside go to ``code`` unless they name another step. Its time is measured; an
    outer step's clock stops while an inner step works."""
    token = _STEP.set(code)
    journal = current()
    outer = _TIMING.get()
    frame = [code, time.monotonic()]
    if outer and journal is not None:
        journal.add_time(outer[-1][0], frame[1] - outer[-1][1])
    timing = _TIMING.set((*outer, frame))
    try:
        yield
    finally:
        ended = time.monotonic()
        if journal is not None:
            journal.add_time(code, ended - frame[1])
        if outer:
            outer[-1][1] = ended            # the outer step goes on from now
        _TIMING.reset(timing)
        _STEP.reset(token)


def setting(name: str, value) -> None:
    journal = current()
    if journal is not None:
        try:
            journal.setting(name, value)
        except Exception:
            pass


def run_info(directory: Path) -> dict:
    try:
        return json.loads((Path(directory) / RUN_INFO).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def set_job(job: dict | None):
    """Lines written from now on are about ``job``; give the token back to ``clear_job``."""
    return _JOB.set(job)


@contextmanager
def ai_purpose(purpose: str):
    """What the AI calls inside are for (fit score, eligibility screening, ...), for their log lines."""
    token = _PURPOSE.set(purpose)
    try:
        yield
    finally:
        _PURPOSE.reset(token)


def current_purpose() -> str | None:
    return _PURPOSE.get()


def clear_job(token) -> None:
    try:
        _JOB.reset(token)
    except (ValueError, RuntimeError):
        _JOB.set(None)


@contextmanager
def for_job(job: dict | None):
    token = _JOB.set(job)
    try:
        yield
    finally:
        _JOB.reset(token)


def note(text: str, *, step: str | None = None, job: dict | None = None, use_job: bool = True) -> str | None:
    journal = current()
    if journal is None:
        return None
    try:
        chosen = job if job is not None else (current_job() if use_job else None)
        return journal.line(step or current_step(), text, job=chosen or None)
    except Exception:
        return None


def step_note(text: str, *, step: str | None = None) -> None:
    journal = current()
    if journal is not None:
        try:
            journal.step_note(step or current_step(), text)
        except Exception:
            pass


def result(text: str, outcome: str, *, step: str | None = None, job: dict | None = None) -> None:
    journal = current()
    job = job if job is not None else current_job()
    if journal is not None and job is not None:
        try:
            journal.result(step or current_step(), job, outcome, text)
        except Exception:
            pass


def error(error, *, step: str | None = None, job: dict | None = None, caught: bool = True, what: str = "") -> None:
    journal = current()
    if journal is not None:
        try:
            chosen = job if job is not None else current_job()
            journal.error(step or current_step(), error, job=chosen or None, caught=caught, what=what)
        except Exception:
            pass


def count(name: str, amount: int = 1, *, unit: str | None = None) -> None:
    journal = current()
    if journal is not None:
        try:
            journal.count(name, amount, unit=unit)
        except Exception:
            pass


def provider(name: str, kind: str, **values) -> None:
    journal = current()
    if journal is not None:
        try:
            journal.provider(name, kind, **values)
        except Exception:
            pass


def set_results(job: dict, **values) -> None:
    journal = current()
    if journal is not None and job is not None and job.get("record_key"):
        try:
            journal.set_results(job, **values)
        except Exception:
            pass


def guarded(function, *args, **kwargs):
    """Run a logging helper; a failure is noted in the run's problems and never reaches the caller."""
    try:
        return function(*args, **kwargs)
    except Exception as error:
        if os.environ.get("RUN_JOURNAL_STRICT") == "1":
            raise                                  # tests: a reporting bug must not hide behind the run
        journal = current()
        if journal is not None:
            journal._problem(f"a log line could not be prepared ({type(error).__name__}: {error})")
        return None


# --- The zip ---------------------------------------------------------------------------------------

def zip_name(started: datetime) -> str:
    return f"job-run-{started.astimezone():%Y-%m-%d-%H%M}.zip"


def zip_members(directory: Path) -> list[Path]:
    """Every step file and part, errors, events and the summaries, once each. No zip, temporary or other file."""
    directory = Path(directory)
    members = []
    for code in (*STEP_CODES, ERRORS):
        members += parts(directory, code)
    members += parts(directory, "events", ".jsonl")
    for name in ("summary.json", RUN_INFO):
        if (directory / name).exists():
            members.append(directory / name)
    return members


def find_zip(directory: Path) -> Path | None:
    found = sorted(Path(directory).glob("job-run-*.zip"))
    return found[-1] if found else None


def make_zip(directory: Path, started: datetime) -> tuple[Path | None, str | None]:
    """The zip of all logs, made last, under a temporary name first: a half-written zip is never offered."""
    directory = Path(directory)
    target = directory / zip_name(started)
    temporary = directory / (target.name + ".partial")
    try:
        members = zip_members(directory)
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for path in members:
                archive.write(path, arcname=path.name)
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
        (directory / ZIP_PROBLEM).unlink(missing_ok=True)
        return target, None
    except Exception as error:
        reason = f"{type(error).__name__}: {getattr(error, 'strerror', None) or error}"
        try:
            temporary.unlink(missing_ok=True)
            (directory / ZIP_PROBLEM).write_text(f"The zip of all logs could not be made: {reason}\n", encoding="utf-8")
        except OSError:
            pass
        return None, reason


def zip_problem(directory: Path) -> str | None:
    try:
        return (Path(directory) / ZIP_PROBLEM).read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _process_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (PermissionError, ValueError, TypeError, OSError):
        return True              # it exists, or we cannot tell: never treat it as crashed
    return True


def still_working(directory: Path) -> bool:
    """Whether the run of this folder can still be working: its process lives, or the run lock says so."""
    try:
        marker = json.loads((Path(directory) / RUNNING).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if _process_alive(marker.get("pid")):
        return True
    try:
        from src.run_lock import still_running
        return still_running(datetime.fromisoformat(marker["started"]))
    except Exception:
        return True


def finish_crashed(directory: Path) -> Path | None:
    """A run whose process ended without finishing: note it, write what can be summed up, make its zip."""
    directory = Path(directory)
    if not (directory / RUNNING).exists() or still_working(directory) or find_zip(directory):
        return None
    try:
        marker = json.loads((directory / RUNNING).read_text(encoding="utf-8"))
        started = datetime.fromisoformat(marker["started"])
    except (OSError, ValueError, KeyError):
        started = datetime.fromtimestamp(directory.stat().st_mtime, timezone.utc)
        marker = {}
    from src.run_journal_summary import write_crash_summary
    try:
        write_crash_summary(directory, marker, started)
    except Exception:
        pass
    path, _ = make_zip(directory, started)
    try:
        (directory / RUNNING).unlink(missing_ok=True)
    except OSError:
        pass
    return path


_STARTUP_DONE = False


def finish_crashed_runs(root: Path | None = None, limit: int = 20) -> list[Path]:
    """Once per app start: zips for runs that crashed. A run that is still working is left alone."""
    global _STARTUP_DONE
    if root is None and _STARTUP_DONE:
        return []
    _STARTUP_DONE = True
    made = []
    try:
        if root is None:
            from src.workflow_observability import _root
            if os.getenv("JOB_INTELLIGENCE_FORBID_DEFAULT_DB") == "1" and not os.getenv("JOB_OBSERVABILITY_DIR"):
                return []
            root = _root()
        folders = sorted(Path(root).glob("run-*"), key=lambda folder: folder.stat().st_mtime, reverse=True)[:limit]
    except OSError:
        return made
    for folder in folders:
        try:
            if (path := finish_crashed(folder)) is not None:
                made.append(path)
        except Exception:
            continue
    return made


# --- Reading, for the page ------------------------------------------------------------------------

@dataclass(frozen=True)
class LogLine:
    moment: datetime | None
    step: str
    event: str
    record_key: str
    title: str
    company: str
    text: str
    raw: str


def parse(raw: str) -> LogLine:
    pieces = raw.split(SEPARATOR)
    try:
        moment = datetime.fromisoformat(pieces[0])
    except (ValueError, IndexError):
        moment = None
    step = pieces[1] if len(pieces) > 1 else ""
    event = pieces[2] if len(pieces) > 2 else ""
    if len(pieces) >= 7 and pieces[3].startswith("job "):
        return LogLine(moment, step, event, pieces[3][4:], pieces[4], pieces[5], SEPARATOR.join(pieces[6:]), raw)
    return LogLine(moment, step, event, "", "", "", SEPARATOR.join(pieces[3:]), raw)


def step_files(directory: Path) -> list[str]:
    return [code for code in (*STEP_CODES, ERRORS) if (Path(directory) / part_name(code, 1)).exists()]


def step_totals(directory: Path, code: str) -> str | None:
    """The totals line at the end of a step's file (its last part), or None while the run works."""
    found = None
    for raw in read_lines(directory, code):
        line = parse(raw)
        if line.text.startswith("Step ended "):
            found = line.text
    return found


def find_job(directory: Path, wanted: str) -> list[LogLine]:
    """Every line about jobs whose title or company holds ``wanted``, from all steps, in time order."""
    wanted = " ".join(str(wanted or "").split()).casefold()
    if not wanted:
        return []
    found, seen = [], set()
    for code in (*STEP_CODES, ERRORS):
        if code == ERRORS:
            continue           # each error is also in its own step's file, with the same event ID
        for raw in read_lines(directory, code):
            line = parse(raw)
            if line.record_key and (wanted in line.title.casefold() or wanted in line.company.casefold()
                                    or wanted == line.record_key.casefold()):
                if (line.event, line.step) not in seen:
                    seen.add((line.event, line.step))
                    found.append(line)
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    return sorted(found, key=lambda line: (line.moment or oldest, line.event))


def is_journal_run(directory: Path) -> bool:
    return (Path(directory) / part_name(SUMMARY, 1)).exists() or (Path(directory) / RUNNING).exists() or any(
        (Path(directory) / part_name(code, 1)).exists() for code in STEP_CODES[1:])
