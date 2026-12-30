"""Local, optional workflow recording. Pipeline outcomes never depend on a telemetry write."""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
import csv
from datetime import datetime, timezone
from functools import wraps
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import tempfile
import threading
import time
import uuid

from src.enrichment.queue_coverage import FIELDS as QUEUE_FIELDS

CURRENT = ContextVar("observed_workflow", default=None)
CURRENT_STAGE = ContextVar("observed_stage", default=None)
REPO = Path(__file__).resolve().parents[1]
EVENT_LIMIT = 8192
STREAM_LIMIT = 16 * 1024 * 1024    # each part of events.jsonl; a longer stream goes on in events.part2.jsonl
SUMMARY_LIMIT = 1024 * 1024
LOG_LIMIT = 16 * 1024 * 1024      # each part of a .log file; lines are never cut (J-07)
SOURCES = frozenset("linkedin indeed builtin glassdoor bebee jobleads joblookup jobright jobot ladders levels lensa remotehunter welcometothejungle wellfound ziprecruiter".split())
OBSERVED_POSTING_SOURCES = frozenset({"glassdoor", "jobright", "linkedin"})
STAGES = frozenset("ingestion enrichment enrichment_batch screening scoring backlog actionability resume_preparation jobs_display".split())
KINDS = frozenset("daily ingestion enrichment scoring recent_hidden scoring_drain enrichment_drain job_boards "
                  "posting_check".split())
OUTCOMES = frozenset("started completed failed partial interrupted disabled unavailable parser_unavailable missing_credentials connect_failed auth_failed folder_failed search_failed mime_failed empty_search all_processed limited_all_processed parser_exception zero_output positive marker_hit skipped".split())
SCAN_FIELDS = frozenset("enabled parser_available credentials connected authenticated folder_selected search_all search_unseen limit matches selected outside_limit fetch_attempts fetched fetch_failures mime_started mime_failures normalized".split()
                        # P15: header-only inventory and on-demand body downloads are measured separately.
                        + "search_since header_fetches skipped_before_download bodies_downloaded body_failures identity_mismatches incomplete".split())
MSG_FIELDS = frozenset("examined dispatched positive zero_output parser_exceptions returned handed_off company title both location marker_hits marker_attempts marker_completed marker_failures attempted committed existing existing_linked existing_untraceable write_failed native_id specific_url delivery_known uid_bound".split())
STAGE_FIELDS = frozenset("candidates_selected screened failed attempts jobs_selected jobs_processed search_requests descriptions_updated newly_recovered_complete newly_verified newly_matched persistence_error no_description blocked fetch_error already_scored scores_saved jobs_failed jobs_skipped elapsed_ms handled_skips handled_selection_skips committed_enrichment unresolved_retrieval quota_exhausted stopped_for_time_budget source_reads employer_reads ats_reads search_tavily search_serper screening_skip claim_skip provider_stop unresolved temporary_failures reused_description assessment_requests apply review skip".split())
STAGE_FIELDS |= frozenset("policy_skipped search_request_limit search_duckduckgo fresh_relevant fresh_attempted fresh_scored "
                         "remaining_eligible cohort_recommended cohort_needs_review cohort_low_fit cohort_verified "
                         "cohort_unverified".split())
STAGE_FIELDS |= frozenset(f"queue_{unit}_{field}" for unit in ("records", "postings") for field in QUEUE_FIELDS)
STAGE_FIELDS |= {"queue_due_records", "queue_due_postings", "queue_incomplete", "queue_interrupted", "queue_search_requests", "queue_duration_ms"}
SCHEMA = {
    "workflow_started": {"kind","revision","dirty","recent_hidden"},
    "stage_started": {"stage"}, "stage_id": {"stage","ledger_id"}, "stage_counts": {"stage","metrics"},
    "stage_finished": {"stage","outcome","metrics"}, "source_outcome": {"stage","source","metrics"},
    "route_started": {"route","source","account","folder","metrics"},
    "route_scan": {"route","metrics","outcome"}, "route_finished": {"route","outcome"},
    "message_started": {"route","message","basis","sender_date","delivery_date","delivery"},
    "message_outcome": {"route","message","outcome","metrics","classification","cards","rejections"},
    "observation_checkpoint": {"route","message","record","metrics"},
    "projection_finished": {"coverage","groups","route"},
    "ingestion_configured": {"sources"},
    "diagnostic": {"source", "record", "detail"},
    "recovery_identity": {"posting"},
    "workflow_finished": {"outcome","health"},
}
# Nullable fields are required unless listed here. Legacy terminal health is
# accepted as historical metadata, never as a durability acknowledgment.
OPTIONAL = {
    "route_scan": {"outcome"},
    "message_started": {"sender_date", "delivery_date", "delivery"},
    "workflow_finished": {"health"},
}
ENVELOPE = {"v", "workflow_id", "seq", "utc", "elapsed_ms", "event"}
EXPECTED_STAGES = {
    "daily": ("ingestion", "enrichment", "enrichment_batch", "screening", "scoring"),
    "ingestion": ("ingestion",),
    "enrichment": ("enrichment", "enrichment_batch"),
    "scoring": ("screening", "scoring"),
}


def _stage_coverage(kind, events):
    states = {stage_name: "not_reached" for stage_name in EXPECTED_STAGES.get(kind, ())}
    for event in events:
        if event["event"] == "stage_started":
            states[event["stage"]] = "started"
        elif event["event"] == "stage_finished":
            states[event["stage"]] = event["outcome"]
    return states


# A metric absent from these reports has no supported measurement boundary.
MEASUREMENT_BOUNDARIES = {
    "screening": {"attempts": "screening_budget_dispatches", "screened": "committed_decisions"},
    "enrichment": {"jobs_selected": "selected_batch", "search_requests": "budgeted_public_search_requests"},
    "enrichment_batch": {
        "attempts": "processing_invocations", "committed_enrichment": "saved_enrichment_attempts",
        "newly_recovered_complete": "committed_transitions", "newly_matched": "committed_transitions",
        "newly_verified": "committed_transitions", "unresolved_retrieval": "resolver_outcomes",
        "handled_skips": "dispatch_skips", "handled_selection_skips": "selection_skips",
        "reused_description": "saved_updates_using_reused_description",
    },
    "scoring": {"assessment_requests": "matcher_invocations", "scores_saved": "committed_assessments",
                "already_scored": "existing_assessments", "claim_skip": "claim_guard_skips"},
}
UNAVAILABLE_MEASUREMENTS = ("provider_transport_requests", "new_assessment_reuse",
                            "complete_source_fetch_totals", "enrichment_reuse_without_saved_update")


REPORTS = ("routes.csv", "summary.json")
RECEIPT = "recording.json"
RUN_ID = re.compile(r"[0-9a-f]{32}\Z")
TOKEN = re.compile(r"[0-9a-f]{64}\Z")


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def _allowed(k, v, event):
    if k == "health":
        return v in {"available","degraded","unavailable"}
    if k == "coverage":
        return v in {"measured","partial","unknown","unavailable","stage_not_reached","complete"}
    if k == "groups":
        allowed = {"observations","stored_native","exact","ui","handled","applied","removed","conflict",
                   "broad","default","recommended","needs_review","low_fit","pending","hidden","association_missing","admission_excluded",
                   "default_date_excluded","default_title_excluded","default_review_excluded"}
        return type(v) is dict and all(n in allowed and (i is None or type(i) is int and 0<=i<2**63)
                                        for n,i in v.items())
    if k == "metrics":
        keys = (SCAN_FIELDS if event.startswith("route") else STAGE_FIELDS if event in
                {"stage_counts","stage_finished","source_outcome"} else MSG_FIELDS)
        return isinstance(v, dict) and all(n in keys and type(i) is int and
            -(2**63) < i < 2**63 and (i >= 0 or n == "limit") for n, i in v.items())
    if k in {"route","account","message","record","delivery","posting"}:
        return isinstance(v,str) and TOKEN.fullmatch(v)
    if k == "sources":
        return type(v) is list and len(v) <= len(SOURCES) + 1 and all(type(s) is str and (s in SOURCES or s == "other") for s in v)
    if k == "detail":
        from src.workflow_diagnostics import detail_valid
        return detail_valid(v)
    if k == "folder":
        return isinstance(v, str) and (
            TOKEN.fullmatch(v) or any(v.casefold() == "jobs/" + source for source in SOURCES)
        )
    if k == "source":
        return v in SOURCES or v == "other"
    if k == "revision":
        return v is None or re.fullmatch("[0-9a-f]{40}",v)
    if k in {"sender_date","delivery_date"}:
        return v is None or datetime.fromisoformat(v).isoformat() == v
    if k in {"dirty","recent_hidden"}:
        return v is None or type(v) is bool
    if k == "ledger_id":
        return re.fullmatch("[0-9a-f]{32}",v)
    if k in {"cards","rejections"}:
        return v is None or type(v) is int and 0 <= v < 2**31
    return v in {"kind": KINDS, "stage": STAGES, "outcome": OUTCOMES,
                 "basis": {"scoped_header","scoped_uid","run_local"},
                 "classification": {"confirmed_job","confirmed_non_job","unclassified"}}[k]


def _private(path, directory=False):
    st = path.lstat()
    mode = 0o700 if directory else 0o600
    if (st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != mode or
        not (stat.S_ISDIR(st.st_mode) if directory else stat.S_ISREG(st.st_mode))):
        raise ValueError("unsafe permissions")


def _key(root):
    path = root / "key-v1"
    if not path.exists():
        if any(root.glob("run-*")) and not path.exists():
            raise ValueError("missing installation key")
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as tmp:
            try:
                tmp.write(secrets.token_bytes(32))
                tmp.flush()
                os.fsync(tmp.fileno())
                try:
                    os.link(tmp.name,path)
                except FileExistsError:
                    pass
            finally:
                os.unlink(tmp.name)
    _private(path)
    value = path.read_bytes()
    if len(value) != 32:
        raise ValueError("invalid key")
    return value


def _reason(error) -> str:
    """Why something could not be saved, for the person who runs this."""
    if isinstance(error, OSError) and error.strerror:
        return error.strerror
    return str(error) if type(error) is ValueError and str(error) else f"{type(error).__name__}: {error}"


def fit_log(before, lines, after=(), what="lines") -> str:
    """The log as text, whole: no line is ever cut (J-07). A long log is saved in parts (``_publish_parts``)."""
    return "\n".join([*before, *lines, *after]) + "\n"


def _publish_parts(directory, stem, text) -> None:
    """A text log in parts of at most ``LOG_LIMIT`` bytes, cut only between lines: stem.log, stem.part2.log, ..."""
    from src.run_journal import part_name
    data, number, start = text.encode("utf-8", "replace"), 1, 0
    while True:
        end = len(data) if len(data) - start <= LOG_LIMIT else data.rfind(b"\n", start, start + LOG_LIMIT) + 1
        if end <= start:
            end = start + LOG_LIMIT                    # one line longer than a part: split it, never drop it
        _publish(Path(directory) / part_name(stem, number), data[start:end])
        start, number = end, number + 1
        if start >= len(data):
            break


def _publish(path, data):
    limit = LOG_LIMIT if path.suffix == ".log" else SUMMARY_LIMIT
    if len(data) > limit:
        raise ValueError(f"larger than the {limit // SUMMARY_LIMIT} MB limit")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name,path)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def _root() -> Path:
    default = Path.home()/".local/state/job-intelligence/observability"
    return Path(os.getenv("JOB_OBSERVABILITY_DIR", str(default))).expanduser().absolute()


def saved_runs(limit=10) -> list[dict]:
    """The latest runs that saved a log, newest first: id, kind, start time and log files."""
    if os.getenv("JOB_INTELLIGENCE_FORBID_DEFAULT_DB") == "1" and not os.getenv("JOB_OBSERVABILITY_DIR"):
        return []
    found = []
    try:
        folders = sorted(_root().glob("run-*"), key=lambda folder: folder.stat().st_mtime, reverse=True)
    except OSError:
        return found
    for folder in folders:
        if len(found) == limit:
            break
        try:
            from src import run_journal
            logs = {path.stem: path for path in folder.glob("*.log")}
            if logs:
                with (folder / "events.jsonl").open("rb") as file:
                    first = _decode(file.readline(EVENT_LIMIT + 1))
                found.append(dict(id=first["workflow_id"], kind=first["kind"], started=first["utc"], logs=logs,
                                  directory=folder, steps=run_journal.is_journal_run(folder)))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return sorted(found, key=lambda run: run["started"], reverse=True)


def _payload_is_valid(name, payload):
    fields = SCHEMA.get(name)
    return (fields is not None and fields - OPTIONAL.get(name, set()) <= payload.keys()
            and payload.keys() <= fields
            and all(_allowed(key, value, name) for key, value in payload.items()))


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate JSON field")
    return fields


def _decode(line):
    return json.loads(line.decode("utf-8"), object_pairs_hook=_unique_fields)


def _digest_file(path, limit):
    with path.open("rb") as file:
        data = file.read(limit + 1)
    if len(data) > limit:
        raise ValueError("file exceeds recording limit")
    return hashlib.sha256(data).hexdigest()


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _has_receipt(path, workflow_id, seq, stream_digest):
    try:
        with (path.parent / RECEIPT).open("rb") as file:
            receipt = _decode(file.read(EVENT_LIMIT + 1))
        return receipt == {
            "v": 1, "workflow_id": workflow_id, "last_seq": seq,
            "events_sha256": stream_digest,
            "reports": {name: _digest_file(path.parent / name, SUMMARY_LIMIT) for name in REPORTS},
        }
    except (OSError, ValueError, RecursionError):
        return False


def _valid_sequence(name, payload, *, first, terminal, routes, messages):
    if terminal or (name == "workflow_started") != first:
        return False
    route = payload.get("route")
    message = payload.get("message")
    if route is not None and name != "route_started" and route not in routes:
        return False
    return (message is None or name == "message_started"
            or messages.get(message, {}).get("route") == route)


def read_prefix(path):
    """Return validated events and the recording status established by disk evidence."""
    events = []
    routes = set()
    messages = {}
    digest = hashlib.sha256()
    for part in _event_parts(path):
        result = _read_part(part, events, routes, messages, digest)
        if result is not None:
            return events, result
    if not events or events[-1]["event"] != "workflow_finished":
        return events, "unfinished"
    if _has_receipt(path, events[0]["workflow_id"], len(events), digest.hexdigest()):
        return events, "complete"
    return events, "unconfirmed"


def _event_parts(path):
    """events.jsonl, then events.part2.jsonl and the parts after it (J-07: a long stream is never cut)."""
    from src.run_journal import parts
    path = Path(path)
    stem = path.name[:-len(".jsonl")] if path.name.endswith(".jsonl") else path.stem
    return parts(path.parent, stem, ".jsonl") or [path]


def _read_part(path, events, routes, messages, digest):
    """Validate one part; ``None`` when it is whole, else the recording status found."""
    size = 0
    with path.open("rb") as file:
        while line := file.readline(EVENT_LIMIT + 1):
            size += len(line)
            if size > STREAM_LIMIT or len(line) > EVENT_LIMIT or not line.endswith(b"\n"):
                return "partial"
            try:
                obj = _decode(line)
                name = obj["event"]
                workflow_id = obj["workflow_id"]
                stamp = datetime.fromisoformat(obj["utc"])
                payload = {key: value for key, value in obj.items() if key not in ENVELOPE}
                if (type(obj["v"]) is not int or obj["v"] != 1
                        or type(obj["seq"]) is not int or obj["seq"] != len(events) + 1
                        or type(obj["elapsed_ms"]) is not int or not 0 <= obj["elapsed_ms"] < 2**63
                        or not RUN_ID.fullmatch(workflow_id)
                        or stamp.tzinfo != timezone.utc or stamp.isoformat() != obj["utc"]
                        or not _payload_is_valid(name, payload)):
                    return "partial"
                previous = events[-1] if events else None
                if previous and (events[0]["workflow_id"] != workflow_id
                                 or previous["elapsed_ms"] > obj["elapsed_ms"]):
                    return "partial"
                if not _valid_sequence(name, payload, first=not events,
                                       terminal=bool(previous and previous["event"] == "workflow_finished"),
                                       routes=routes, messages=messages):
                    return "partial"
                if name == "route_started":
                    routes.add(payload["route"])
                elif name == "message_started":
                    messages[payload["message"]] = {"route": payload["route"]}
            except (ValueError, KeyError, TypeError, RecursionError):
                return "partial"
            events.append(obj)
            digest.update(line)
    return None


class _RecordedEvents:
    def __init__(self):
        self.routes = {}
        self.messages = {}
        self.stages = []
        self.diagnostics = []
        self.recovery_identities = []
        self.configured_sources = set()
        self.outcome = "completed"

    def note_outcome(self, outcome):
        if outcome in {"failed", "interrupted"}:
            self.outcome = outcome
        elif outcome == "partial" and self.outcome == "completed":
            self.outcome = "partial"

    def reduce(self, name, p):
        if name == "diagnostic":
            self.diagnostics.append(p)
        elif name == "recovery_identity":
            self.recovery_identities.append(p["posting"])
        elif name == "ingestion_configured":
            self.configured_sources.update(p["sources"])
        if name.startswith("stage_") or name == "source_outcome":
            self.stages.append(dict(event=name,**p))
            self.note_outcome(p.get("outcome"))
        if name == "route_started":
            self.routes[p["route"]] = {**p,"metrics":Counter(p["metrics"]), "outcome":"started"}
        elif "route" in p:
            route = self.routes[p["route"]]
            route["metrics"].update(p.get("metrics",{}))
            if name == "route_finished":
                route["outcome"] = p["outcome"]
                if p["outcome"] not in {"completed","all_processed","limited_all_processed","empty_search","disabled"}:
                    self.outcome = "partial" if self.outcome == "completed" else self.outcome
            if name == "message_started":
                self.messages.setdefault(p["message"], dict(route=p["route"], message=p["message"],
                    delivery=p.get("delivery"), outcome="started", classification="unclassified"))
            if name in {"message_outcome", "observation_checkpoint"}:
                self.messages[p["message"]].setdefault("counts", Counter()).update(p["metrics"])
            if name == "message_outcome":
                msg = self.messages[p["message"]]
                msg.update(p)
                if p.get("metrics",{}).get("positive"):
                    msg["positive"] = True
            if name == "projection_finished":
                route.update(coverage=p["coverage"], groups=p["groups"])


def recover_summary(path):
    """Rebuild the recorded portion of the report without database access."""
    events, status = read_prefix(path)
    recorded = _RecordedEvents()
    for event in events:
        payload = {key: value for key, value in event.items() if key not in ENVELOPE}
        recorded.reduce(event["event"], payload)
    first = events[0] if events else {}
    last = events[-1] if events else {}
    finish = last if last.get("event") == "workflow_finished" else {}
    routes = list(recorded.routes.values())
    classifications = Counter((message["route"], message["classification"])
                              for message in recorded.messages.values())
    for route in routes:
        route.setdefault("coverage", "unknown")
        route.setdefault("groups", None)
        for status_name in ("confirmed_job", "confirmed_non_job", "unclassified"):
            count = classifications.get((route["route"], status_name))
            route[status_name] = count
        route.update(rates=None, metrics_coverage="recorded_prefix")
    return dict(
        v=1, workflow_id=first.get("workflow_id"), kind=first.get("kind"),
        start_utc=first.get("utc"), finished_utc=finish.get("utc"), last_recorded_utc=last.get("utc"),
        elapsed_ms=finish.get("elapsed_ms"), revision=first.get("revision"), dirty=first.get("dirty"),
        outcome=finish.get("outcome"), recording_status=status, complete=status == "complete",
        publication="published" if status == "complete" else "unconfirmed",
        events_recovered=len(events), stages=recorded.stages, routes=routes,
        stage_coverage=_stage_coverage(first.get("kind"), recorded.stages),
        projection={"status": "unknown", "union": None},
        **({"diagnostics": recorded.diagnostics} if recorded.diagnostics else {}),
    )


class Workflow(_RecordedEvents):
    def __init__(self, kind, recent_hidden=False):
        super().__init__()
        self.id = uuid.uuid4().hex
        self.start = time.monotonic()
        self.started = utc()
        self.kind = kind if kind in KINDS else "unknown"
        self.health = "available"
        self.lock = threading.RLock()
        self.seq = self.size = 0
        self.part_size, self.part = 0, 1
        self.stream = self.directory = None
        self.journal = None         # the readable step files (src/run_journal.py)
        self.links = {}
        self.owners = {}
        self.digest = hashlib.sha256()
        self.terminal_written = False
        self.completion_message = None
        self.projection = {"status":"stage_not_reached"}
        self.revision = self.dirty = None
        self.publication_ms = None
        self.scored_keys = None
        self.consolidated_log = None
        self.problem = None         # why the daily log was not saved
        self.log_problems = {}      # the same for the other logs, by name
        self.consolidated_publication = "pending" if self.kind == "daily" else "not_applicable"
        try:
            if os.getenv("JOB_OBSERVABILITY_ENABLED","1").lower() in {"0","off","false"}:
                self.health = "disabled"
                self.problem = "workflow recording is turned off"
                return
            root = _root()
            if root.resolve() != root and not (root.is_relative_to("/tmp") and root.resolve() == Path("/private") / root.relative_to("/")):
                raise ValueError("indirect destination")
            root = root.resolve()
            if root.is_relative_to(REPO) or root == REPO:
                raise ValueError("repository destination")
            if os.getenv("JOB_INTELLIGENCE_FORBID_DEFAULT_DB") == "1":
                if not os.getenv("JOB_OBSERVABILITY_DIR") or not any(root.is_relative_to(p.resolve())
                        for p in (Path(tempfile.gettempdir()), Path("/tmp"))):
                    raise ValueError("isolated telemetry path required")
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            _private(root, True)
            self.key = _key(root)
            self.directory = root / ("run-" + self.id)
            self.directory.mkdir(mode=0o700)
            fd = os.open(self.directory/"events.jsonl", os.O_WRONLY|os.O_APPEND|os.O_CREAT|os.O_EXCL,0o600)
            self.stream = os.fdopen(fd,"wb")
            try:
                from src.run_journal import Journal
                self.journal = Journal(self.directory, kind=self.kind, run_id=self.id)
            except Exception as error:
                self.log_problems["steps"] = _reason(error)
            try:
                def git(*args):
                    return subprocess.check_output(["git","--no-optional-locks","-C",str(REPO),*args],
                                                   stderr=subprocess.DEVNULL,timeout=2).strip()
                self.revision = git("rev-parse","HEAD").decode()
                self.dirty = bool(git("status","--porcelain"))
            except (OSError, subprocess.SubprocessError):
                pass
            self.event("workflow_started",kind=kind, revision=self.revision,dirty=self.dirty,recent_hidden=recent_hidden)
        except Exception as error:
            self.health = "unavailable"
            self.problem = _reason(error)

    def token(self, domain, *parts):
        body = json.dumps([domain,*parts], ensure_ascii=True,separators=(",",":")).encode()
        return hmac.digest(self.key,body,"sha256").hex()

    def event(self, name, **payload):
        with self.lock:
            if self.health != "available" or self.completion_message is not None:
                return
            try:
                if not _payload_is_valid(name, payload):
                    raise ValueError("invalid event")
                if not _valid_sequence(name, payload, first=self.seq == 0, terminal=self.terminal_written,
                                       routes=self.routes, messages=self.messages):
                    raise ValueError("invalid event sequence")
                data = json.dumps(dict(v=1,workflow_id=self.id,seq=self.seq+1,utc=utc(),
                    elapsed_ms=int((time.monotonic()-self.start)*1000),event=name,**payload),
                    allow_nan=False,separators=(",",":")).encode()+b"\n"
                if len(data)>EVENT_LIMIT:
                    raise ValueError("event limit")
                if self.part_size and self.part_size+len(data)>STREAM_LIMIT:
                    self._next_part()
                if self.stream.write(data) != len(data):
                    raise OSError("short event write")
                self.digest.update(data)
                if name.endswith(("started","finished")) and not name.startswith("message"):
                    self.stream.flush()
                self.seq += 1
                self.size += len(data)
                self.part_size += len(data)
                self.reduce(name,payload)
                if name == "workflow_finished":
                    self.terminal_written = True
            except Exception:
                self.health = "degraded"

    def _next_part(self):
        """events.jsonl is full: the stream goes on in the next part; nothing is cut (J-07)."""
        from src.run_journal import part_name
        self.stream.flush()
        os.fsync(self.stream.fileno())
        self.stream.close()
        self.part += 1
        fd = os.open(self.directory / part_name("events", self.part, ".jsonl"),
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL, 0o600)
        self.stream = os.fdopen(fd, "wb")
        self.part_size = 0

    def finish(self, *, resume=None, ui=False, evaluation=None, jobs=None):
        with self.lock:
            if self.completion_message is None:
                if self.health == "available":
                    try:
                        from src.workflow_diagnostics import observe_cohort
                        observe_cohort(self, jobs, evaluation)
                    except Exception:
                        self.health = "degraded"
                self.completion_message = self._finish(resume, ui, evaluation)
                if self.consolidated_publication == "pending":
                    self.consolidated_publication = "unavailable"
                if self.journal is not None:
                    from src import run_journal, run_journal_steps
                    with bind(self), run_journal.bound(self.journal):
                        run_journal_steps.final_counts()
                    # Last: every step's end, the summary, then the zip of all files (src/run_journal.py).
                    problem = None if self.health in {"available", "disabled"} else (
                        f"the event recording was {self.health}" + (f": {self.problem}" if self.problem else ""))
                    self.journal.finish(self.outcome, recorder_problem=problem)
            return self.completion_message

    def _finish(self, resume, ui, evaluation):
        if self.stream is None:
            return f"Workflow recording {self.health}."
        try:
            from src.ingestion_projection import project, accounting
            if self.messages and self.health == "available" and self.projection["status"] == "stage_not_reached":
                try:
                    self.projection = project(self, resume, ui, evaluation=evaluation)
                except Exception:
                    self.projection = {"status":"unavailable","reason":"snapshot_unavailable"}
            accounting(self)
            for route in self.routes.values():
                self.event("projection_finished", route=route["route"], coverage=route["coverage"], groups=route["groups"])
            self.event("workflow_finished", outcome=self.outcome)
            if self.health != "available":
                accounting(self)
            started = time.monotonic()
            self.stream.flush()
            os.fsync(self.stream.fileno())
            self.stream.close()
            routes = list(self.routes.values())
            csv_file = io.StringIO()
            fields = ["route","source","account","folder","outcome",*sorted(SCAN_FIELDS|MSG_FIELDS),
                      "coverage","groups","rates","unavailable","examined_distinct","confirmed_job",
                      "confirmed_non_job","unclassified","traceable","untraceable","identifiable_cards","rejected_cards","discrepancies",
                      "parser_positive", "handed_to_persistence", "linkage_unknown"]
            writer = csv.DictWriter(csv_file,fields)
            writer.writeheader()
            for route in routes:
                writer.writerow({**{k:route[k] for k in fields if k in route},
                    **route["metrics"], **{k:json.dumps(route.get(k),separators=(",",":"))
                                          for k in ("groups","rates","unavailable","discrepancies")}})
            _publish(self.directory/"routes.csv",csv_file.getvalue().encode())
            summary = dict(v=1, workflow_id=self.id, kind=self.kind, start_utc=self.started,
                finished_utc=utc(), elapsed_ms=int((time.monotonic()-self.start)*1000),
                revision=self.revision, dirty=self.dirty,outcome=self.outcome,recording_health=self.health,
                complete=False if self.health != "available" else None,
                publication="requires_verified_receipt", completion_receipt=RECEIPT,
                stages=self.stages, stage_coverage=_stage_coverage(self.kind, self.stages),
                measurement_boundaries=MEASUREMENT_BOUNDARIES, unavailable_measurements=UNAVAILABLE_MEASUREMENTS,
                routes=routes,projection=self.projection,
                stream_fsync_and_csv_publication_ms=round((time.monotonic()-started)*1000,3))
            _publish(self.directory/"summary.json",json.dumps(summary,allow_nan=False).encode())
            _sync_directory(self.directory)
            _sync_directory(self.directory.parent)
            if self.health == "available" and self.terminal_written:
                # The receipt only attests to files already synced above.
                # Losing its directory entry after interruption is conservative.
                receipt = dict(
                    v=1, workflow_id=self.id, last_seq=self.seq,
                    events_sha256=self.digest.hexdigest(),
                    reports={name: _digest_file(self.directory / name, SUMMARY_LIMIT) for name in REPORTS},
                )
                _publish(self.directory / RECEIPT, json.dumps(receipt).encode())
            if self.kind == "daily":
                try:
                    self._publish_consolidated()
                except Exception as error:
                    self.consolidated_publication = "failed"
                    self.problem = _reason(error)
            self.publication_ms = (time.monotonic()-started)*1000
            return f"Workflow recording {self.health}. Summary saved to {self.directory / 'summary.json'}"
        except Exception as error:
            self.health = "degraded"
            self.problem = _reason(error)
            return "Workflow recording degraded. Complete durable summary unavailable."
        finally:
            try:
                if not self.stream.closed:
                    self.stream.close()
            except OSError:
                self.health = "degraded"

    def _publish_consolidated(self):
        """The recorder's final report. With the step files (J-07) it goes into 14-finish, without the
        candidate lines that each step's file already holds; without them it is saved as workflow.log."""
        from src.workflow_diagnostics import consolidated_log, consolidated_parts
        finished = utc()
        content = consolidated_log(self, finished)
        if self.journal is not None:
            before, _, after = consolidated_parts(self, finished)
            rows = ["The recorder's final report follows (stage coverage and counters).",
                    *(row for row in (*before, *after) if row.strip())]
            if any(self.journal.line("14-finish", row) is None for row in rows):
                raise OSError(self.journal.problems[-1] if self.journal.problems else "14-finish could not be written")
        else:
            _publish_parts(self.directory, "workflow", content)
            _sync_directory(self.directory)
        self.consolidated_log = content
        self.consolidated_publication = "published"

    def save_log(self, name, lines):
        """Save one step's full log in the run folder. With the step files (J-07) its lines are already
        there, written while the run worked. A failure is noted and never fails the run."""
        if self.directory is None or self.journal is not None:
            return
        try:
            _publish_parts(self.directory, name, fit_log((), list(lines)))
        except Exception as error:
            self.log_problems[name] = _reason(error)


def save_run_log(name, lines):
    run = CURRENT.get()
    if run is not None:
        run.save_log(name, lines)


def observe(callback, *args, **kwargs):
    """Failure isolation for observers at business logic boundaries."""
    if callback is not None:
        try:
            return callback(*args,**kwargs)
        except Exception:
            run = CURRENT.get()
            if run is not None:
                run.health = "degraded"
    return None


def observe_recording(callback, *args, **kwargs):
    """Collect optional diagnostics only while the recorder can accept them."""
    run = CURRENT.get()
    if run is not None and run.health == "available":
        return observe(callback, *args, **kwargs)
    return None


@contextmanager
def bind(workflow):
    token = CURRENT.set(workflow)
    try:
        yield
    finally:
        CURRENT.reset(token)


def stage(name):
    def decorate(function):
        @wraps(function)
        def wrapped(*args,observer=None,**kwargs):
            run = observer or CURRENT.get()
            if run is None:
                return function(*args,**kwargs)
            binding = CURRENT.set(run)
            stage_binding = CURRENT_STAGE.set(name)
            start = time.monotonic()
            run.event("stage_started",stage=name)
            try:
                result = function(*args,**kwargs)
            except BaseException as error:
                outcome = "failed" if isinstance(error, Exception) else "interrupted"
                run.note_outcome(outcome)
                run.event("stage_finished", stage=name, outcome=outcome, metrics={})
                raise
            else:
                def completed():
                    metrics = {key:getattr(result,key) for key in STAGE_FIELDS
                               if type(getattr(result,key,None)) is int}
                    for key in ("quota_exhausted", "stopped_for_time_budget"):
                        if hasattr(result, key):
                            metrics[key] = int(bool(getattr(result, key)))
                    metrics["elapsed_ms"] = int((time.monotonic()-start)*1000)
                    for source, values in getattr(result,"source_outcomes",{}).items():
                        run.event("source_outcome",stage=name,source=source if source in SOURCES else "other",
                                  metrics={k:v for k,v in values.items() if k in STAGE_FIELDS})
                    outcome = "partial" if any(metrics.get(key, 0) for key in
                                               ("persistence_error", "jobs_failed", "failed",
                                                "quota_exhausted", "stopped_for_time_budget", "queue_incomplete")) else "completed"
                    run.note_outcome(outcome)
                    run.event("stage_finished", stage=name, outcome=outcome, metrics=metrics)
                observe(completed)
                return result
            finally:
                CURRENT_STAGE.reset(stage_binding)
                CURRENT.reset(binding)
        return wrapped
    return decorate


def stage_counts(name, **metrics):
    run = CURRENT.get()
    if run is not None:
        run.event("stage_counts", stage=name, metrics=metrics)


def configured_ingestion_sources(sources):
    run = CURRENT.get()
    if run is not None and run.health == "available":
        observe(lambda: run.event("ingestion_configured", sources=sorted({
            source["source_id"] if source["source_id"] in SOURCES else "other" for source in sources
        })))


def cli(kind):
    def decorate(function):
        @wraps(function)
        def wrapped(*args,**kwargs):
            from src import code_version
            code_version.startup()          # the command starts: its commit and code files (J-07 addition)
            run = Workflow(kind)
            binding = CURRENT.set(run)
            try:
                return function(*args,**kwargs)
            except BaseException as error:
                run.outcome = "interrupted" if isinstance(error, KeyboardInterrupt) else "failed"
                raise
            finally:
                CURRENT.reset(binding)
                print(run.finish())
        return wrapped
    return decorate
