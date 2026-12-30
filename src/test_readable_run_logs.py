"""J-07: readable run logs, one file per step, written while the run works (user approval, December 29, 2026).

Offline: made-up jobs, emails, pages and AI answers; scratch databases and temporary run folders. The real
daily command (``daily_run._steps``), batch, resolver, planner and save run over httpx.MockTransport.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import textwrap
from types import SimpleNamespace
import zipfile

import httpx
import pytest

from src import database, daily_run, enrich_jobs, ingest_all, run_journal as rj, run_journal_steps as steps
from src import run_journal_summary as summary, score_backlog
from src import workflow_observability as obs
from src.test_duplicate_jobs import RESUME, add, db, isolated_db, jd, rule_matches  # noqa: F401 (fixtures)
from src.test_far_jobs_not_searched import home, score_everything  # noqa: F401 (fixture)
from src.test_host_pauses import Web, greenhouse_pages, publishes, world  # noqa: F401 (fixture)
from src.ui import daily_workflow_service as service

MADE_UP_KEY = "sk-madeupkey1234567890abcdefXYZ"
PRIVATE_LINK = "https://www.ziprecruiter.com/km/AbCdEf0123456789xyzTRACKING?contact_id=PRIVATE42"
MAIL_SOURCE = dict(source_id="linkedin", source_name="LinkedIn", mailbox_folder="jobs/Linkedin")


# ---------------------------------------------------------------- the made-up daily run
def message(n, subject):
    return {"email_message_id": f"<mail-{n}@example.invalid>", "subject": subject, "folder": "jobs/Linkedin"}


def mail_parser(message):
    n = int(message["email_message_id"].split("-")[1].split("@")[0])
    if n == 2:
        return []                                         # an email without jobs (unclear)
    if n == 3:
        raise ValueError("Glassdoor featured job could not be bound to its own link")
    return [dict(source="linkedin", title="Analytics Engineer", company_name="Delta Mail Co", location="Remote",
                 source_job_id="m1", apply_url="https://www.linkedin.com/jobs/view/123456/",
                 description="Short alert text.")]


def seed_day():
    """Three jobs: one the company site and its job board resolve, one whose alert page is blocked, one to score."""
    add("verified", "Acme Analytics 1", title="Senior Data Engineer", location="Remote")
    add("blocked", "Bravo Systems", title="Senior Data Engineer", location="Remote")
    add("scored", "Charlie Data", title="Senior Data Engineer", location="Remote", text=jd("scored"))
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET apply_url = 'https://jobs.example-source.test/view/' || record_key "
                           "WHERE record_key IN ('verified', 'blocked')")
    rule_matches("verified", "blocked", "scored")


@pytest.fixture
def day(world, db, home, monkeypatch, tmp_path):  # noqa: F811
    """The daily command with the network, the mailbox and the AI replaced; returns how to run it."""
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "1")
    monkeypatch.delenv("JSEARCH_API_KEY", raising=False)
    monkeypatch.setenv("TEST_ONLY_API_KEY", MADE_UP_KEY)
    monkeypatch.setattr(service, "load_sources", lambda: [MAIL_SOURCE])
    monkeypatch.setattr(ingest_all, "load_sources", lambda: [MAIL_SOURCE])
    monkeypatch.setitem(ingest_all.PARSERS, "linkedin", mail_parser)
    monkeypatch.setattr(ingest_all, "read_messages", lambda **kwargs: [
        message(1, "New jobs for you"), message(2, "Your weekly digest"), message(3, "Featured job")])
    monkeypatch.setattr(score_backlog, "load_cached_profile", lambda **kwargs: object())
    monkeypatch.setattr(score_backlog, "load_cached_resume_text", lambda *args: "resume")
    monkeypatch.setattr(score_backlog, "run_dbt_build", lambda: None)
    asked = score_everything(monkeypatch, score_backlog)
    web = Web(pages={**publishes(1), **greenhouse_pages(1)})

    def client(*args, **kwargs):
        made = enrich_jobs.create_http_client()
        made._transport, made._mounts = httpx.MockTransport(web), {}
        return made
    monkeypatch.setattr(service, "create_http_client", client)
    seed_day()

    def run(*, recorded=True):
        if not recorded:
            monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "0")
        obs.cli("daily")(daily_run._steps)(SimpleNamespace(search_limit=5, skip_ats_search=True, score_limit=20))
        return newest_run(tmp_path / "runs") if recorded else None
    return SimpleNamespace(run=run, web=web, asked=asked, root=tmp_path / "runs")


def newest_run(root) -> Path:
    return max(Path(root).glob("run-*"), key=lambda folder: folder.stat().st_mtime)


def lines(folder, code):
    return [rj.parse(raw) for raw in rj.read_lines(folder, code)]


def text_of(folder, code):
    return "\n".join(rj.read_lines(folder, code))


def all_files_text(folder):
    texts = {}
    for path in Path(folder).iterdir():
        if path.suffix == ".zip":
            with zipfile.ZipFile(path) as archive:
                for name in archive.namelist():
                    texts[f"{path.name}:{name}"] = archive.read(name).decode("utf-8", "replace")
        elif path.is_file():
            texts[path.name] = path.read_text(encoding="utf-8", errors="replace")
    return texts


def test_a_daily_run_writes_one_file_per_step_in_the_order_of_the_run(day):
    folder = day.run()
    assert rj.step_files(folder) == [*rj.STEP_CODES, rj.ERRORS]
    for code in (*rj.STEP_CODES[1:], rj.ERRORS):
        found = lines(folder, code)
        assert found[0].text.startswith(f"Step {code}:")                  # what the step does
        assert "This step started" in found[1].text                        # and when it started
        assert found[-1].text.startswith("Step ended ")                    # its end time and totals
        for line in found:                                                  # time with its zone, step, event ID
            assert line.moment is not None and line.moment.utcoffset() is not None
            assert line.step == code and re.fullmatch(r"E\d{7}", line.event)
    assert "This step did nothing in this run" in text_of(folder, "10-job-board-search") or \
        "job board search" in text_of(folder, "10-job-board-search").casefold()


def test_each_step_has_its_own_lines(day):
    folder = day.run()
    emails = text_of(folder, "01-emails")
    assert "Folder jobs/Linkedin (LinkedIn): reading the emails" in emails
    assert "Added (title:" in emails and "Delta Mail Co" in emails
    assert 'Email read, no job in it (unclear); it is not marked as read: "Your weekly digest"' in emails
    assert "Glassdoor featured job could not be bound to its own link" in emails
    selection = text_of(folder, "03-selection")
    assert "Chosen: turn 1 of 4" in selection and "Turn 1 of 4: work on this job starts" in selection
    assert "Company site: Opened https://acmeanalytics1.com/" in text_of(folder, "04-company-site")
    ats = text_of(folder, "05-ats")
    assert "Job site: Opened https://boards-api.greenhouse.io/v1/boards/acmeanalytics1/jobs" in ats
    assert "The job sites: matching posting found (not verified)" in ats
    assert "Description found here: 80 words, complete" in ats and "Description saved: complete, 80 words." in ats
    alert = text_of(folder, "07-alert-link")
    assert "jobs.example-source.test" in alert and "the site blocked the page" in alert
    scoring = text_of(folder, "11-ai-scoring")
    assert "Score saved (Gemini): 80% REVIEW" in scoring
    finish = text_of(folder, "14-finish")
    assert "dbt refresh" in finish and "Final workflow report" in finish


def test_find_a_job_shows_its_lines_from_all_steps_in_time_order(day):
    folder = day.run()
    found = rj.find_job(folder, "acme analytics 1")
    assert found and all(line.company == "Acme Analytics 1" for line in found)
    order = [line.step for line in found]
    assert {"03-selection", "04-company-site", "05-ats", rj.SUMMARY} <= set(order)
    assert order.index("03-selection") < order.index("04-company-site") < order.index("05-ats")
    moments = [line.moment for line in found]
    assert moments == sorted(moments)


def test_the_summary_gives_four_separate_results_and_a_main_reason(day):
    folder = day.run()
    rows = {line.record_key: line.text for line in lines(folder, rj.SUMMARY) if line.record_key}
    # The employer page states no organization: the job site's posting is matched, never verified.
    assert "Description: complete (from Job sites)" in rows["verified"]
    assert "Application link: matched but not verified" in rows["verified"]
    assert "Description: missing" in rows["blocked"] and "No description: page blocked (jobs.example-source.test" \
        in rows["blocked"]
    assert "Assessment: scored" in rows["scored"]
    text = text_of(folder, rj.SUMMARY)
    # The email's job too: its LinkedIn page answers 404 in this made-up web.
    assert "Jobs without a complete description: 2" in text and "Total: 2 of 2." in text
    assert "closed or expired posting: 1 (linkedin 1)" in text and "page blocked: 1 (linkedin 1)" in text
    assert "Newly recovered complete descriptions: 1." in text
    assert 'Unclear (linkedin): "Your weekly digest"' in text
    assert 'Could not be read (linkedin): "Featured job" — Glassdoor featured job could not be bound' in text


def test_errors_are_in_their_step_and_in_errors_with_the_same_event_id(day):
    folder = day.run()
    errors = [line for line in lines(folder, rj.ERRORS) if line.text.startswith("Error")]
    in_steps = {line.event: line for line in lines(folder, "01-emails") if line.text.startswith("Error")}
    assert errors and all(line.event in in_steps and in_steps[line.event].text == line.text for line in errors)
    assert "ValueError: Glassdoor featured job could not be bound to its own link" in errors[0].text


def test_the_zip_holds_every_file_once_with_the_same_content(day):
    folder = day.run()
    (made,) = folder.glob("job-run-*.zip")
    started = datetime.fromisoformat(lines(folder, rj.SUMMARY)[0].text.split("started ")[1].split(",")[0])
    assert made.name == rj.zip_name(started)
    with zipfile.ZipFile(made) as archive:
        names = archive.namelist()
        assert len(names) == len(set(names))
        assert sorted(names) == sorted(path.name for path in rj.zip_members(folder))
        for name in names:
            assert archive.read(name) == (folder / name).read_bytes()
    assert not any(name.endswith((".zip", ".partial")) for name in names)
    assert not list(folder.glob("*.partial")) and not (folder / rj.RUNNING).exists()


def test_a_made_up_key_and_a_private_link_never_reach_a_file_or_the_zip(day, monkeypatch):
    monkeypatch.setitem(ingest_all.PARSERS, "linkedin", lambda message: [dict(
                            source="linkedin", title="Data Engineer", company_name=f"Key {MADE_UP_KEY}",
                            location="Remote", source_job_id="p1", apply_url=PRIVATE_LINK,
                            description=f"Apply at {PRIVATE_LINK} with token={MADE_UP_KEY}")])
    folder = day.run()
    journal_lines = all_files_text(folder)
    for name, value in journal_lines.items():
        assert MADE_UP_KEY not in value, name
        assert "AbCdEf0123456789xyzTRACKING" not in value and "PRIVATE42" not in value, name
    assert "Private values removed from the logs" in journal_lines["00-summary.log"]


# ---------------------------------------------------------------- the same decisions with and without the logs
def fingerprint(web, asked):
    """What the run did: requests in order, scoring order and every saved row, without times and generated IDs."""
    rows = {}
    with database.get_connection() as connection:
        tables = [name for (name,) in connection.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main' AND table_type = 'BASE TABLE' "
            "ORDER BY table_name").fetchall()]
        for table in tables:
            columns = connection.execute(
                "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = ? "
                "ORDER BY ordinal_position", [table]).fetchall()
            # evidence_hash is made from the stored times of a group's records (job_groups), so it is a time too.
            kept = [name for name, kind in columns if not re.search(r"TIME|DATE|INTERVAL", kind)
                    and name not in {"run_id", "observation_id", "id", "evidence_hash"}]
            if not kept:
                continue
            found = connection.execute(f"SELECT {', '.join(kept)} FROM {table}").fetchall()
            rows[table] = sorted(tuple(untimed(value) for value in row) for row in found)
    return dict(requests=list(web.sent), asked=list(asked), rows=rows)


def untimed(value) -> str:
    """A saved value without generated IDs or measured durations (``*_ms``, ``elapsed``): those are times."""
    text = re.sub(r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}", "<id>", str(value))
    text = re.sub(r'(\\?"\w*_ms\\?":|\w*_ms=|elapsed[\w ]*[:=]) ?-?[\d.]+', r"\1<time>", text)
    return re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}[\d.:+-]*", "<time>", text)


def fresh_database(path, monkeypatch):
    from src.test_recommendation_repository import create_review_supporting_tables, seed_resume_profile
    from src.repositories import recommendation_repository as repo
    monkeypatch.setattr(database, "DATA_DIR", path)
    monkeypatch.setattr(database, "DATABASE_PATH", path / "jobs.duckdb")
    database.initialize_database()
    create_review_supporting_tables()
    repo.initialize_job_eligibility_table()
    seed_resume_profile(RESUME)
    with database.get_connection() as connection:
        connection.execute("ALTER TABLE raw_jobs ADD COLUMN IF NOT EXISTS description_updated_at TIMESTAMPTZ")


def test_the_run_makes_the_same_decisions_with_and_without_the_logs(day, monkeypatch, tmp_path):
    from src.enrichment import ats, employer_careers
    from src.test_duplicate_jobs import candidate
    folder = day.run()
    assert len(rj.step_files(folder)) == len(rj.STEP_CODES) + 1
    recorded = fingerprint(day.web, day.asked)
    # The same made-up data in a second scratch database, with the recorder and the step files off.
    second = tmp_path / "second"
    second.mkdir()
    fresh_database(second, monkeypatch)
    monkeypatch.setattr(service, "checkpoint_path", lambda: second / "cursor")
    for cache in (ats.ATS_DISCOVERY_CACHE, employer_careers.CAREERS_CACHE):
        cache.clear()
    day.web.sent.clear()
    day.asked.clear()
    seed_day()
    day.run(recorded=False)
    unrecorded = fingerprint(day.web, day.asked)
    assert recorded["requests"] == unrecorded["requests"]
    assert recorded["asked"] == unrecorded["asked"]
    assert recorded["rows"].keys() == unrecorded["rows"].keys()
    for table in recorded["rows"]:
        assert recorded["rows"][table] == unrecorded["rows"][table], table
    del candidate


# ---------------------------------------------------------------- reasons, results and counters, one by one
def journal_in(tmp_path, kind="daily"):
    folder = tmp_path / "run-test"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return rj.Journal(folder, kind=kind, run_id="0" * 32)


def processed(*, status=None, why="", result=None, pending=None, url=None):
    official = None if status is None else SimpleNamespace(status=status, official_url_validation_reason=why,
                                                          official_job_url=url, description_result=None,
                                                          official_url_source="search")
    return SimpleNamespace(official_resolution=official, result=result, pending_description=pending)


def page(status, *, http=None, url="https://www.linkedin.com/jobs/view/1/", state=None):
    return SimpleNamespace(status=status, http_status=http, final_url=url, page_state=state, requested_url=url)


def outcome_for(tmp_path, job_fields, process, saved=None, stored="no_description", **flags):
    journal = journal_in(tmp_path)
    job = {**dict(record_key="k1", title="Data Engineer", company_name="Acme", source="linkedin",
                  apply_url="https://www.linkedin.com/jobs/view/1/", description_state="NEEDS_ENRICHMENT",
                  recovery_trace=[]), **job_fields}
    with rj.bound(journal):
        steps.enrichment_done(job, process, saved, stored, **flags)
    outcome = journal.jobs["k1"]
    outcome.main = summary.choose_main(outcome)
    journal.close()
    return outcome


LAST_WEEK = datetime(2026, 12, 20, tzinfo=timezone.utc)
REASONS = {
    "search completed, no matching posting": (dict(recovery_trace=[("public_search", "OFFICIAL_NOT_FOUND")]),
                                              dict(status="OFFICIAL_NOT_FOUND", why="no candidate"), {}),
    "earlier search reused": (dict(official_url_status="OFFICIAL_NOT_FOUND", official_url_resolved_at=LAST_WEEK,
                                   needs_official_resolution=True), {}, {}),
    "waiting for the next retry": (dict(official_url_status="OFFICIAL_NOT_FOUND", official_url_resolved_at=LAST_WEEK,
                                        needs_official_resolution=False), {}, {}),
    "search limit used up": ({}, dict(status="OFFICIAL_SEARCH_DEFERRED", why="paid search budget exhausted"),
                             dict(deferred_by_budget=True)),
    "known job site rate-limited": (dict(paused_hosts=("acme.wd5.myworkdayjobs.com",)), {}, dict(host_paused=True)),
    "employer ownership not established": (dict(description_state="FULL_JD", apply_url=PRIVATE_LINK),
                                           dict(status="OFFICIAL_INSUFFICIENT_IDENTITY",
                                                why="ownership unverified: ATS-reported company evidence missing"), {}),
    "unsupported posting address or identity": (
        dict(description_state="FULL_JD", apply_url=PRIVATE_LINK), dict(status="OFFICIAL_INSUFFICIENT_IDENTITY",
                                                why="fetched URL lacks supported specific posting identity/provenance"),
        {}),
    "title, company or location does not match": (dict(description_state="FULL_JD", apply_url=PRIVATE_LINK),
                                                  dict(status="OFFICIAL_INSUFFICIENT_IDENTITY", why="title mismatch"),
                                                  {}),
    "protected application or tracking link": (dict(recovery_trace=[("original_alert", "policy_skipped")]),
                                               dict(result=page("policy_skipped")), {}),
    "page blocked": (dict(recovery_trace=[("original_alert", "blocked")]), dict(result=page("blocked", http=999)), {}),
    "closed or expired posting": ({}, dict(result=page("enriched", http=200, state="CLOSED")), {}),
    "description could not be read from the page": (dict(recovery_trace=[("original_alert", "no_description")]),
                                                    dict(result=page("no_description", http=200)), {}),
    "unclear": ({}, {}, {}),
}


@pytest.mark.parametrize("expected", list(REASONS))
def test_each_main_reason(tmp_path, expected):
    fields, process, flags = REASONS[expected]
    if "result" in process:
        made = processed(result=process["result"])
    else:
        made = processed(**process)
    outcome = outcome_for(tmp_path, fields, made, **flags)
    assert outcome.main is not None and outcome.main.words == expected, (outcome.main, outcome.reasons)
    text = summary.main_text(outcome)
    assert text.startswith(("No description: ", "No usable link: ")) and expected in text
    if expected in ("earlier search reused",):
        assert "search of 2026-12-" in text
    if expected == "waiting for the next retry":
        assert "next search after 2026-12-2" in text


def test_a_guessed_board_that_was_rate_limited_is_only_contributing(tmp_path):
    outcome = outcome_for(tmp_path, dict(skipped_guesses=("apply.workable.com",),
                                         recovery_trace=[("public_search", "OFFICIAL_NOT_FOUND")]),
                          processed(status="OFFICIAL_NOT_FOUND",
                                    why="guessed job board not checked, rate-limited: apply.workable.com"))
    assert outcome.main.words == rj.SEARCH_NO_MATCH
    assert any(reason.words == rj.GUESSED_SKIPPED for reason in outcome.reasons)
    line = summary._job_line(outcome)
    assert "No description: search completed, no matching posting" in line
    assert "contributing: guessed job site skipped, recovery went on (apply.workable.com)" in line


def test_a_description_without_a_link_and_a_link_without_a_description_stay_separate(tmp_path):
    text = SimpleNamespace(description=jd("text"), word_count=260, final_url="https://builtin.com/job/1")
    described = outcome_for(tmp_path / "a", dict(apply_url=PRIVATE_LINK), processed(pending=text),
                            SimpleNamespace(description_updated=True, newly_recovered_complete=True,
                                            newly_verified=False, newly_matched=False))
    assert (described.description, described.link) == ("complete", "protected")
    linked = outcome_for(tmp_path / "b", {}, processed(status="FOUND_VERIFIED", url="https://acme.com/jobs/1"),
                         SimpleNamespace(description_updated=False, newly_recovered_complete=False, newly_verified=True,
                                         newly_matched=False))
    assert (linked.description, linked.link) == ("missing", "verified")
    assert (described.posting, described.assessment) == (rj.NOT_CHECKED, rj.NOT_CHECKED)


def test_copies_of_one_job_raise_the_main_recovery_number_once_and_the_counts_add_up(tmp_path):
    journal = journal_in(tmp_path)
    text = SimpleNamespace(description=jd("copy"), word_count=260, final_url="https://builtin.com/job/1")
    saved = SimpleNamespace(description_updated=True, newly_recovered_complete=True, newly_verified=False,
                            newly_matched=False)
    with rj.bound(journal):
        steps.enrichment_counters_measured()
        for key, source in (("copy-a", "linkedin"), ("copy-b", "glassdoor")):
            steps.enrichment_done(dict(record_key=key, title="Data Engineer", company_name="Acme", source=source,
                                       job_group="group-1", apply_url="https://x.example/1", recovery_trace=[]),
                                  processed(pending=text), saved, "enriched")
        steps.enrichment_done(dict(record_key="other", title="Analyst", company_name="Beta", source="linkedin",
                                   apply_url="https://www.linkedin.com/jobs/view/2/", recovery_trace=[],
                                   description_state="NEEDS_ENRICHMENT"),
                              processed(result=page("blocked", http=403)),
                              SimpleNamespace(description_updated=False, newly_recovered_complete=False,
                                              newly_verified=False, newly_matched=False), "blocked")
    assert journal.counters["descriptions_updated"] == 2 and journal.counters["made_complete"] == 2
    assert journal.counters["newly_recovered_complete"] == 1
    journal.finish("completed")
    text = text_of(journal.directory, rj.SUMMARY)
    assert "Newly recovered complete descriptions: 1." in text and "Incomplete descriptions made complete: 2." in text
    assert "Jobs without a complete description: 1, by main reason and source" in text and "Total: 1 of 1." in text


# ---------------------------------------------------------------- costs
def test_costs_are_reported_estimated_or_unavailable_and_say_which(tmp_path, monkeypatch):
    prices = tmp_path / "prices.json"
    prices.write_text(json.dumps({"Gemini gemini-test": {"unit": "per_million_input_tokens", "price": 0.5,
                                                         "output_price": 3.0, "as_of": "2026-12-01"}}))
    monkeypatch.setenv(summary.PRICES_ENV, str(prices))
    journal = journal_in(tmp_path)
    journal.provider("Serper", "search", sent=3, reused=1, credits=3)
    journal.provider("Tavily", "search", sent=2, not_sent=1)
    journal.provider("Gemini gemini-test", "ai", sent=2, input_tokens=1_000_000, output_tokens=100_000,
                     reasoning_tokens=None)
    journal.provider("OpenAI gpt-test", "ai", sent=1)
    found = {line.split(" (")[0]: line for line in summary.provider_lines(journal, summary.load_prices())}
    assert "credits reported by the provider: 3" in found["Serper"] and "not estimated" in found["Serper"]
    assert "credits: not reported by the provider" in found["Tavily"] and "not sent because of a pause or a rule 1" \
        in found["Tavily"]
    assert "about $0.8000, an ESTIMATE" in found["Gemini gemini-test"] and "price of 2026-12-01" in found[
        "Gemini gemini-test"]
    assert "reasoning not reported" in found["Gemini gemini-test"]
    assert "tokens: not reported" in found["OpenAI gpt-test"] and "not estimated" in found["OpenAI gpt-test"]
    journal.close()


def test_serper_credits_and_saved_answers_are_counted_as_reported(tmp_path, monkeypatch):
    from src.enrichment import public_search
    monkeypatch.setenv("SERPER_API_KEY", "made-up-serper-key-0000")
    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(
        200, json={"organic": [{"link": "https://example.com/jobs/1", "title": "x"}], "credits": 2})))
    journal = journal_in(tmp_path)
    with rj.bound(journal):
        public_search.serper_search("Acme Data Engineer jobs", client)
        public_search.serper_search("Acme Data Engineer jobs", client)       # the run's saved answer
    use = journal.providers["Serper"]
    assert (use.sent, use.reused, use.credits) == (1, 1, 2)
    journal.close()


def test_each_ai_call_is_logged_with_its_tokens_and_errors_are_kept(tmp_path):
    usage = SimpleNamespace(prompt_token_count=1200, candidates_token_count=300, thoughts_token_count=50)
    calls = []

    def generate_content(**kwargs):
        calls.append(kwargs["model"])
        if len(calls) == 2:
            raise RuntimeError("503 UNAVAILABLE")
        return SimpleNamespace(usage_metadata=usage, text="{}")
    client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    journal = journal_in(tmp_path)
    job = dict(record_key="k9", title="Data Engineer", company_name="Acme")
    with rj.bound(journal), rj.in_step("11-ai-scoring"), rj.for_job(job), rj.ai_purpose("fit score"):
        watched = steps.watch_ai(client, "Gemini")
        answer = watched.models.generate_content(model="gemini-test", contents="RESUME TEXT MUST NOT BE LOGGED")
        with pytest.raises(RuntimeError):
            watched.models.generate_content(model="gemini-test", contents="RESUME TEXT MUST NOT BE LOGGED")
    assert answer.text == "{}" and calls == ["gemini-test", "gemini-test"]
    use = journal.providers["Gemini gemini-test"]
    assert (use.sent, use.failed, use.input_tokens, use.output_tokens, use.reasoning_tokens) == (2, 1, 1200, 300, 50)
    journal.close()
    scoring = text_of(journal.directory, "11-ai-scoring")
    assert "AI call to Gemini gemini-test for fit score: answered in" in scoring
    assert "tokens: input 1200, output 300, reasoning 50" in scoring and "RESUME TEXT" not in scoring
    (error,) = [line for line in lines(journal.directory, rj.ERRORS) if line.text.startswith("Error")]
    assert "RuntimeError: 503 UNAVAILABLE" in error.text and error.record_key == "k9"


# ---------------------------------------------------------------- errors, parts, private values
CAUGHT = {
    "01-emails": lambda: __import__("src.run_journal_emails", fromlist=["x"]).parse_failed(
        "linkedin", {"subject": "Featured job"}, ValueError("Glassdoor listing section was not found")),
    "05-ats": lambda: steps.processing_failed(dict(record_key="j1", title="T", company_name="C"),
                                              ValueError("resolver failed")),
    "09-google-listings": lambda: rj.error("TimeoutError", step="09-google-listings", what="asking", job={}),
    "10-job-board-search": lambda: rj.error(RuntimeError("search failed"), step="10-job-board-search", job={}),
    "11-ai-scoring": lambda: __import__("src.scoring_diagnostics", fromlist=["x"]).log_scoring_failure(
        dict(record_key="j2", title="T", company_name="C"), 1, 1, "Gemini", RuntimeError("quota")),
    "12-missing-requirements": lambda: rj.error(ValueError("No quote of the answer is in the description"),
                                                step="12-missing-requirements",
                                                job=dict(record_key="j3", title="T", company_name="C")),
    "13-closed-jobs": lambda: rj.error(OSError("network down"), step="13-closed-jobs", job={}),
}


@pytest.mark.parametrize("code", list(CAUGHT))
def test_a_caught_error_is_in_its_step_and_in_errors_with_the_same_event_id(tmp_path, code):
    journal = journal_in(tmp_path)
    with rj.bound(journal):
        if code == "05-ats":
            journal.line("05-ats", "Working on it.", job=dict(record_key="j1", title="T", company_name="C"))
        CAUGHT[code]()
    journal.close()
    (error,) = [line for line in lines(journal.directory, rj.ERRORS) if line.text.startswith("Error")]
    (same,) = [line for line in lines(journal.directory, code) if line.event == error.event]
    assert same.text == error.text and f"in {code}" in error.text and "caught" in error.text


def test_more_than_16_mb_of_lines_goes_on_in_parts_and_nothing_is_missing(tmp_path):
    stream = rj._Stream(tmp_path, "05-ats")
    line = ("x" * 1000 + "\n").encode()
    for _ in range(17 * 1024):
        stream.write(line)
    stream.close()
    found = rj.parts(tmp_path, "05-ats")
    assert [path.name for path in found] == ["05-ats.log", "05-ats.part2.log"]
    assert all(path.stat().st_size <= rj.PART_LIMIT for path in found)
    assert sum(1 for _ in rj.read_lines(tmp_path, "05-ats")) == 17 * 1024


def test_step_files_and_events_split_in_parts_and_every_reader_reads_all_parts(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "1")
    monkeypatch.setattr(rj, "PART_LIMIT", 16 * 1024)
    monkeypatch.setattr(obs, "STREAM_LIMIT", 8 * 1024)
    run = obs.Workflow("daily")
    with obs.bind(run):
        for n in range(400):
            rj.note(f"Line {n:04d} " + "y" * 100, step="06-web-search",
                    job=dict(record_key=f"r{n}", title="Data Engineer", company_name="Acme"))
            run.event("stage_counts", stage="enrichment", metrics={"jobs_processed": n})
    run.finish()
    assert len(rj.parts(run.directory, "06-web-search")) > 2 and len(rj.parts(run.directory, "events", ".jsonl")) > 2
    numbers = [int(m.group(1)) for raw in rj.read_lines(run.directory, "06-web-search")
               if (m := re.search(r"Line (\d{4})", raw))]
    assert numbers == list(range(400))
    events, status = obs.read_prefix(run.directory / "events.jsonl")
    assert status == "complete" and sum(e["event"] == "stage_counts" for e in events) == 400
    assert len(rj.find_job(run.directory, "acme")) >= 400
    with zipfile.ZipFile(rj.find_zip(run.directory)) as archive:
        assert {path.name for path in rj.parts(run.directory, "06-web-search")} <= set(archive.namelist())


def test_private_values_are_removed_and_counted(tmp_path, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", MADE_UP_KEY)
    journal = journal_in(tmp_path)
    journal.line("07-alert-link", f"Opened {PRIVATE_LINK} with key {MADE_UP_KEY}, mail a.person@example.com "
                                  "Authorization: Bearer abc.def", job=dict(record_key="k", title="T", company_name="C"))
    journal.close()
    text = text_of(journal.directory, "07-alert-link")
    assert MADE_UP_KEY not in text and "PRIVATE42" not in text and "TRACKING" not in text
    assert "a.person@example.com" not in text and "abc.def" not in text
    assert "https://www.ziprecruiter.com/[tracking link removed]" in text and journal.removed >= 3


# ---------------------------------------------------------------- stop, kill and crash
CHILD = textwrap.dedent('''
    import os, sys, time
    from src import run_journal as rj
    from src.workflow_observability import Workflow, bind
    phase, mode = sys.argv[1], sys.argv[2]
    run = Workflow("daily")
    print(run.directory, flush=True)
    job = dict(record_key="k" * 64, title="Data Engineer", company_name="Acme")
    try:
        with bind(run):
            for code in ("01-emails", "05-ats", "11-ai-scoring"):
                with rj.in_step(code):
                    for n in range(50):
                        rj.note(f"line {n} of {code}", job=job)
                    if code == phase:
                        print("ready", flush=True)
                        time.sleep(30)
    except KeyboardInterrupt:
        run.outcome = "interrupted"
    finally:
        if mode == "stop":
            run.finish()
''')


@pytest.mark.parametrize("phase", ["01-emails", "05-ats", "11-ai-scoring"])
@pytest.mark.parametrize("mode", ["stop", "kill"])
def test_a_stopped_or_killed_run_keeps_every_complete_line(tmp_path, phase, mode):
    env = dict(os.environ, JOB_OBSERVABILITY_DIR=str(tmp_path / "runs"), JOB_OBSERVABILITY_ENABLED="1",
               PYTHONPATH=str(Path(__file__).resolve().parents[1]),
               JOB_INTELLIGENCE_DB_PATH=str(tmp_path / "child.duckdb"))    # its own scratch database
    child = subprocess.Popen([sys.executable, "-c", CHILD, phase, mode], stdout=subprocess.PIPE, text=True,
                             env=env, cwd=Path(__file__).resolve().parents[1])
    folder = Path(child.stdout.readline().strip())
    assert child.stdout.readline().strip() == "ready"
    child.send_signal(signal.SIGINT if mode == "stop" else signal.SIGKILL)
    child.wait(timeout=120)
    reached = rj.STEP_CODES.index(phase)
    for code in ("01-emails", "05-ats", "11-ai-scoring"):
        found = [line for line in lines(folder, code) if line.text.startswith("line ")]
        expected = 50 if rj.STEP_CODES.index(code) <= reached else 0
        assert len(found) == expected, (code, len(found))
    if mode == "stop":
        assert rj.find_zip(folder) is not None and "outcome: interrupted" in text_of(folder, rj.SUMMARY)
    else:
        assert rj.find_zip(folder) is None and (folder / rj.RUNNING).exists()
        assert rj.finish_crashed_runs(tmp_path / "runs") == [rj.find_zip(folder)]     # at the next start
        assert "THE RUN DID NOT FINISH" in text_of(folder, rj.SUMMARY)
        with zipfile.ZipFile(rj.find_zip(folder)) as archive:
            assert "05-ats.log" in archive.namelist() or phase == "01-emails"


def test_an_unfinished_last_line_does_not_make_a_file_unreadable(tmp_path):
    (tmp_path / "05-ats.log").write_bytes(b"2026-12-29 10:00:00.000-08:00 | 05-ats | E0000001 | whole\n"
                                          b"2026-12-29 10:00:01.000-08:00 | 05-ats | E00000")
    assert [rj.parse(raw).text for raw in rj.read_lines(tmp_path, "05-ats")] == ["whole"]


def test_a_run_that_is_still_working_is_never_treated_as_crashed(tmp_path):
    journal = journal_in(tmp_path)
    journal.line("05-ats", "working")
    assert rj.still_working(journal.directory)                     # this process is alive
    assert rj.finish_crashed_runs(tmp_path) == [] and rj.find_zip(journal.directory) is None
    journal.close()


@pytest.mark.parametrize("outcome", ["completed", "failed", "interrupted"])
def test_finished_failed_and_stopped_runs_each_get_a_zip(tmp_path, monkeypatch, outcome):
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "1")
    run = obs.Workflow("ingestion")
    with obs.bind(run):
        rj.note("an email was read", step="01-emails")
    run.outcome = outcome
    run.finish()
    with zipfile.ZipFile(rj.find_zip(run.directory)) as archive:
        assert sorted(archive.namelist()) == sorted(path.name for path in rj.zip_members(run.directory))
        assert f"outcome: {outcome}" in archive.read("00-summary.log").decode()


# ---------------------------------------------------------------- logging problems never change the run
def test_a_failure_of_the_logs_or_the_zip_changes_no_decision_or_saved_result(day, monkeypatch):
    def broken(self, data):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(rj._Stream, "write", broken)
    monkeypatch.setattr(rj.zipfile, "ZipFile", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("zip failed")))
    folder = day.run()
    assert sorted(day.asked) == ["scored", "verified"]                  # scoring went on
    with database.get_connection() as connection:
        assert connection.execute("SELECT count(*) FROM raw_jobs").fetchone()[0] == 4     # the email's job too
    assert rj.find_zip(folder) is None and "zip failed" in rj.zip_problem(folder)
    shown = []
    fake = SimpleNamespace(warning=shown.append, caption=shown.append, button=lambda *a, **k: False,
                           columns=lambda n: [SimpleNamespace(metric=lambda *a: None)] * n)
    from src.ui import run_logs
    run_logs.show_zip(fake, folder, place="test")
    assert any("zip failed" in str(text) for text in shown)


def test_the_page_says_the_log_is_incomplete(tmp_path):
    from src.ui import run_logs
    journal = journal_in(tmp_path)
    journal.problems.append("a line of 05-ats could not be written (OSError: disk full)")
    shown = []
    fake = SimpleNamespace(warning=shown.append, caption=shown.append, button=lambda *a, **k: False,
                           download_button=lambda *a, **k: None,
                           columns=lambda n: [SimpleNamespace(metric=lambda *a: None) for _ in range(n)])
    run_logs.show_run_results(fake, SimpleNamespace(journal=journal))
    assert any("The log of this run is incomplete" in str(text) for text in shown)
    journal.close()


def test_logging_adds_no_database_query_per_job(world, monkeypatch, tmp_path):  # noqa: F811
    from src.test_host_pauses import new_job
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "runs"))
    opened = []
    real = database.get_connection

    def counting(*args, **kwargs):
        opened.append(1)
        return real(*args, **kwargs)
    monkeypatch.setattr(database, "get_connection", counting)

    def queries(count, recorded):
        monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "1" if recorded else "0")
        opened.clear()
        jobs = [new_job(n + (100 if recorded else 0) + count * 1000) for n in range(count)]
        run = obs.Workflow("enrichment")
        with obs.bind(run):
            world(Web(), jobs)
        run.finish()
        return len(opened)
    extra_small = queries(2, True) - queries(2, False)
    extra_large = queries(6, True) - queries(6, False)
    assert extra_small == extra_large


# ---------------------------------------------------------------- older runs and the page
def test_an_older_saved_run_still_opens(tmp_path, monkeypatch):
    from src.ui import run_logs
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path))
    folder = tmp_path / ("run-" + "a" * 32)
    folder.mkdir()
    (folder / "events.jsonl").write_text(json.dumps(dict(v=1, workflow_id="a" * 32, seq=1, utc="2026-12-20T10:00:00+00:00",
                                                         elapsed_ms=0, event="workflow_started", kind="daily")) + "\n")
    (folder / "enrichment.log").write_text("Enriching 1/1: Data Engineer | Acme\n")
    (run,) = obs.saved_runs()
    assert run["steps"] is False
    shown = []

    class Screen:
        def selectbox(self, label, options, **kwargs):
            return options[0]

        def expander(self, title):
            shown.append(title)
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def __getattr__(self, name):
            return lambda *args, **kwargs: shown.append((name, args))
    run_logs.show_saved_logs(Screen())
    assert "Description enrichment log" in shown


def test_the_page_opens_a_step_with_its_totals_and_finds_a_job(day):
    from src.ui import run_logs
    folder = day.run()
    shown = []

    class Screen:
        def selectbox(self, label, options, **kwargs):
            return "05-ats" if label == "Step" else options[0]

        def text_input(self, label, **kwargs):
            return "Bravo"

        def __getattr__(self, name):
            return lambda *args, **kwargs: shown.append((name, args, kwargs))
    run_logs.show_step_logs(Screen(), folder, "x" * 32)
    markdown = [args[0] for name, args, _ in shown if name == "markdown"]
    assert markdown and markdown[0].startswith("**Step ended ")
    codes = [args[0] for name, args, _ in shown if name == "code"]
    assert any("05-ats" in text for text in codes) and any("Bravo Systems" in text for text in codes)
    labels = [args[0] for name, args, _ in shown if name == "download_button"]
    assert any(label.startswith("Download all logs (zip, ") for label in labels)


def test_every_reason_for_a_duplicate_has_plain_words():
    from src.run_journal_steps import MATCH_WORDS
    from src.ui.job_copies import REASON_LABELS
    assert set(REASON_LABELS) <= set(MATCH_WORDS)
