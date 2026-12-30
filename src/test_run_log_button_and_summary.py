"""The latest run at the top of the page and a summary that counts each job once (user approval, December 30, 2026).

Offline: made-up jobs, emails, pages and AI answers; scratch databases and temporary run folders.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
import json
import os
import re
from types import SimpleNamespace

import pytest

from src import ingest_all, run_journal as rj, run_journal_steps as steps
from src import workflow_observability as obs
from src.test_duplicate_jobs import act, add, db, isolated_db, jd  # noqa: F401 (fixtures)
from src.test_far_jobs_not_searched import FAR, home  # noqa: F401 (fixture)
from src.test_host_pauses import world  # noqa: F401 (fixture)
from src.test_p6b_similar_role_history import jobs_app  # noqa: F401 (fixture)
from src.test_readable_run_logs import day, journal_in, lines, message, page, processed, text_of  # noqa: F401 (fixture)
from src.test_run_logs import LONG, downloads, press, summary_of, telemetry  # noqa: F401 (fixture)
from src.ui import daily_workflow_service as service, run_logs

NOT_TARGET = "the title is not a target role"
TITLE_GAP = "The title asks for something not on your resume"
NOT_WORKED = "Read from emails but not worked on"


# ---------------------------------------------------------------- one made-up day, from the emails to the summary
def mailed(n, title, company, place="Remote", **fields):
    return dict(source="linkedin", title=title, company_name=company, location=place, source_job_id=f"m{n}",
                apply_url=f"https://www.linkedin.com/jobs/view/{900000 + n}/", description="Short alert text.", **fields)


MAILED = [
    mailed(1, "Senior Data Engineer", "Delta Mail Co"), mailed(2, "Senior Data Engineer", "Delta Mail Co"),
    mailed(3, "Registered Nurse", "Echo Health"), mailed(4, "Registered Nurse", "Echo Health"),
    mailed(5, "Software Engineer", "Foxtrot Apps"),
    mailed(6, "Senior Data Engineer", "Golf Freight", FAR), mailed(7, "Data Engineer", "Hotel Rooms", "Charlotte, NC (On-site)"),
    mailed(8, "Senior Data Engineer", "India Applied"), mailed(9, "Senior Data Engineer", "Juliet Known"),
]


@pytest.fixture
def busy_day(day, monkeypatch):  # noqa: F811
    """The made-up daily run with nine jobs in one email: copies, other roles, far away, applied, finished."""
    monkeypatch.setitem(ingest_all.PARSERS, "linkedin", lambda message: [dict(job) for job in MAILED])
    monkeypatch.setattr(ingest_all, "read_messages", lambda **kwargs: [message(1, "New jobs for you")])
    add("applied-before", "India Applied", title="Senior Data Engineer", location="Remote", source="builtin")
    act("applied-before", "applied")
    return day


def numbers_in(text):
    return [int(number.replace(",", "")) for number in re.findall(r"\d[\d,]*", text)]


def section(folder, start):
    """The lines of one part of the summary: its headline and the ``reason: number`` lines up to its total."""
    texts = [line.text for line in lines(folder, rj.SUMMARY) if not line.record_key]
    first = next(index for index, text in enumerate(texts) if text.startswith(start))
    last = next(index for index, text in enumerate(texts) if index > first and text.startswith("Total: "))
    return texts[first], texts[first + 1:last], texts[last]


def test_every_job_is_counted_once_and_the_totals_add_up(busy_day):
    folder = busy_day.run()
    (whole,) = [line.text for line in lines(folder, rj.SUMMARY) if line.text.startswith("Every job of this run, counted once")]
    total, worked, later, emails, left = numbers_in(re.sub(r"\([^)]*\)", "", whole))
    assert total == worked + later + emails + left
    seen = {line.record_key for code in ("01-emails", "03-selection") for line in lines(folder, code) if line.record_key}
    assert total == len(seen)
    chosen = {line.record_key for line in lines(folder, "03-selection") if line.text.startswith("Chosen: ")}
    assert worked == len(chosen)
    assert any(line.text == f"Jobs this run worked on: {worked}." for line in lines(folder, rj.SUMMARY))
    for start, count in ((NOT_WORKED, emails), ("Left out, and not", left)):
        if count:
            headline, reasons, end = section(folder, start)
            assert numbers_in(headline.split(":")[1])[0] == count == numbers_in(end)[0]
            assert sum(int(re.search(r": (\d+)(?: \(|$)", reason).group(1)) for reason in reasons) == count


def test_only_jobs_the_run_worked_on_count_as_without_a_description(busy_day):
    folder = busy_day.run()
    headline, reasons, _ = section(folder, "Jobs without a complete description")
    worked = {line.record_key for line in lines(folder, "03-selection") if line.text.startswith("Chosen: ")}
    listed = {line.record_key: line.text for line in lines(folder, rj.SUMMARY) if line.record_key}
    missing = {key for key, text in listed.items() if "No description:" in text}
    assert missing <= worked and numbers_in(headline)[0] == len(missing)
    assert not any(reason.startswith("unclear") for reason in reasons)
    assert "Registered Nurse" not in text_of(folder, rj.SUMMARY)


def test_each_email_job_has_a_line_in_the_selection_with_its_reason(busy_day):
    folder = busy_day.run()
    mailed_keys = {line.record_key: line for line in lines(folder, "01-emails") if line.record_key}
    assert len(mailed_keys) == len(MAILED)
    found = {}
    for line in lines(folder, "03-selection"):
        if line.record_key and not line.text.startswith("Turn "):
            assert line.record_key not in found, "one reason per job"
            found[line.record_key] = line
    assert set(mailed_keys) <= set(found)
    reasons = {}
    for key in mailed_keys:
        reasons.setdefault(found[key].company, []).append(found[key].text)
    delta, echo = sorted(reasons["Delta Mail Co"]), sorted(reasons["Echo Health"])
    assert delta[0].startswith("Chosen: ") and delta[1].startswith("Left out: a copy of a job chosen for this run")
    assert any(text.startswith(f"Left out: {NOT_TARGET}") for text in echo)
    assert any(text.startswith(f"Left out: a copy of a job that was left out: {NOT_TARGET}") for text in echo)
    assert reasons["Foxtrot Apps"][0].startswith(f"Left out: {NOT_TARGET}")
    assert reasons["Golf Freight"][0].startswith("Left out: far from home") and FAR in reasons["Golf Freight"][0]
    assert reasons["India Applied"] == ["Left out: applied or removed by you."]
    _, summed, _ = section(folder, NOT_WORKED)
    assert f"{NOT_TARGET}: 2" in summed and "far from home: 2" in summed and "applied or removed by you: 1" in summed
    assert "a copy of a job chosen for this run: 1" in summed
    assert f"a copy of a job that was left out: 1 ({NOT_TARGET} 1)" in summed


def test_an_email_only_run_says_why_its_jobs_were_not_worked_on(tmp_path):
    from src import run_journal_emails as emails
    journal = journal_in(tmp_path, kind="ingestion")
    with rj.bound(journal):
        emails.stored(mailed(1, "Senior Data Engineer", "Delta Mail Co"), "k1", None)
        emails.store_failed(mailed(2, "Data Engineer", "Lost Co"), "k2", ValueError("disk full"))
    journal.finish("completed")
    _, reasons, end = section(journal.directory, NOT_WORKED)
    assert sorted(reasons) == ["it could not be saved: 1", "this run only read emails: 1"] and end == "Total: 2 of 2."


def test_a_job_whose_turn_never_came_is_not_counted_as_worked_on(tmp_path):
    journal = journal_in(tmp_path, kind="enrichment")
    jobs = [dict(record_key=f"k{n}", title="Data Engineer", company_name=f"Co {n}", source="linkedin",
                 apply_url="https://www.linkedin.com/jobs/view/1/", description_state="NEEDS_ENRICHMENT",
                 recovery_trace=[]) for n in (1, 2)]
    with rj.bound(journal):
        steps.selection([(job, True, f"turn {n} of 2 (fresh description)") for n, job in enumerate(jobs, 1)],
                        dict(inventory=2), limit=None, search_limit=5)
        steps.turn(jobs[0], 1, 2)
        steps.enrichment_done(jobs[0], processed(result=page("blocked", http=403)), None, "blocked")
    journal.finish("interrupted")
    text = text_of(journal.directory, rj.SUMMARY)
    assert "Jobs this run worked on: 1." in text
    assert "chosen, but its turn did not come: 1" in text


# ---------------------------------------------------------------- reasons in plain words, each counted once
def test_the_planner_says_not_a_target_role_and_keeps_title_gaps_apart():
    from src.targeted_enrichment import plan_daily_enrichment

    def job(key, title, **fields):
        return dict(record_key=key, title=title, company_name="Acme", source="linkedin", location="Remote",
                    apply_url=f"https://x.example/{key}", **fields)
    said = {}
    plan_daily_enrichment([job("nurse", "Registered Nurse"), job("software", "Software Engineer"),
                           job("gap", "Databricks Data Engineer", critical_skill_gaps=["Databricks"])],
                          decisions=lambda job, chosen, reason: said.update({job["record_key"]: reason}))
    assert said["nurse"].startswith(NOT_TARGET) and said["software"].startswith(NOT_TARGET)
    assert "Software Engineering" in said["software"]                       # the detail is kept
    assert said["gap"] == f"{TITLE_GAP}: Databricks"
    assert not any("title gap" in reason for reason in said.values())


def test_each_reason_is_counted_once_whatever_the_place(tmp_path):
    journal = journal_in(tmp_path, kind="enrichment")

    def job(key, place="Remote"):
        return dict(record_key=key, title="Data Engineer", company_name=f"Co {key}", source="linkedin", location=place)
    far = [job("far-1", "Austin, TX (On-site)"), job("far-2", "New York, NY: Midtown (Hybrid)"), job("far-3", "Boston, MA; Remote")]
    reason = "far from home (you will not relocate)"
    decisions = [(dict(far[0], needs_description_enrichment=True), None, "")] + [(item, False, reason) for item in far] + [
        (job("role-1"), False, f"{NOT_TARGET} (primary job family is Data Science)"), (job("role-2"), False, NOT_TARGET),
        (job("gap-1"), False, f"{TITLE_GAP}: Databricks"), (job("gap-2"), False, f"{TITLE_GAP}: Tableau, SAP"),
        (job("wait-1"), False, "waiting time: the next lookup is due after 2027-01-04"),
        (job("wait-2"), False, "waiting time: the next lookup is due after 2027-01-05")]
    with rj.bound(journal):
        steps.selection(decisions, dict(inventory=9), limit=None, search_limit=5)
    journal.finish("completed")
    counted = [line.text for line in lines(journal.directory, "03-selection") if line.text.startswith("Left out, ")]
    assert Counter(counted) == Counter([f"Left out, far from home: 3.", f"Left out, {NOT_TARGET}: 2.",
                                        f"Left out, {TITLE_GAP}: 2.", "Left out, waiting time: 2."])
    _, reasons, _ = section(journal.directory, "Left out, and not")
    assert sorted(reasons) == sorted(["far from home: 3", f"{NOT_TARGET}: 2", f"{TITLE_GAP}: 2", "waiting time: 2"])
    selection = text_of(journal.directory, "03-selection")
    assert "far from home (place: Austin, TX (On-site))" in selection                  # each job keeps its place


HOLDS = {"handled": "applied or removed by you", "closed": "closed or expired posting", "archived": "archived",
         "no_recent_alert": "its description is complete and it has no recent alert"}


@pytest.mark.parametrize("hold", [*HOLDS, "described", "board", None])
def test_an_email_job_that_the_queue_never_showed_says_why(tmp_path, hold):
    journal = journal_in(tmp_path)
    row = dict(record_key="k1", title="Data Engineer", company_name="Acme", source="linkedin", job_group="g1",
               job_hold=hold if hold in HOLDS else None)
    copy = dict(row, record_key="k2", source="greenhouse")
    rows = [] if hold is None else [row, copy]
    kept = [copy] if hold == "board" else []
    with rj.bound(journal):
        from src import run_journal_emails as emails
        emails.stored(mailed(1, "Data Engineer", "Acme"), "k1", None)
        steps.selection([], dict(inventory=0), limit=None, search_limit=5, loaded=dict(rows=rows, kept=kept))
    (line,) = [line.text for line in lines(journal.directory, "03-selection") if line.record_key == "k1"]
    expected = HOLDS.get(hold) or {"described": "another copy already has its description and link",
                                   "board": "the job board search reads this job on the job board itself",
                                   None: "it has no link to look up"}[hold]
    assert line == f"Left out: {expected}."


# ---------------------------------------------------------------- sites the app does not know
def test_the_summary_has_one_line_for_unrecognized_sites_without_the_known_ones(tmp_path):
    journal = journal_in(tmp_path)
    job = dict(record_key="k1", title="Data Engineer", company_name="Acme", source="linkedin")
    known = ["www.linkedin.com", "uk.linkedin.com", "www.ziprecruiter.com", "www.theladders.com", "www.indeed.com",
             "www.glassdoor.co.in", "wellfound.com", "www.clearancejobs.com", "www.simplyhired.com"]
    unknown = [f"jobs{n}.example" for n in range(12)]
    with rj.bound(journal):
        for host in known * 20 + [host for n, host in enumerate(unknown) for _ in range(20 - n)] + ["www.jobs0.example"]:
            steps.unrecognized(job, f"https://{host}/jobs/1")
    journal.finish("completed")
    text = text_of(journal.directory, rj.SUMMARY)
    (line,) = [line.text for line in lines(journal.directory, rj.SUMMARY) if "not recognized" in line.text.casefold()]
    assert "12 site(s)" in line and "05-ats" in line
    assert "jobs0.example 21, jobs1.example 19" in line and "jobs9.example 11" in line
    assert "jobs10.example" not in line and "jobs11.example" not in line
    assert not any(name in text for name in ("linkedin.com", "ziprecruiter", "ladders", "glassdoor", "indeed"))
    everything = text_of(journal.directory, "05-ats")
    assert all(host in everything for host in (*known, *unknown))                       # the full list stays there


# ---------------------------------------------------------------- the top of the page
class Screen:
    """Records what the page shows, by kind."""

    def __init__(self):
        self.shown = []

    def columns(self, count):
        return [self] * count

    def container(self, **kwargs):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def button(self, label, **kwargs):
        self.shown.append(("button", label))
        return False

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.shown.append((name, *args[:2]) if name == "metric" else (name, args[0]))

    def of(self, kind):
        return [entry[1] for entry in self.shown if entry[0] == kind]

    def numbers(self):
        return {entry[1]: int(entry[2].replace(",", "")) for entry in self.shown if entry[0] == "metric"}


def saved_run(root, name, started, *, summary=(), finished=True, zipped=True, pid=None):
    folder = root / f"run-{name * 32}"
    folder.mkdir(parents=True)
    (folder / "events.jsonl").write_text(json.dumps(dict(v=1, workflow_id=name * 32, seq=1, utc=started.isoformat(),
                                                         elapsed_ms=0, event="workflow_started", kind="daily")) + "\n")
    at = rj.stamp(started)
    (folder / "03-selection.log").write_text(f"{at} | 03-selection | E0000001 | Step 03-selection: Selection.\n")
    if finished:
        rows = [f"{at} | {rj.SUMMARY} | E{n:07d} | {text}\n" for n, text in enumerate(summary, 2)]
        (folder / f"{rj.SUMMARY}.log").write_text("".join(rows))
        if zipped:
            rj.make_zip(folder, started)
    else:
        (folder / rj.RUNNING).write_text(json.dumps(dict(pid=pid or os.getpid(), run_id=name * 32, kind="daily",
                                                         started=started.isoformat())))
    return folder


START = datetime(2026, 12, 30, 8, 17, tzinfo=timezone.utc)
HEAD = ("Daily run aaaaaaaa: started 2026-12-30 00:17:17.484-08:00, ended 2026-12-30 02:08:05.463-08:00, outcome: partial.",
        "Job observations read from emails: 1146. (Every job.)",
        "Newly recovered complete descriptions: 79. (Jobs, as shown on the Jobs page.)",
        "Assessments: scored by AI in this run 30 (of them AI SKIP 4); already had a score 2.")
RESULT = ("job {key} | Data Engineer | Acme | linkedin / Description: {description}; Application link: {link}; Posting: not "
          "checked; Assessment: not checked / {main}")


@pytest.fixture
def runs(monkeypatch, tmp_path):
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "runs"))
    return tmp_path / "runs"


def top():
    screen = Screen()
    run_logs.show_latest_run(screen)
    return screen


def test_a_run_saved_before_this_change_shows_the_corrected_numbers(runs):
    """The first real run counted jobs it never worked on; its saved lines are enough to leave them out."""
    unclear = "No description: unclear (the evidence of this run does not settle it)"
    saved_run(runs, "a", START, summary=(*HEAD, "Jobs without a complete description: 4, by main reason and source",
        RESULT.format(key="a", description="missing", link="permitted original alert", main="No description: page blocked"),
        RESULT.format(key="b", description="complete", link="verified", main="Resolved"),
        *(RESULT.format(key=key, description="missing", link="not checked", main=unclear) for key in "cde"),
        "Errors: 2 (each is in errors.log and in its own step's file)."))
    screen = top()
    assert screen.numbers() == {"Jobs read from emails": 1146, "Jobs worked on": 2, "New descriptions": 79,
                                "Scored by AI": 30, "Still no description": 1, "Errors": 2}
    assert len([label for label in screen.of("download_button") if label.startswith("Download all logs (zip, ")]) == 1
    assert any("2026-12-30" in text for kind in ("markdown", "subheader", "caption") for text in screen.of(kind))


def test_the_numbers_on_the_page_are_the_numbers_of_the_summary(busy_day, monkeypatch):
    folder = busy_day.run()
    numbers = top().numbers()
    text = text_of(folder, rj.SUMMARY)
    assert numbers["Jobs worked on"] == int(re.search(r"Jobs this run worked on: (\d+)\.", text).group(1))
    assert numbers["Still no description"] == int(
        re.search(r"Jobs without a complete description: (\d+)", text).group(1))
    assert numbers["Jobs read from emails"] == len(MAILED) and numbers["Scored by AI"] == len(busy_day.asked)


def test_a_run_that_is_still_working_says_so_and_the_finished_one_stays(runs):
    saved_run(runs, "a", START, summary=HEAD)
    saved_run(runs, "b", START + timedelta(hours=9), finished=False)
    screen = top()
    assert any("still working" in text and "when it ends" in text for text in screen.of("info") + screen.of("caption"))
    assert screen.numbers()["Jobs read from emails"] == 1146
    assert len(screen.of("download_button")) == 1 and not screen.of("button") and not screen.of("warning")


def test_only_a_working_run_has_no_button(runs):
    saved_run(runs, "b", START, finished=False)
    screen = top()
    assert any("still working" in text for text in screen.of("info") + screen.of("caption"))
    assert not screen.of("download_button") and not screen.numbers()


def test_a_failed_zip_says_why_and_can_be_made_again(runs, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(rj.zipfile, "ZipFile", lambda *args, **kwargs: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        saved_run(runs, "a", START, summary=HEAD)
    screen = top()
    assert any("could not be made" in text and "No space left on device" in text for text in screen.of("warning"))
    assert screen.of("button") == ["Create the zip of all logs"] and not screen.of("download_button")
    assert screen.numbers()["Jobs read from emails"] == 1146


def test_the_latest_run_without_a_zip_of_its_own_format_points_to_operations(runs):
    folder = saved_run(runs, "a", START, summary=HEAD, zipped=False)
    for name in (f"{rj.SUMMARY}.log", "03-selection.log"):
        (folder / name).unlink()
    (folder / "workflow.log").write_text("Daily results\n")
    screen = top()
    assert any("Operations" in text for text in screen.of("caption"))
    assert not screen.numbers() and not screen.of("button") and not screen.of("download_button")


def test_no_saved_run_shows_nothing(runs):
    assert not top().shown


# ---------------------------------------------------------------- the app
@pytest.fixture
def daily_app(isolated_db, jobs_app, monkeypatch, telemetry):  # noqa: F811
    def step(kind, **values):
        return lambda **options: summary_of(kind, log_lines=LONG, **values)
    monkeypatch.setattr(service, "run_email_ingestion", step(service.IngestionSummary))
    monkeypatch.setattr(service, "run_description_enrichment", step(service.EnrichmentSummary))
    now = datetime.now(timezone.utc)

    def score(**options):
        scoring.started_at = scoring.completed_at = datetime.now(timezone.utc)
        return summary_of(service.UiBacklogSummary, log_lines=LONG, resume_hash="r")
    monkeypatch.setattr(service, "run_unscored_job_backlog", score)
    scoring = SimpleNamespace(started_at=now, completed_at=now, workflow="ingest_enrich_score", status="completed",
                              prompt_version="v8", gemini_scores_saved=1, openai_scores_saved=0, jobs_failed=0, log_lines=LONG)

    monkeypatch.setattr("src.scoring_run_repository.load_latest_scoring_run", lambda **options: scoring)
    return SimpleNamespace(open=jobs_app, scoring=scoring)


def zips(app):
    """The zip buttons above the tabs."""
    inside = {proto.id for tab in app.tabs for proto in downloads(tab).values()}
    return [button.proto.label for button in app.main.get("download_button")
            if button.proto.label.startswith("Download all logs (zip, ") and button.proto.id not in inside]


def shown_numbers(app):
    return {metric.label: metric.value for metric in app.metric if metric.label in (
        "Jobs read from emails", "Jobs worked on", "Errors")}


def test_the_button_and_the_numbers_stay_after_a_click_a_refresh_and_a_restart(daily_app):
    app = daily_app.open()
    assert not zips(app)
    app = press(app, "Ingest, enrich and score")
    assert len(zips(app)) == 1 and len(shown_numbers(app)) == 2          # no email was read by this stand-in
    assert not {"Download AI scoring log", "Download daily workflow log"} & set(downloads(app.main))
    expected = shown_numbers(app)
    app.run()                                                             # any click or refresh
    assert not app.exception and len(zips(app)) == 1 and shown_numbers(app) == expected
    assert not [box.label for box in app.expander if box.label.startswith(("AI scoring log", "Daily workflow log"))]
    app = daily_app.open()                                                # as after a restart
    assert len(zips(app)) == 1 and shown_numbers(app) == expected
    assert not {"Download AI scoring log", "Download daily workflow log"} & set(downloads(app.main))
    daily_app.scoring.started_at -= timedelta(days=1)                     # a scoring that no zip holds
    assert "Download AI scoring log" in downloads(daily_app.open().main)


def test_when_the_zip_fails_the_run_keeps_its_logs_and_says_why(daily_app, monkeypatch):
    monkeypatch.setattr(rj.zipfile, "ZipFile", lambda *args, **kwargs: (_ for _ in ()).throw(OSError(28, "No space left on device")))
    app = press(daily_app.open(), "Ingest, enrich and score")
    assert not zips(app) and any("could not be made" in warning.value for warning in app.warning)
    assert {"Download AI scoring log", "Download daily workflow log"} <= set(downloads(app.main))
    monkeypatch.undo()


def test_a_failed_zip_can_be_made_again_with_one_click(daily_app, monkeypatch):
    with monkeypatch.context() as broken:
        broken.setattr(rj.zipfile, "ZipFile", lambda *args, **kwargs: (_ for _ in ()).throw(OSError(28, "No space left on device")))
        app = press(daily_app.open(), "Ingest, enrich and score")
    button = next(button for button in app.main.button if button.label == "Create the zip of all logs"
                  and button.key.startswith("make-zip-top-"))
    app = button.click().run()
    assert not app.exception and len(zips(app)) == 1


def test_an_older_run_without_a_zip_still_opens_with_its_own_logs(daily_app):
    run = obs.Workflow("daily")
    run.finish()
    folder = run.directory
    for path in [*folder.glob("0*.log"), *folder.glob("1*.log"), *folder.glob("*.zip"), folder / "errors.log"]:
        path.unlink()
    (folder / "workflow.log").write_text("Daily results\n")
    (folder / "scoring.log").write_text("Scoring 1/1\n")
    app = daily_app.open()
    assert not zips(app)
    operations = set(downloads(app.tabs[-1]))
    assert {"Download AI scoring log", "Download daily workflow log"} <= operations
