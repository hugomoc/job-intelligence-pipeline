"""Offline acceptance tests for OBS-1. Never connect to a live mailbox or database."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.message import EmailMessage
import json
import os
from pathlib import Path
import uuid

import pytest

from src import database, ingest_all, ingestion_projection, workflow_observability as obs
from src.connectors import yahoo_imap
from src.ingestion_observer import ParserDiagnostics
from src.test_p5b_duplicate_identity import isolated_db, RESUME, seed_record, save_proven, admit_board, GH, BOARD, COMPANY
from src.repositories import recommendation_repository as repo
from src.scoring_run_repository import initialize_scoring_run_table

SOURCE = dict(source_id="linkedin", source_name="LinkedIn", mailbox_folder="jobs/Linkedin")
SECRET = "sensitive-content-for-redaction"
PASSWORD = "mailbox-password-never-written"


@pytest.fixture
def root(tmp_path, monkeypatch):
    destination = tmp_path/"telemetry"
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(destination))
    monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED","1")
    return destination


def fixture_mail(n):
    mail = EmailMessage()
    mail["Subject"] = SECRET
    mail["Message-ID"] = f"<msg{n}@fixture.invalid>"
    mail["From"] = "sender@fixture.invalid"
    mail["Date"] = "Sat, 05 Dec 2026 09:00:00 -0800"
    mail.set_content(f"fixture {n} {SECRET}")
    return mail.as_bytes()


class Mailbox:
    calls = None

    def __init__(self,*args,**kwargs):
        self.calls.append(("connect",))

    def __enter__(self):
        return self

    def __exit__(self,*args):
        pass

    def login(self,*args):
        self.calls.append(("login",))

    def select(self,folder,readonly):
        self.calls.append(("select",folder,readonly))
        return ("NO",[]) if folder=="absent" else ("OK",[])

    def search(self,*args):
        self.calls.append(("search",*args))
        return "OK",[b"1 2 3 4 5"]

    def fetch(self,number,fields):
        self.calls.append(("fetch",number,fields))
        # P15 revision 3: an IMAP FETCH answer names the UID it belongs to.
        return "OK",[(number+b" (UID "+number+b" RFC822 {1}",fixture_mail(int(number)))]

    def uid(self,command,*args):
        # P15: UID SEARCH/FETCH; in this fixture UIDs equal sequence numbers.
        return self.search(*args) if command.upper()=="SEARCH" else self.fetch(*args)


def posting(n):
    return dict(source="linkedin",title="Data Engineer",company_name=SECRET,location="Remote",
                source_job_id=str(n),apply_url=f"https://www.linkedin.com/jobs/view/{n}/?ref={SECRET}")


def parser(message):
    n = int(message["email_message_id"][4])
    if n == 2:
        return []
    if n == 3:
        raise ValueError(SECRET)
    if n == 4:
        return [posting(98),posting(99)]
    return [posting(99),posting(99)]


def test_mailbox_calls_persistence_projection_and_redaction(root,isolated_db,monkeypatch):
    initialize_scoring_run_table()
    monkeypatch.setattr(yahoo_imap.imaplib,"IMAP4_SSL",Mailbox)
    monkeypatch.setattr(yahoo_imap,"load_credentials",lambda **kw: ("somebody@fixture.invalid",PASSWORD))
    monkeypatch.setitem(ingest_all.PARSERS,"linkedin",parser)
    source = dict(SOURCE,email_limit=4)
    from shutil import copyfile
    original = database.DATABASE_PATH
    off = original.with_name("baseline-copy.duckdb")
    copyfile(original,off)
    monkeypatch.setattr(database,"DATABASE_PATH",off)
    Mailbox.calls = []
    expected = ingest_all.ingest_source(source)
    baseline_calls = Mailbox.calls
    monkeypatch.setattr(database,"DATABASE_PATH",original)
    Mailbox.calls = []
    run = obs.Workflow("daily")
    with obs.bind(run):
        assert ingest_all.ingest_source(source)==expected==(3,1,0)
    assert Mailbox.calls == baseline_calls
    # P15: headers for every eligible message, bodies only for the newest 4 (diagnostic cap).
    assert len([c for c in baseline_calls if c[0]=="fetch" and c[2]==yahoo_imap.HEADER_FETCH_ITEMS])==5
    assert len([c for c in baseline_calls if c[0]=="fetch" and c[2]==yahoo_imap.BODY_FETCH_ITEMS])==4
    run.finish(ui=True,resume=RESUME)
    summary = json.loads((run.directory/"summary.json").read_text())
    assert summary["recording_health"]=="available"
    assert summary["projection"]["status"]=="complete", summary["projection"]
    route, = summary["routes"]
    counts = route["metrics"]
    assert (counts["matches"],counts["selected"],counts["outside_limit"])==(5,4,1)
    assert (counts["zero_output"],counts["parser_exceptions"],counts["committed"],counts["existing"])==(1,1,3,1)
    assert route["unclassified"]==4 and route["confirmed_job"]==0
    assert route["groups"]["exact"]==2 and route["groups"]["broad"]==2
    rate = route["rates"]["parser_positive_to_broad"]
    assert (rate["numerator"],rate["denominator"])==(2,2)
    assert route["rates"]["confirmed_job_to_broad"]["denominator"] is None
    assert list(run.directory.glob("*.csv"))
    import zipfile
    for f in run.directory.iterdir():
        assert f.stat().st_mode & 0o777 == 0o600
        if f.suffix == ".zip":            # J-07: the zip of all logs holds the same files
            with zipfile.ZipFile(f) as archive:
                values = {name: archive.read(name).decode() for name in archive.namelist()}
        else:
            values = {f.name: f.read_text()}
        for name, value in values.items():
            # Never anywhere: the password, an email address, a job's link with its tracking part.
            assert PASSWORD not in value and "fixture.invalid" not in value and "linkedin.com/" not in value
            # J-07: the step files name the email's subject, the job's company and an error's message;
            # the event stream and the reports still never do.
            if not name.endswith(".log"):
                assert SECRET not in value, name
    events,status = obs.read_prefix(run.directory/"events.jsonl")
    assert status=="complete" and all(e["workflow_id"]==run.id for e in events)


def test_stages_and_ledger_share_workflow(root):
    run = obs.Workflow("daily")
    ledger = uuid.uuid4().hex
    @obs.stage("scoring")
    def inner():
        obs.CURRENT.get().event("stage_id",stage="scoring",ledger_id=ledger)
        return 17
    @obs.stage("backlog")
    def outer():
        return inner()
    assert outer(observer=run)==17
    run.finish()
    ev,status = obs.read_prefix(run.directory/"events.jsonl")
    assert status=="complete"
    assert {e["workflow_id"] for e in ev}=={run.id}
    assert any(e.get("ledger_id")==ledger for e in ev)


def test_scoped_markers_and_partial_commit(root,isolated_db,monkeypatch):
    from src.test_ingestion_persistence_boundaries import message
    msg = message(1)
    monkeypatch.setattr(ingest_all,"read_messages",lambda **kw:[msg])
    monkeypatch.setitem(ingest_all.PARSERS,"linkedin",lambda m:[posting(1),dict(posting(2),title=None)])
    run = obs.Workflow("ingestion")
    with obs.bind(run), pytest.raises(Exception,match="title"):
        ingest_all.ingest_source(SOURCE)
    assert database.get_processed_email_count()==0
    assert len(database.get_raw_jobs())==1
    monkeypatch.setitem(ingest_all.PARSERS,"linkedin",lambda m:[posting(1),posting(2)])
    with obs.bind(run):
        assert ingest_all.ingest_source(dict(SOURCE,username_env="ALTERNATE"))==(1,1,0)
        assert ingest_all.ingest_source(dict(SOURCE,username_env="THIRD"))==(0,0,1)
    assert len(run.messages)==3
    links = list(run.links.values())
    assert all(len(x)==1 for x in links)
    run.finish()
    metrics = [r["metrics"] for r in run.routes.values()]
    assert [r.get("committed",0) for r in metrics]==[1,1,0]
    assert metrics[0]["write_failed"]==1


def test_marker_failure_after_commit_and_existing_only_retry(root,isolated_db,monkeypatch):
    from src.test_ingestion_persistence_boundaries import message
    monkeypatch.setattr(ingest_all,"read_messages",lambda **kw:[message(1)])
    monkeypatch.setitem(ingest_all.PARSERS,"linkedin",lambda m:[posting(1)])
    run = obs.Workflow("ingestion")
    def fail(**kw):
        raise OSError(SECRET)
    with obs.bind(run),monkeypatch.context() as patch:
        patch.setattr(ingest_all,"mark_email_processed",fail)
        with pytest.raises(OSError):
            ingest_all.ingest_source(SOURCE)
    retry = obs.Workflow("ingestion")
    with obs.bind(retry):
        assert ingest_all.ingest_source(SOURCE)==(0,1,0)
    run.finish()
    retry.finish()
    metrics = next(iter(run.routes.values()))["metrics"]
    assert metrics["marker_failures"]==metrics["committed"]==1
    assert not retry.links
    assert next(iter(retry.routes.values()))["metrics"]["marker_completed"]==1


@pytest.mark.parametrize("kind",["serialization","event_limit","stream_limit","disk_full","fsync","publish"])
def test_fail_open_preserves_business_writes(root,isolated_db,monkeypatch,kind):
    from src.test_ingestion_persistence_boundaries import message
    monkeypatch.setattr(ingest_all,"read_messages",lambda **kw:[message(1)])
    monkeypatch.setitem(ingest_all.PARSERS,"linkedin",lambda m:[posting(1)])
    run = obs.Workflow("ingestion")
    with obs.bind(run),monkeypatch.context() as patch:
        if kind=="serialization":
            run.event("workflow_started",kind=SECRET)
        elif kind=="event_limit":
            patch.setattr(obs,"EVENT_LIMIT",20)
        elif kind=="stream_limit":
            patch.setattr(obs,"STREAM_LIMIT",run.size+10)
        elif kind=="disk_full":
            def write_error(*args):
                raise OSError(28,SECRET)
            patch.setattr(run.stream,'write',write_error)
        elif kind in {"fsync","publish"}:
            def fail(*args):
                raise OSError(SECRET)
            patch.setattr(obs.os,"fsync" if kind=="fsync" else "replace",fail)
        assert ingest_all.ingest_source(SOURCE)==(1,0,0)
        status = run.finish()
    if kind=="stream_limit":
        # J-07: a full events.jsonl goes on in events.part2.jsonl; nothing is lost and readers read every part.
        assert run.health=="available" and (run.directory/"events.part2.jsonl").exists()
        assert obs.read_prefix(run.directory/"events.jsonl")[1]=="complete"
    else:
        assert run.health=="degraded" and "degraded" in status
    assert len(database.get_raw_jobs())==database.get_processed_email_count()==1
    assert SECRET not in (run.directory/"events.jsonl").read_text()


def test_prefix_and_concurrent_installation(root):
    def task(i):
        run=obs.Workflow("ingestion")
        assert run.health=="available"
        run.finish()
        return run
    with ThreadPoolExecutor(max_workers=4) as pool:
        runs=list(pool.map(task,range(8)))
    assert len({run.id for run in runs})==8
    assert len({run.key for run in runs})==1
    path=runs[0].directory/"events.jsonl"
    lines=path.read_bytes().splitlines(keepends=True)
    for damaged in (lines[0]+lines[-1][:-5],lines[0]+lines[0],lines[-1]):
        path.write_bytes(damaged)
        assert obs.read_prefix(path)[1]=="partial"
    path.write_bytes(lines[0])
    prefix,status=obs.read_prefix(path)
    assert status=="unfinished" and all(e["event"]!="workflow_finished" for e in prefix)


def test_invalid_root_and_key(root,monkeypatch):
    run=obs.Workflow("daily")
    run.finish()
    (root/"key-v1").unlink()
    assert obs.Workflow("daily").health=="unavailable"
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR",str(obs.REPO/".observability"))
    assert obs.Workflow("daily").health=="unavailable"
    monkeypatch.delenv("JOB_OBSERVABILITY_DIR")
    assert obs.Workflow("daily").health=="unavailable"


def test_disabled_missing_credentials_and_absent_parser(root,monkeypatch):
    from src.config_loader import load_sources
    monkeypatch.setattr("src.config_loader.load_yaml",lambda name:{"sources":[dict(SOURCE,enabled=False)]})
    def absent(**kwargs):
        raise ValueError(SECRET)
    monkeypatch.setattr(yahoo_imap,"load_credentials",absent)
    run=obs.Workflow("daily")
    with obs.bind(run):
        assert not load_sources()
        assert ingest_all.ingest_source(dict(SOURCE,username_env="SECOND"))==(0,0,0)
        assert ingest_all.ingest_source(dict(SOURCE,source_id="other"))==(0,0,0)
    run.finish()
    assert {r["outcome"] for r in run.routes.values()}=={"disabled","missing_credentials","parser_unavailable"}
    assert all("matches" not in r["metrics"] for r in run.routes.values())


def test_conflicted_members_do_not_inherit_other_members_status(root,isolated_db):
    initialize_scoring_run_table()
    for key in ("a","b","c"):
        seed_record(key,source_id="same")
    repo.update_application_status("a","applied")
    repo.update_application_status("b","removed")
    run=obs.Workflow("daily")
    run.links={key:{key} for key in ("a","b","c")}
    assert ingestion_projection.project(run,RESUME,True)["status"]=="complete"
    assert run.projected["a"]["applied"] and run.projected["b"]["removed"]
    assert run.projected["c"]["broad"]
    assert all(v["conflict"] for v in run.projected.values())
    run.finish()


# P15: email_limit is an explicit diagnostic cap (newest N); a negative value is ignored.
@pytest.mark.parametrize(("limit","available"),[(0,0),(-2,5),(10,5)])
def test_limit_semantics_and_empty_search(root,isolated_db,monkeypatch,limit,available):
    class Empty(Mailbox):
        def search(self,*args):
            return "OK",[b""]
    monkeypatch.setattr(yahoo_imap, "load_credentials",lambda **kw:("alias","password"))
    monkeypatch.setattr(yahoo_imap.imaplib,"IMAP4_SSL",Mailbox)
    Mailbox.calls=[]
    monkeypatch.setitem(ingest_all.PARSERS,"linkedin",lambda m:[])
    run=obs.Workflow("ingestion")
    with obs.bind(run):
        ingest_all.ingest_source(dict(SOURCE,email_limit=limit))
        monkeypatch.setattr(yahoo_imap.imaplib,"IMAP4_SSL",Empty)
        ingest_all.ingest_source(dict(SOURCE,username_env="EMPTY"))
    rows=list(run.routes.values())
    assert rows[0]["metrics"]["selected"] == available
    assert rows[1]["outcome"] == "empty_search"
    run.finish()


def test_failures_after_fetch_and_diagnostics(root,isolated_db,monkeypatch):
    class Failing(Mailbox):
        def fetch(self,number,fields):
            if number==b"2":
                return "NO",[]
            return super().fetch(number,fields)
    Mailbox.calls=[]
    monkeypatch.setattr(yahoo_imap.imaplib,"IMAP4_SSL",Failing)
    monkeypatch.setattr(yahoo_imap,"load_credentials",lambda **kw:("alias","password"))
    class Diagnosed:
        def __call__(self,m):
            return [posting(12)] if m["email_message_id"].startswith("<msg5") else []
        def observability_diagnostics(self,m,jobs):
            if jobs:
                return ParserDiagnostics("confirmed_job",2,1)
            return ParserDiagnostics("confirmed_non_job",0,0)
    monkeypatch.setitem(ingest_all.PARSERS,"linkedin",Diagnosed())
    run=obs.Workflow("daily")
    with obs.bind(run):
        ingest_all.ingest_source(SOURCE)
        ingest_all.ingest_source(dict(SOURCE,mailbox_folder="absent"))
    run.finish()
    r,missing=run.routes.values()
    assert r["metrics"]["fetch_failures"]==1 and r["metrics"]["examined"]==4
    assert missing["outcome"]=="folder_failed"
    assert (r["confirmed_job"],r["confirmed_non_job"],r["identifiable_cards"],r["rejected_cards"])==(1,3,2,1)
    assert r["rates"]["confirmed_job_to_observations"]["fraction"]==1
    assert "partial_extraction" in r["discrepancies"]


def test_cross_route_union_and_projection_at_fixed_clock(root,isolated_db):
    from src.test_p5b_duplicate_identity import GH_ALIAS, OTHER_BOARD, OTHER_GH, OTHER_COMPANY
    from src.ui.job_visibility import classify_job_review_bucket
    from src.actionability import settings
    from src.ingestion_observer import Route
    initialize_scoring_run_table()
    first=admit_board(BOARD,COMPANY)
    second=admit_board(OTHER_BOARD,OTHER_COMPANY)
    save_proven("one",GH,first,source_id="100")
    save_proven("same",GH_ALIAS,first,source="wellfound",source_id="200")
    save_proven("independent",OTHER_GH,second,source_id="300")
    run=obs.Workflow("daily")
    a=Route(run,SOURCE,True)
    b=Route(run,dict(SOURCE,source_id="wellfound",mailbox_folder="jobs/Wellfound"),True)
    for r,keys in ((a,("one","independent")),(b,("same",))):
        r.begin({"email_message_id":""})
        r.message("positive",positive=1)
        for key in keys:
            r.row("committed",key)
        r.finish("completed")
    run.finish(resume=RESUME,ui=True)
    assert run.projection["status"]=="complete",run.projection
    union=run.projection["union"]
    assert union["groups"]["exact"]==union["groups"]["ui"]==2
    assert sum(r["groups"]["ui"] for r in run.routes.values())==3
    clock=datetime.fromisoformat(run.projection["as_of"])
    selected=repo.prepare_job_display(repo.load_all_jobs(RESUME,for_session_snapshot=True))
    new=[job for job in selected if job["application_status"]=="new"]
    assert union["groups"]["broad"]==len(new)
    assert union["groups"]["default"]==sum(classify_job_review_bucket(j,settings(),clock)!="low_fit" for j in new)


def test_date_filtered_hidden_and_pending_overlap():
    from src.actionability import settings
    from src.ui.date_filters import pacific_date
    now=datetime(2026,12,5,12,tzinfo=timezone.utc)
    day=pacific_date(now)
    def row(key,dated):
        return dict(record_key=key,exact_posting_key=key,source="linkedin",sent_at=dated,
                    title="Data Engineer",title_classification="STRONG_MATCH",application_status="new")
    recent,old,hidden=row("recent",now),row("old",None),row("hidden",now)
    hidden["_snapshot_new_admitted"] = False
    rows=[recent,old,hidden]
    memberships=[(j["record_key"],j["exact_posting_key"],j["exact_posting_key"],False,None,"linkedin","1") for j in rows]
    data=ingestion_projection.evaluate(rows,[recent,old],{"recent"},memberships,
        {j["record_key"]:{"one_message"} for j in rows},day,day,True,settings(),now)["one_message"]
    assert len(data["exact"])==3
    assert len(data["hidden"])==len(data["pending"])==len(data["default"])==1
    assert len(data["broad"])==2 and data["pending"]<=data["broad"]


def test_projection_unavailable_is_explicit(root,isolated_db,monkeypatch):
    from src.ingestion_observer import Route
    run=obs.Workflow("daily")
    route=Route(run,SOURCE,True)
    route.begin({})
    route.message("positive",positive=1)
    route.row("committed","abc")
    route.finish("completed")
    def denied(*args):
        raise OSError(SECRET)
    monkeypatch.setattr(ingestion_projection,"project",denied)
    run.finish()
    assert run.projection["status"]=="unavailable"
    rate=run.projection["union"]["rates"]["parser_positive_to_broad"]
    assert rate["denominator"]==1 and rate["numerator"] is None and rate["coverage"]=="unknown"


@pytest.mark.parametrize("corrupt", [
    lambda event: {**event, "subject": SECRET},
    lambda event: {**event, "metrics": {"connected": SECRET}},
    lambda event: {**event, "metrics": {"password": 1}},
    lambda event: {**event, "metrics": {"connected": True}},
    lambda event: {**event, "route": "private@example.invalid"},
    lambda event: {key: value for key, value in event.items() if key != "metrics"},
    lambda event: {**event, "seq": float(event["seq"])},
    lambda event: {**event, "utc": SECRET},
])
def test_recovery_stops_before_invalid_payload(root, corrupt):
    from src.ingestion_observer import Route

    run = obs.Workflow("ingestion")
    route = Route(run, SOURCE, True)
    route.metric(connected=1)
    run.finish()
    path = run.directory / "events.jsonl"
    lines = path.read_bytes().splitlines(keepends=True)
    original = json.loads(lines[2])
    assert original["event"] == "route_scan"
    lines[2] = (json.dumps(corrupt(original)) + "\n").encode()
    path.write_bytes(b"".join(lines))

    events, status = obs.read_prefix(path)
    assert status == "partial"
    assert [event["event"] for event in events] == ["workflow_started", "route_started"]
    assert SECRET not in json.dumps(events)


def test_recover_measured_prefix_without_inventing_outcomes(root):
    from src.ingestion_observer import Route

    run = obs.Workflow("ingestion")
    route = Route(run, SOURCE, True)
    route.metric(matches=8, selected=4)
    route.begin({})
    route.message("positive", positive=1)
    route.row("committed", SECRET)
    run.finish()
    path = run.directory / "events.jsonl"
    path.write_bytes(path.read_bytes()[:-7])

    recovered = obs.recover_summary(path)
    assert recovered["recording_status"] == "partial"
    assert recovered["outcome"] is None and recovered["finished_utc"] is None
    assert recovered["complete"] is False
    recovered_route, = recovered["routes"]
    assert recovered_route["metrics"]["committed"] == 1
    assert recovered_route["metrics"]["matches"] == 8
    assert "marker_completed" not in recovered_route["metrics"]
    assert recovered_route["rates"] is None
    assert recovered_route["metrics_coverage"] == "recorded_prefix"
    assert SECRET not in json.dumps(recovered)


@pytest.mark.parametrize("failure", ["flush", "fsync", "summary", "directory", "receipt"])
def test_finalization_failure_keeps_workflow_outcome_separate(root, monkeypatch, failure):
    run = obs.Workflow("ingestion")
    path = run.directory / "events.jsonl"
    if failure == "flush":
        monkeypatch.setattr(run.stream, "flush", lambda: _raise_finalization_failure())
    elif failure == "fsync":
        monkeypatch.setattr(obs.os, "fsync", lambda _: _raise_finalization_failure())
    elif failure == "directory":
        original_sync = obs.os.fsync

        def sync(fd):
            import stat
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                _raise_finalization_failure()
            return original_sync(fd)

        monkeypatch.setattr(obs.os, "fsync", sync)
    else:
        original_replace = obs.os.replace

        def replace(source, dest):
            if dest.name == ("summary.json" if failure == "summary" else "recording.json"):
                _raise_finalization_failure()
            return original_replace(source, dest)

        monkeypatch.setattr(obs.os, "replace", replace)

    assert "degraded" in run.finish()
    assert run.outcome == "completed" and run.health == "degraded"
    assert not (run.directory / "recording.json").exists()
    assert obs.read_prefix(path)[1] != "complete"
    recovered = obs.recover_summary(path)
    assert recovered["complete"] is False
    assert recovered["publication"] == "unconfirmed"
    events, _ = obs.read_prefix(path)
    expected_outcome = "completed" if events[-1]["event"] == "workflow_finished" else None
    assert recovered["outcome"] == expected_outcome
    if failure != "flush":
        assert expected_outcome == "completed"
    summary = run.directory / "summary.json"
    if summary.exists():
        assert json.loads(summary.read_text())["complete"] is not True
    assert SECRET not in json.dumps(recovered)


def _raise_finalization_failure():
    raise OSError(SECRET)


def test_recovery_checks_publication_receipt_and_preserves_events(root):
    run = obs.Workflow("ingestion")
    assert "available" in run.finish()
    path = run.directory / "events.jsonl"
    recovered = obs.recover_summary(path)
    assert recovered["complete"] is True
    assert recovered["outcome"] == "completed"
    assert recovered["publication"] == "published"
    (run.directory / "routes.csv").write_text("changed after publication\n")
    events, status = obs.read_prefix(path)
    assert status == "unconfirmed"
    assert events[-1]["outcome"] == "completed"


def test_writer_rejects_sensitive_fields_before_serialization(root):
    from src.ingestion_observer import Route

    run = obs.Workflow("ingestion")
    route = Route(run, SOURCE, True)
    run.event("route_scan", route=route.id, metrics={"matches": 1}, subject=SECRET)
    assert run.health == "degraded"
    run.finish()
    path = run.directory / "events.jsonl"
    assert SECRET not in path.read_text()
    assert obs.read_prefix(path)[1] == "unfinished"


def test_interruption_after_report_write_leaves_unconfirmed_recording(root, monkeypatch):
    run = obs.Workflow("ingestion")
    original_publish = obs._publish

    def publish(path, data):
        if path.name == "recording.json":
            raise KeyboardInterrupt
        original_publish(path, data)

    monkeypatch.setattr(obs, "_publish", publish)
    with pytest.raises(KeyboardInterrupt):
        run.finish()
    assert run.stream.closed
    recovered = obs.recover_summary(run.directory / "events.jsonl")
    assert recovered["outcome"] == "completed"
    assert recovered["recording_status"] == "unconfirmed"
    assert (run.directory / "summary.json").is_file()
    assert not (run.directory / "recording.json").exists()


def test_terminal_record_rejects_appended_event(root):
    run = obs.Workflow("ingestion")
    run.finish()
    path = run.directory / "events.jsonl"
    events, status = obs.read_prefix(path)
    assert status == "complete"
    extra = dict(events[-1], seq=events[-1]["seq"] + 1, event="stage_started", stage="ingestion")
    with path.open("ab") as stream:
        stream.write((json.dumps(extra) + "\n").encode())
    assert obs.read_prefix(path) == (events, "partial")


def test_recovery_rejects_duplicate_json_fields(root):
    run = obs.Workflow("ingestion")
    run.finish()
    path = run.directory / "events.jsonl"
    events, status = obs.read_prefix(path)
    assert status == "complete"
    lines = path.read_bytes().splitlines(keepends=True)
    lines[-1] = b'{"outcome":"private@example.invalid",' + lines[-1][1:]
    path.write_bytes(b"".join(lines))
    assert obs.read_prefix(path) == (events[:-1], "partial")


def test_duplicate_workflow_start_does_not_certify_recording(root):
    run = obs.Workflow("ingestion")
    run.event("workflow_started", kind="ingestion", revision=run.revision, dirty=run.dirty,
              recent_hidden=False)

    assert "degraded" in run.finish()
    assert not (run.directory / "recording.json").exists()
    events, status = obs.read_prefix(run.directory / "events.jsonl")
    assert [event["event"] for event in events] == ["workflow_started"]
    assert status == "unfinished"


def test_same_route_duplicate_message_id_cannot_inherit_committed_row(root, isolated_db, monkeypatch):
    original = dict(email_message_id="<duplicate@fixture.invalid>", subject="Fictional", message_id="1")
    other = dict(original, message_id="2")
    monkeypatch.setattr(ingest_all, "read_messages", lambda **kw: [original, other])
    # Reproduce retry after the original raw commit and before any visible marker.
    monkeypatch.setattr(ingest_all, "is_email_processed", lambda **kw: False)
    monkeypatch.setitem(ingest_all.PARSERS, "linkedin", lambda m: [posting(1), posting(1)])

    run = obs.Workflow("ingestion")
    with obs.bind(run):
        assert ingest_all.ingest_source(SOURCE) == (1, 3, 0)
    assert len(run.messages) == 2
    assert list(map(len, run.links.values())) == [1]
    metrics = next(iter(run.routes.values()))["metrics"]
    assert metrics["existing_linked"] == 1 and metrics["existing_untraceable"] == 2
    run.finish()
    events, _ = obs.read_prefix(run.directory / "events.jsonl")
    assert {e["basis"] for e in events if e["event"] == "message_started"} == {"run_local"}


@pytest.mark.parametrize("failure", ["connect_failed", "auth_failed", "search_failed", "mime_failed"])
def test_imap_failure_evidence_preserves_original_calls(root, monkeypatch, failure):
    def fail():
        raise yahoo_imap.imaplib.IMAP4.error(SECRET)

    class Failing(Mailbox):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if failure == "connect_failed":
                fail()

        def login(self, *args):
            super().login(*args)
            if failure == "auth_failed":
                fail()

        def search(self, *args):
            results = super().search(*args)
            return ("NO", []) if failure == "search_failed" else results

    monkeypatch.setattr(yahoo_imap.imaplib, "IMAP4_SSL", Failing)
    monkeypatch.setattr(yahoo_imap, "load_credentials", lambda **kw: ("fixture", "password"))
    if failure == "mime_failed":
        def malformed(body):
            raise ValueError(SECRET)
        monkeypatch.setattr(yahoo_imap, "message_from_bytes", malformed)
    Failing.calls = []
    expected = ingest_all.ingest_source(SOURCE)
    calls = Failing.calls
    Failing.calls = []

    run = obs.Workflow("ingestion")
    with obs.bind(run):
        assert ingest_all.ingest_source(SOURCE) == expected == (0, 0, 0)
    assert Failing.calls == calls
    run.finish()
    route, = run.routes.values()
    metrics = route["metrics"]
    # P15: an unparsable message no longer fails its folder; the folder is partial.
    assert route["outcome"] == ("partial" if failure == "mime_failed" else failure)
    assert "examined" not in metrics and "committed" not in metrics
    assert route["examined_distinct"] is None and route["traceable"] is None
    assert ("matches" in metrics) == (failure == "mime_failed")
    if failure == "mime_failed":
        assert metrics["mime_failures"] == metrics["mime_started"] == metrics["fetched"] == 5
        assert "normalized" not in metrics and metrics["selected"] == 0
    if failure == "auth_failed":
        assert metrics["connected"] == 1 and "authenticated" not in metrics


def test_returned_imap_metadata_uses_matching_sequence_and_explicit_zone(root, monkeypatch):
    class WithMetadata(Mailbox):
        untagged_responses = {"UIDVALIDITY": [b"77"]}

        def fetch(self, number, fields):
            self.calls.append(("fetch", number, fields))
            # P15: a UID FETCH answer carries the requested UID (nested FLAGS UID is ignored);
            # only message 5's own response carries an INTERNALDATE.
            response = (b'5 (FLAGS (UID 99) UID 5 INTERNALDATE " 5-Dec-2026 23:45:00 +0530" RFC822 {42}'
                        if number == b"5" else number + b' (UID ' + number + b' RFC822 {42}')
            return "OK", [(response, fixture_mail(int(number)))]

    WithMetadata.calls = []
    monkeypatch.setattr(yahoo_imap.imaplib, "IMAP4_SSL", WithMetadata)
    monkeypatch.setattr(yahoo_imap, "load_credentials", lambda **kw: ("fixture", "password"))
    monkeypatch.setattr(ingest_all, "is_email_processed", lambda **kw: True)
    run = obs.Workflow("ingestion")
    with obs.bind(run):
        assert ingest_all.ingest_source(dict(SOURCE, email_limit=2)) == (0, 0, 2)
    run.finish()
    route, = run.routes.values()
    events, _ = obs.read_prefix(run.directory / "events.jsonl")
    first, second = (e for e in events if e["event"] == "message_started")
    assert route["outcome"] == "limited_all_processed" and route["metrics"]["outside_limit"] == 3
    # P15: header-only inventory of every eligible message; processed ones need no body.
    since = "SINCE " + yahoo_imap.imap_since(ingest_all.ingestion_since(SOURCE))
    assert WithMetadata.calls == [
        ("connect",), ("login",), ("select", "jobs/Linkedin", True), ("search", None, since),
        *[("fetch", str(n).encode(), yahoo_imap.HEADER_FETCH_ITEMS) for n in range(1, 6)],
    ]
    # Each message is bound to its own UID; only 5's response carries a delivery
    # date (the newest, converted from +0530), and the nested FLAGS UID is ignored.
    by_message = {e["message"]: e for e in (first, second)}
    five = by_message[run.token("uid", route["route"], "fixture", "77", "5")]
    four = by_message[run.token("uid", route["route"], "fixture", "77", "4")]
    assert (first, second) == (four, five)
    assert five["delivery_date"] == "2026-12-05T18:15:00+00:00"
    assert five["sender_date"] == "2026-12-05T09:00:00-08:00"
    assert four["basis"] == "scoped_uid" and four["delivery_date"] is None
    assert route["metrics"]["delivery_known"] == 1


def test_unsupported_source_metrics_are_unknown_even_after_positive_parse(root, isolated_db, monkeypatch):
    mail = dict(email_message_id="<one@fixture.invalid>", subject="Fictional")
    monkeypatch.setattr(ingest_all, "read_messages", lambda **kw: [mail])
    monkeypatch.setitem(ingest_all.PARSERS, "other", lambda m: [posting(10)])
    run = obs.Workflow("ingestion")
    with obs.bind(run):
        assert ingest_all.ingest_source(dict(SOURCE, source_id="other")) == (1, 0, 0)
    run.finish()
    route, = run.routes.values()
    assert route["metrics"]["returned"] == route["metrics"]["handed_off"] == 1
    assert route["metrics"]["both"] == 1
    for field in ("native_id", "specific_url", "intermediary_only", "preliminary_identification"):
        assert field in route["unavailable"] and field not in route["metrics"]
    assert route["identifiable_cards"] is None and route["rejected_cards"] is None


def test_scoped_headers_and_local_fallbacks(root):
    from src.ingestion_observer import Route

    run = obs.Workflow("ingestion")
    mail = dict(email_message_id="<id@fixture.invalid>", mailbox_account="first@example.invalid")
    routes = [Route(run, config, True) for config in
              (SOURCE, dict(SOURCE, mailbox_folder="jobs/Archive"))]
    for route in routes:
        route.prepare([mail])
        route.begin(mail)
    other_account = dict(mail, mailbox_account="second@example.invalid")
    routes[0].prepare([other_account])
    routes[0].begin(other_account)
    for malformed in ("not-a-header", "", mail["email_message_id"]):
        other = dict(mail, email_message_id=malformed)
        routes[0].prepare([other])
        routes[0].begin(other)
    run.finish()
    events, _ = obs.read_prefix(run.directory / "events.jsonl")
    messages = [e for e in events if e["event"] == "message_started"]
    assert len({e["message"] for e in messages}) == 6
    assert [e["basis"] for e in messages] == ["scoped_header"] * 3 + ["run_local"] * 3


def test_all_selected_processed_requires_the_complete_selection(root, monkeypatch):
    class Selected(Mailbox):
        def fetch(self, number, fields):
            if number == b"1" and loses_response:
                self.calls.append(("fetch", number, fields))
                raise yahoo_imap.imaplib.IMAP4.error(SECRET)
            return super().fetch(number, fields)

    monkeypatch.setattr(yahoo_imap.imaplib, "IMAP4_SSL", Selected)
    monkeypatch.setattr(yahoo_imap, "load_credentials", lambda **kw: ("fixture", "password"))
    monkeypatch.setattr(ingest_all, "is_email_processed", lambda **kw: True)
    for loses_response, outcome in ((False, "all_processed"), (True, "partial")):
        Selected.calls = []
        run = obs.Workflow("ingestion")
        with obs.bind(run):
            # P15: one lost response no longer discards the folder's other messages.
            expected = (0, 0, 4 if loses_response else 5)
            assert ingest_all.ingest_source(dict(SOURCE, email_limit=10)) == expected
        run.finish()
        route, = run.routes.values()
        assert route["outcome"] == outcome
        assert route["metrics"]["fetch_attempts"] == 5
        assert route["metrics"]["selected"] == 5 - int(loses_response)
        assert route["metrics"]["fetch_failures"] == int(loses_response)
        assert route["metrics"]["marker_hits"] == 5 - int(loses_response)


def test_untraceable_existing_row_is_not_a_confirmed_visibility_miss(root):
    from src.ingestion_observer import Route

    run = obs.Workflow("ingestion")
    route = Route(run, SOURCE, True)
    route.begin({})
    route.message("positive", positive=1, returned=1, handed_off=1)
    route.row("existing", "historic-record")
    route.message("completed", marker_completed=1)
    route.finish("completed")
    run.projection = {"status": "complete", "default": "fresh_new_all_relevant"}
    ingestion_projection.accounting(run)

    rate = run.routes[route.id]["rates"]["parser_positive_to_broad"]
    assert not run.links
    assert rate["numerator"] == 0 and rate["denominator"] == 1
    assert rate["unknown_denominator"] == 0
    assert rate["unknown_outcome"] == 1 and rate["confirmed_negative"] == 0
    assert rate["coverage"] == "unknown" and rate["fraction"] is None


def test_conversion_preserves_cohorts_and_incomplete_global_coverage(root):
    from src.ingestion_observer import ParserDiagnostics, Route

    run = obs.Workflow("daily")
    route = Route(run, SOURCE, True)

    def begin(classification):
        route.begin({})
        route.diagnostics = ParserDiagnostics(classification)
        return route.message_id

    success = begin("confirmed_job")
    route.message("positive", positive=1, handed_off=2)
    route.row("committed", "visible")
    route.row("write_failed", "failed-record")
    route.message("failed")

    missed = begin("unclassified")
    route.message("positive", positive=1, handed_off=1)
    route.row("committed", "handled")
    route.message("completed")

    begin("confirmed_job")
    route.message("marker_hit", marker_hits=1)
    begin("confirmed_non_job")
    route.message("zero_output", zero_output=1)
    begin("unclassified")
    route.message("parser_exception", parser_exceptions=1)
    route.finish("completed")
    blocked = Route(run, dict(SOURCE, username_env="SECONDARY"), True)
    blocked.finish("auth_failed")
    run.projection = {"status": "complete", "default": "fresh_new_all_relevant"}
    run.projected = {
        success: {"observations": {"visible"}, "broad": {"one"}, "default": {"one"}},
        missed: {"observations": {"handled"}, "applied": {"two"}},
    }
    ingestion_projection.accounting(run)

    summary = run.routes[route.id]
    assert (summary["examined_distinct"], summary["confirmed_job"], summary["confirmed_non_job"],
            summary["unclassified"], summary["parser_positive"], summary["handed_to_persistence"],
            summary["traceable"]) == (5, 2, 1, 2, 2, 2, 2)
    confirmed = summary["rates"]["confirmed_job_to_broad"]
    assert (confirmed["numerator"], confirmed["denominator"], confirmed["unknown_denominator"],
            confirmed["unknown_outcome"]) == (1, 2, 2, 1)
    assert confirmed["coverage"] == "unknown" and confirmed["fraction"] is None
    assert confirmed["evaluated_subset"] == {"numerator": 1, "denominator": 1, "fraction": 1}
    traced = summary["rates"]["traceable_to_broad"]
    assert traced["coverage"] == "complete" and traced["fraction"] == 0.5
    assert traced["confirmed_negative"] == 1
    assert run.projection["union"]["rates"]["traceable_to_broad"]["coverage"] == "observed_subset"
    assert run.routes[blocked.id]["rates"]["traceable_to_broad"]["denominator"] is None


def test_missing_association_is_separate_from_confirmed_admission_exclusion():
    from src.actionability import settings

    now = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
    hidden = {"record_key": "a", "exact_posting_key": "identity-a", "_snapshot_new_admitted": False}
    links = {"a": {"mail"}, "b": {"mail"}, "c": {"mail"}}
    memberships = [
        ("a", "identity-a", "a", False, None, "linkedin", "1"),
        ("b", "identity-b", "b", False, None, "linkedin", "2"),
    ]
    result = ingestion_projection.evaluate([hidden], [], set(), memberships, links,
                                           now.date(), now.date(), True, settings(), now)["mail"]
    assert result["hidden"] == result["admission_excluded"] == {"a"}
    assert result["association_missing"] == {"b", "c"}


def test_cli_projection_requires_a_resume_and_does_not_guess_dates(root, isolated_db):
    initialize_scoring_run_table()
    seed_record("observation")
    run = obs.Workflow("ingestion")
    run.links = {"observation": {"mail"}}
    assert ingestion_projection.project(run, None, False)["reason"] == "missing_cli_resume"
    projected = ingestion_projection.project(run, RESUME, False)
    assert projected["status"] == "complete"
    assert projected["default"] == "unavailable" and projected["default_reason"] == "missing_cli_dates"
    assert projected["start_date"] is None and projected["end_date"] is None
    assert projected["resume"] == run.token("resume", RESUME)


@pytest.mark.parametrize(("label", "recent", "expected_stages"), [
    ("Ingest, enrich and score", False, ["ingestion", "enrichment", "enrichment_batch", "backlog", "scoring"]),
    ("Ingest emails", False, ["ingestion"]),
    ("Enrich descriptions", False, ["enrichment", "enrichment_batch"]),
    # P16: scoring alone never runs an enrichment stage; recent recovery only
    # plans its scope (read-only), inside the backlog stage.
    ("Score unscored jobs", True, ["backlog", "scoring"]),
])
def test_actual_ui_workflow_roots_correlate_stage_and_ledger(
    root, isolated_db, monkeypatch, label, recent, expected_stages,
):
    from src.score_backlog import BacklogSummary
    from src.ui import daily_workflow_service as service
    from streamlit.testing.v1 import AppTest

    initialize_scoring_run_table()
    monkeypatch.setattr(service, "load_sources", lambda: [])
    monkeypatch.setattr(service, "load_scoring_backlog_status",
                        lambda *args, **kw: service.ScoringBacklogStatus(RESUME, 0, 0, ()))
    plans = []

    def plan(**kw):
        if obs.CURRENT.get() is not None:
            plans.append(kw["recent_hidden_days"])
        return [], dict(runnable=0, fresh_description=0, eligible_deferred_retries=0,
                        employer_verification_pending=0, recovery_record_keys=())

    @obs.stage("scoring")
    def score(**kw):
        return BacklogSummary(resume_hash=RESUME, model_name="fixture", candidates_selected=0,
                              already_scored=2, scores_saved=0, jobs_failed=0,
                              gemini_scores_saved=0, openai_scores_saved=0,
                              quota_exhausted=False, dbt_was_run=False)

    monkeypatch.setattr(service, "load_daily_enrichment_plan", plan)
    monkeypatch.setattr(service, "score_backlog", score)
    monkeypatch.setattr("src.actionability.refresh_daily", lambda rows, guard=None: {"checks": 0})
    app = AppTest.from_file("streamlit_app.py", default_timeout=30)
    app.session_state["resume_hash"] = RESUME
    app.run()
    if recent:
        next(box for box in app.checkbox if box.label.startswith("Recover hidden jobs")).check().run()
    next(button for button in app.button if button.label == label).click().run()
    assert not app.exception, list(app.exception)
    directory, = root.glob("run-*")
    events, status = obs.read_prefix(directory / "events.jsonl")
    assert status == "complete" and len({event["workflow_id"] for event in events}) == 1
    actual = [e["stage"] for e in events if e["event"] == "stage_started"
              and e["stage"] not in {"jobs_display", "actionability"}]
    assert actual == expected_stages
    assert events[0]["recent_hidden"] is recent
    planned_scope = "enrichment" in expected_stages or (recent and label == "Score unscored jobs")
    assert plans == ([5 if recent else None] if planned_scope else [])
    if "scoring" in expected_stages:
        ledger, = (e["ledger_id"] for e in events if e["event"] == "stage_id")
        with database.get_connection() as conn:
            assert conn.execute("SELECT status FROM scoring_runs WHERE run_id = ?", [ledger]).fetchone() == ("completed",)
        recorded = next(e for e in events if e["event"] == "stage_finished" and e["stage"] == "scoring")
        assert recorded["metrics"]["already_scored"] == 2 and recorded["metrics"]["scores_saved"] == 0
        assert "assessment_requests" not in recorded["metrics"]


@pytest.mark.parametrize("where", ["resume_preparation", "ingestion", "enrichment", "scoring", "jobs_display", "publication"])
def test_actual_ui_failure_saves_outcome_and_does_not_certify_failed_publication(
    root, isolated_db, monkeypatch, where,
):
    from src.ui import candidate_identity
    from src.ui import daily_workflow_service as service
    from streamlit.testing.v1 import AppTest

    initialize_scoring_run_table()
    monkeypatch.setattr(service, "load_sources", lambda: [])
    monkeypatch.setattr(service, "load_scoring_backlog_status",
                        lambda *args, **kw: service.ScoringBacklogStatus(RESUME, 0, 0, ()))
    monkeypatch.setattr(service, "load_daily_enrichment_plan", lambda **kw: ([], dict(
        runnable=0, fresh_description=0, eligible_deferred_retries=0, employer_verification_pending=0,
        recovery_record_keys=(),
    )))
    monkeypatch.setattr("src.actionability.refresh_daily", lambda rows, guard=None: {"checks": 0})

    def fail(*args, **kw):
        raise RuntimeError("synthetic local failure")

    app = AppTest.from_file("streamlit_app.py", default_timeout=30)
    app.session_state["resume_hash"] = RESUME
    app.run()
    label = "Ingest, enrich and score"
    if where == "resume_preparation":
        monkeypatch.setattr(candidate_identity, "candidates", fail)
    elif where == "ingestion":
        monkeypatch.setattr(service, "load_sources", fail)
    elif where == "enrichment":
        monkeypatch.setattr(service, "load_daily_enrichment_plan", fail)
    elif where == "scoring":
        monkeypatch.setattr(service, "score_backlog", obs.stage("scoring")(fail))
    else:
        label = "Ingest emails"
        if where == "jobs_display":
            monkeypatch.setattr(repo, "load_all_jobs", fail)
        else:
            original = obs._publish

            def publish(path, data):
                if path.name == "summary.json":
                    fail()
                original(path, data)

            monkeypatch.setattr(obs, "_publish", publish)
    next(button for button in app.button if button.label == label).click().run()
    directory, = root.glob("run-*")
    recovered = obs.recover_summary(directory / "events.jsonl")
    if where == "publication":
        assert recovered["outcome"] == "completed" and recovered["publication"] == "unconfirmed"
        assert any("recording degraded" in item.value for item in app.warning)
    else:
        assert recovered["outcome"] == "failed" and recovered["publication"] == "published"
        assert recovered["stage_coverage"][where] == "failed"
        if where in {"resume_preparation", "ingestion", "enrichment"}:
            assert recovered["stage_coverage"]["scoring"] == "not_reached"


@pytest.mark.grouping_off
def test_fresh_default_projection_matches_streamlit_and_completed_run_date(root, isolated_db, monkeypatch):
    from src import actionability
    from src.scoring_run_repository import start_scoring_run
    from src.test_recommendation_repository import seed_resume_profile
    from src.ui import daily_workflow_service as service
    from streamlit.testing.v1 import AppTest

    selected_resume = "synthetic-selected-resume"
    seed_resume_profile(selected_resume)
    seed_record("on-date", source_id="111")
    seed_record("later", source_id="222")
    ledger = start_scoring_run(selected_resume, "ingest_enrich_score")
    with database.get_connection() as connection:
        connection.execute("""
            UPDATE raw_jobs SET email_date=CASE record_key
              WHEN 'on-date' THEN 'Fri, 04 Dec 2026 13:00:00 -0800'
              ELSE 'Sat, 05 Dec 2026 13:00:00 -0800' END
        """)
        connection.execute("""
            UPDATE scoring_runs SET status='completed',
                completed_at=TIMESTAMPTZ '2026-12-05T07:00:00+00:00' WHERE run_id=?
        """, [ledger])
    now = datetime(2026, 12, 6, 14, tzinfo=timezone.utc)
    monkeypatch.setattr(actionability, "now_utc", lambda: now)
    monkeypatch.setattr(service, "load_scoring_backlog_status",
                        lambda *args, **kw: service.ScoringBacklogStatus(selected_resume, 0, 0, ()))
    app = AppTest.from_file("streamlit_app.py", default_timeout=30)
    app.session_state["resume_hash"] = selected_resume
    app.run()
    next(b for b in app.button if b.label == "Show saved jobs").click().run()
    assert not app.exception, list(app.exception)
    assert any(item.value.startswith("1 jobs match filters.") for item in app.caption)

    run = obs.Workflow("ingestion")
    run.links = {"on-date": {"same-mail"}, "later": {"same-mail"}}
    projection = ingestion_projection.project(run, selected_resume, True, evaluation=(actionability.settings(), now))
    job_sets = run.projected["same-mail"]
    assert projection["start_date"] == projection["end_date"] == "2026-12-04"
    assert projection["evaluation_utc"] == now.isoformat()
    assert projection["resume"] == run.token("resume", selected_resume)
    assert len(job_sets["exact"]) == len(job_sets["broad"]) == 2
    assert len(job_sets["default"]) == len(job_sets["default_date_excluded"]) == 1


@pytest.mark.parametrize(("root_name", "stage_name"), [
    ("ingest_all", "ingestion"), ("enrich_jobs", "enrichment"), ("score_backlog", "scoring"),
])
def test_existing_standalone_cli_roots_have_one_workflow(root, isolated_db, monkeypatch, root_name, stage_name):
    from importlib import import_module
    import sys

    module = import_module(f"src.{root_name}")
    monkeypatch.setattr(sys, "argv", [root_name])
    if root_name == "ingest_all":
        monkeypatch.setattr(module, "load_sources", lambda: [])
    elif root_name == "enrich_jobs":
        monkeypatch.setattr(module, "load_jobs_to_enrich", lambda **kw: [])
    else:
        monkeypatch.setattr(module, "load_latest_resume_hash", lambda **kw: None)
        with pytest.raises(SystemExit) as error:
            module.main()
        assert error.value.code == 1
    if root_name != "score_backlog":
        module.main()
    directory, = root.glob("run-*")
    events, status = obs.read_prefix(directory / "events.jsonl")
    assert status == "complete"
    assert len({event["workflow_id"] for event in events}) == 1
    report = obs.recover_summary(directory / "events.jsonl")
    expected = "failed" if root_name == "score_backlog" else "completed"
    assert report["stage_coverage"][stage_name] == report["outcome"] == expected


def test_conversion_distinguishes_empty_known_cohort_and_lower_bound(root):
    from src.ingestion_observer import Route

    run = obs.Workflow("ingestion")
    route = Route(run, SOURCE, True)
    for index in range(2):
        route.begin({})
        route.message("positive", positive=1, handed_off=1)
        if index == 0:
            route.row("committed", "saved")
            seen = route.message_id
        else:
            route.row("existing", "historical")
        route.message("completed")
    route.finish("completed")
    empty = Route(run, dict(SOURCE, username_env="SECONDARY"), True)
    empty.metric(matches=0, selected=0)
    empty.finish("empty_search")
    run.projection = {"status": "complete", "default": "fresh_new_all_relevant"}
    run.projected = {seen: {"observations": {"saved"}, "broad": {"one"}}}
    ingestion_projection.accounting(run)

    rate = run.routes[route.id]["rates"]["parser_positive_to_broad"]
    assert rate["coverage"] == "lower_bound" and rate["fraction"] == 0.5
    assert rate["unknown_outcome"] == 1 and rate["unknown_denominator"] == 0
    empty_rate = run.routes[empty.id]["rates"]["parser_positive_to_broad"]
    assert empty_rate["coverage"] == "not_applicable"
    assert empty_rate["denominator"] == 0 and empty_rate["fraction"] is None

    run.health = "degraded"
    ingestion_projection.accounting(run)
    assert run.projection["union"]["rates"]["parser_positive_to_broad"]["fraction"] is None


def test_enrichment_telemetry_separates_processing_from_committed_transition(root):
    from src.test_daily_workflow_service import disposable_enrichment_database, run_partial_daily_batch

    run = obs.Workflow("enrichment")
    with disposable_enrichment_database(), obs.bind(run):
        run_partial_daily_batch()
    run.finish()
    events, status = obs.read_prefix(run.directory / "events.jsonl")
    assert status == "complete" and events[-1]["outcome"] == "partial"
    attempts = [event["metrics"] for event in events if event["event"] == "stage_counts"
                and event["stage"] == "enrichment_batch"]
    assert sum(metrics.get("attempts", 0) for metrics in attempts) == 2
    assert sum(metrics.get("committed_enrichment", 0) for metrics in attempts) == 1
    source = next(event for event in events if event["event"] == "source_outcome"
                  and event["stage"] == "enrichment_batch")
    assert source["metrics"]["newly_verified"] == 1
    assert source["metrics"]["newly_recovered_complete"] == source["metrics"]["descriptions_updated"] == 0


def test_failed_stage_outcome_survives_unavailable_event_writer(root):
    run = obs.Workflow("scoring")
    run.health = "degraded"

    @obs.stage("scoring")
    def score():
        raise RuntimeError("synthetic scoring failure")

    with obs.bind(run), pytest.raises(RuntimeError, match="synthetic scoring failure"):
        score()
    assert run.outcome == "failed"
    assert "degraded" in run.finish()
    report = json.loads((run.directory / "summary.json").read_text())
    assert report["outcome"] == "failed" and report["complete"] is False
    assert not (run.directory / "recording.json").exists()


def test_group_counts_distinguish_unavailable_and_observed_empty_routes(root):
    from src.ingestion_observer import Route

    run = obs.Workflow("ingestion")
    for source, outcome, enabled in (
        ("linkedin", "empty_search", True),
        ("glassdoor", "auth_failed", True),
        ("jobright", "disabled", False),
    ):
        route = Route(run, dict(SOURCE, source_id=source, enabled=enabled), True)
        if outcome == "empty_search":
            route.metric(matches=0, selected=0)
        route.finish(outcome)
    run.projection = {"status": "complete", "default": "fresh_new_all_relevant"}
    ingestion_projection.accounting(run)
    results = {route["source"]: route for route in run.routes.values()}
    assert set(results["linkedin"]["groups"].values()) == {0}
    assert results["linkedin"]["rates"]["traceable_to_broad"]["coverage"] == "not_applicable"
    for source, expected in (("glassdoor", "auth_failed"), ("jobright", "disabled")):
        route = results[source]
        assert route["outcome"] == expected
        assert set(route["groups"].values()) == {None}
        assert route["rates"]["traceable_to_broad"]["coverage"] == "stage_not_reached"
    assert run.projection["union"]["unmeasured_enabled_routes"] == 1
    assert run.projection["union"]["excluded_disabled_routes"] == 1


def test_broad_only_projection_leaves_all_default_counts_unknown(root):
    from src.ingestion_observer import Route

    run = obs.Workflow("ingestion")
    route = Route(run, SOURCE, True)
    route.begin({})
    route.message("positive", positive=1, handed_off=1)
    route.row("committed", "synthetic-record")
    route.message("completed")
    route.finish("completed")
    run.projection = {"status": "complete", "default": "unavailable", "default_reason": "missing_cli_dates"}
    run.projected = {route.message_id: {"observations": {"synthetic-record"}, "broad": {"synthetic-group"}}}
    ingestion_projection.accounting(run)
    for groups in (run.routes[route.id]["groups"], run.projection["union"]["groups"]):
        assert groups["broad"] == 1
        for name in ("default", "default_title_excluded", "default_date_excluded", "default_review_excluded"):
            assert groups[name] is None


def test_ingestion_abort_leaves_later_configured_route_unmeasured(root, monkeypatch):
    from src.ingestion_observer import Route
    from src.ui import daily_workflow_service as service

    run = obs.Workflow("daily")
    routes = [SOURCE, dict(SOURCE, source_id="glassdoor"), dict(SOURCE, source_id="jobright")]
    monkeypatch.setattr(service, "load_sources", lambda: routes)
    attempted = []

    def ingest(source, **kwargs):
        attempted.append(source["source_id"])
        if len(attempted) == 2:
            raise RuntimeError("synthetic early ingestion failure")
        route = Route(run, source, True)
        route.metric(matches=0, selected=0)
        route.finish("empty_search")
        return 0, 0, 0

    monkeypatch.setattr(service, "ingest_source", ingest)
    with obs.bind(run), pytest.raises(service.DailyWorkflowError):
        service.run_email_ingestion()
    run.finish()
    assert attempted == ["linkedin", "glassdoor"]
    assert {route["source"] for route in run.routes.values()} == {"linkedin"}
    union = run.projection["union"]
    assert union["coverage"] == "partial"
    assert union["unmeasured_enabled_routes"] is None
    assert union["rates"]["traceable_to_broad"]["coverage"] == "unknown"


def test_projection_uses_one_read_transaction_and_batched_association_pass(root, isolated_db, monkeypatch):
    initialize_scoring_run_table()
    for key in ("first", "second", "third"):
        seed_record(key)
    connect = ingestion_projection.duckdb.connect
    traces = []

    class TracedConnection:
        def __init__(self, connection, trace):
            self.connection = connection
            self.trace = trace

        def __enter__(self):
            self.connection.__enter__()
            return self

        def __exit__(self, *exc):
            return self.connection.__exit__(*exc)

        def __getattr__(self, key):
            return getattr(self.connection, key)

        def execute(self, statement, *args, **kwargs):
            self.trace.append(" ".join(statement.lower().split()))
            return self.connection.execute(statement, *args, **kwargs)

    def traced(path, *, read_only):
        assert read_only is True
        traces.append([])
        return TracedConnection(connect(path, read_only=True), traces[-1])

    monkeypatch.setattr(ingestion_projection.duckdb, "connect", traced)
    for keys in (("first",), ("first", "second", "third")):
        run = obs.Workflow("ingestion")
        run.links = {key: {"mail"} for key in keys}
        assert ingestion_projection.project(run, RESUME, True)["status"] == "complete"
        assert len(run.projected["mail"]["observations"]) == len(keys)
        run.finish()
    assert len(traces) == 2 and len(traces[0]) == len(traces[1])
    for trace in traces:
        assert trace[0] == "begin transaction"
        assert sum("temp table posting_associations as" in sql for sql in trace) == 1
        assert sum("where r.record_key in (select unnest(?))" in sql for sql in trace) == 1
