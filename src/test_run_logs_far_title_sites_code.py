"""J-07 addition (user approval, December 29, 2026): far-from-home counts per step (J-11), SKIP without AI
(J-12), each posting checked on a job site and its company rule (J-03, J-08), and which code ran.

Reporting only: the same made-up runs make the same decisions with these lines (test_readable_run_logs).
Offline: scratch databases, made-up pages and answers, no AI and no network.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import zipfile

import httpx
import pytest

from src import code_version, database, daily_run, enrich_jobs, run_journal as rj, run_journal_steps as steps
from src import run_journal_summary as summary, workflow_observability as obs
from src.enrichment import jsearch_copies
from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats.base import OfficialJobCandidate
from src.enrichment.job_description import extract_job_description_from_html
from src.repositories import recommendation_repository as repo
from src.test_duplicate_jobs import RESUME, candidate, db, isolated_db, rule_matches  # noqa: F401 (fixtures)
from src.test_far_jobs_not_searched import FAR, KEPT, home, job as far_job, score_everything  # noqa: F401
from src.test_host_pauses import Web, world  # noqa: F401 (fixture)
from src.test_jsearch_copies import KEY, Api, listing
from src.test_p16_independent_budgets import FULL_TEXT, seed_attempt
from src.test_readable_run_logs import MADE_UP_KEY, all_files_text, journal_in, lines, text_of
from src.test_title_gap_jobs_not_scored import GAPS, jobs as gap_jobs  # noqa: F401 (fixture)
from src.ui import daily_workflow_service as service


def summary_text(folder):
    return text_of(folder, rj.SUMMARY)


# ---------------------------------------------------------------- 1. far from home, per step (J-11)
def test_a_far_away_job_is_counted_separately_in_each_of_the_four_steps(world, db, home, monkeypatch, tmp_path):  # noqa: F811
    """The scene of test_far_jobs_not_searched: far jobs that search, JSearch and scoring would have taken."""
    from src import score_backlog
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "1")
    for name, place in (("Searchnear", KEPT["Near"]), ("Searchfar", FAR), ("Listednear", "San Diego, CA"),
                        ("Listedfar", FAR)):
        far_job(name, place, described=False)
    for name, place in (("Scorenear", KEPT["Near"]), ("Scorefar", FAR)):
        far_job(name, place)
    recent = datetime.now(timezone.utc) - timedelta(days=1)
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET discovered_at = ?", [recent])
    for name in ("Listednear", "Listedfar"):
        seed_attempt(name, status="blocked", http_status=403, official_status="OFFICIAL_NOT_FOUND",
                     official_source="search", official_at=recent, attempted_at=recent)
    rule_matches("Scorenear", "Scorefar")
    web, answers = Web(), Api(listing(employer_name="Nobody"))

    def client(*args, **kwargs):
        made = enrich_jobs.create_http_client()
        made._transport, made._mounts = httpx.MockTransport(web), {}
        return made
    monkeypatch.setattr(service, "create_http_client", client)
    monkeypatch.setenv("JSEARCH_API_KEY", KEY)
    monkeypatch.setattr(jsearch_copies, "_client", lambda: httpx.Client(transport=httpx.MockTransport(answers)))
    monkeypatch.setattr(service, "run_email_ingestion", lambda: SimpleNamespace(inserted_jobs=6))
    monkeypatch.setattr(score_backlog, "load_cached_profile", lambda **kwargs: object())
    monkeypatch.setattr(score_backlog, "load_cached_resume_text", lambda *args: "resume")
    monkeypatch.setattr(score_backlog, "run_dbt_build", lambda: None)
    score_everything(monkeypatch, score_backlog)
    obs.cli("daily")(daily_run._steps)(SimpleNamespace(search_limit=100, skip_ats_search=True, score_limit=20))
    folder = max((tmp_path / "runs").glob("run-*"), key=lambda path: path.stat().st_mtime)
    text = summary_text(folder)
    (counts,) = [line for line in text.splitlines() if "Left out because they are far from home" in line]
    # The existing counts of the run summary (3 for descriptions and links, 1 JSearch, 1 scoring), split.
    assert "description recovery 2" in counts and "paid search 3" in counts
    assert "Google job listings (JSearch) 1" in counts and "AI scoring 1" in counts
    assert "separate counts" in counts and "different jobs: 3" in counts
    selection = text_of(folder, "03-selection")
    assert f"Left out: far from home (place: {FAR})" in selection and "otherwise: description recovery" in selection
    assert f"Left out: far from home (place: {FAR})" in text_of(folder, "09-google-listings")
    assert f"Not scored: far from home (place: {FAR})" in text_of(folder, "11-ai-scoring")
    for near in ("Searchnear", "Listednear", "Scorenear"):
        assert f"job {near} " not in "\n".join(line for line in selection.splitlines() if "far from home" in line)


# ---------------------------------------------------------------- 2. SKIP without AI (J-12)
def test_the_scoring_queue_reports_each_title_gap_without_asking_the_ai(gap_jobs):  # noqa: F811
    skipped = {}
    repo.load_candidate_jobs(RESUME, None, 100, 0, reuse_any_model=True, skipped=skipped)
    found = {job["record_key"]: gaps for job, gaps in skipped["title_gap_jobs"]}
    assert set(found) == set(GAPS) and found["databricks"] == ["Databricks"]


def test_four_assessment_results_are_kept_apart(tmp_path):
    journal = journal_in(tmp_path)
    ai = dict(record_key="ai", title="Data Engineer", company_name="Scored Co", source="linkedin")
    ai_skip = dict(record_key="ai-skip", title="Data Engineer", company_name="Skip Co", source="linkedin")
    before = dict(record_key="before", title="Data Engineer", company_name="Old Co", source="linkedin",
                  has_current_complete_ai_assessment=True, apply_url="https://www.linkedin.com/jobs/view/9/",
                  description_state="FULL_JD", recovery_trace=[])
    gap = dict(record_key="gap", title="Databricks Data Engineer", company_name="Gap Co", source="linkedin",
               critical_skill_gaps=["Databricks"])
    other = dict(record_key="other", title="Data Engineer", company_name="Failed Co", source="linkedin")
    match = SimpleNamespace(overall_score=81, recommendation="review", analysis=SimpleNamespace(confidence="high"))
    skip = SimpleNamespace(overall_score=30, recommendation="skip", analysis=SimpleNamespace(confidence="high"))
    with rj.bound(journal):
        steps.scored(ai, match, "Gemini")
        steps.scored(ai_skip, skip, "Gemini")
        steps.enrichment_done(before, SimpleNamespace(official_resolution=None, result=None, pending_description=None),
                              SimpleNamespace(description_updated=False, newly_recovered_complete=False,
                                              newly_verified=False, newly_matched=False), "not_improved")
        steps.not_scored(other, "the AI call failed", result=rj.FAILED)
        steps.scoring_finished(SimpleNamespace(scores_saved=2, jobs_failed=1, jobs_skipped=0, dbt_was_run=False), (),
                               remaining=0, far=0, eligible=3, cap=None, remaining_keys=(), far_jobs=(),
                               title_gap_jobs=[(gap, ["Databricks"])])
    journal.finish("completed")
    rows = {line.record_key: line.text for line in lines(journal.directory, rj.SUMMARY) if line.record_key}
    assert "Assessment: scored by AI (81% REVIEW)" in rows["ai"]
    assert "Assessment: scored by AI (30% SKIP)" in rows["ai-skip"]
    assert "Assessment: already had a score" in rows["before"]
    assert "Assessment: SKIP by title, no AI call" in rows["gap"]
    assert "The title asks for something not on your resume: Databricks" in rows["gap"]
    assert not re.search(r"\d+%", rows["gap"])                                     # no number
    assert "Assessment: not scored" in rows["other"] and "the AI call failed" in rows["other"]
    text = summary_text(journal.directory)
    assert ("Assessments: scored by AI in this run 2 (of them AI SKIP 1); already had a score 1; SKIP by title "
            "without an AI call 1; not scored for another reason 1.") in text
    gap_line = [line.text for line in lines(journal.directory, "11-ai-scoring") if line.record_key == "gap"]
    assert gap_line == ["SKIP by title, no AI call: The title asks for something not on your resume: Databricks."]
    assert not journal.providers                                                   # no AI cost for it


# ---------------------------------------------------------------- 3. job sites and company names (J-03, J-08)
def posting_page(title, company, *, place="Remote", country="US"):
    node = {"@context": "https://schema.org", "@type": "JobPosting", "title": title, "description": FULL_TEXT,
            "jobLocation": {"@type": "Place", "address": {"addressLocality": place, "addressCountry": country}}}
    if company is not None:
        node["hiringOrganization"] = {"@type": "Organization", "name": company}
    return f"<html><head><script type='application/ld+json'>{json.dumps(node)}</script></head></html>"


def check(journal, url, page, *, title="Senior Data Engineer", company="Acme Analytics", place="Remote",
          source="ats"):
    alert = dict(record_key=f"r{abs(hash(url)) % 10**8}", title=title, company_name=company, location=place,
                 source="linkedin", apply_url="https://www.linkedin.com/jobs/view/1/")
    result = extract_job_description_from_html(url, url, 200, page)
    with rj.bound(journal), rj.in_step("05-ats"):
        resolver.validate_candidate_result(job=alert, candidate=OfficialJobCandidate(url, title, source),
                                           result=result)
    return [line.text for line in lines(journal.directory, "05-ats") if line.record_key == alert["record_key"]]


GREENHOUSE = "https://job-boards.greenhouse.io/acmeanalytics/jobs/{}"


def test_each_posting_on_a_job_site_says_which_rule_decided(tmp_path, monkeypatch):
    from src.test_workday_company_names import BY_NAME, job as workday_job, page as workday_page
    monkeypatch.setattr(resolver, "snapshot_aliases", lambda job: {"acme analytics"} if "Acme Data" in str(
        job.get("company_name")) else set())
    journal = journal_in(tmp_path)
    exact = check(journal, GREENHOUSE.format(1), posting_page("Senior Data Engineer", "Acme Analytics"))
    alias = check(journal, GREENHOUSE.format(2), posting_page("Senior Data Engineer", "Acme Analytics"),
                  company="Acme Data")
    similar = check(journal, GREENHOUSE.format(3), posting_page("Senior Data Engineer", "Acme Analytic"))
    other = check(journal, GREENHOUSE.format(4), posting_page("Senior Data Engineer", "Northwind Traders"))
    title = check(journal, GREENHOUSE.format(5), posting_page("Litigation Paralegal", "Acme Analytics"))
    place = check(journal, GREENHOUSE.format(6), posting_page("Senior Data Engineer", "Acme Analytics",
                                                              place="Berlin", country="DE"), place="Denver, CO")
    listing_page = check(journal, "https://job-boards.greenhouse.io/acmeanalytics",
                         posting_page("Senior Data Engineer", "Acme Analytics"))
    cisco = BY_NAME["cisco"]
    alert = workday_job(cisco)
    result = extract_job_description_from_html(cisco.url, cisco.url, 200, workday_page(cisco))
    with rj.bound(journal), rj.in_step("05-ats"):
        resolver.validate_candidate_result(job=alert, candidate=OfficialJobCandidate(cisco.url, cisco.title, "ats"),
                                           result=result)
        steps.search(alert, provider="serper", query="Cisco Data Engineer jobs", result_count=1, cache_hit=False,
                     error_category=None, decisions=[dict(url="https[:]//careers.unknownboard.example/jobs/7",
                                                          reason="unrecognized_ats_or_employer_domain",
                                                          selected_for_verification=False)])
    workday = [line.text for line in lines(journal.directory, "05-ats") if line.record_key == alert["record_key"]]

    def one(found):
        (line,) = [text for text in found if text.startswith("Posting ")]
        return line
    assert "on Greenhouse" in one(exact) and 'company rule: exact name' in one(exact)
    assert "title: passed" in one(exact) and "place: passed" in one(exact) and "one exact posting: passed" in one(exact)
    assert "Result: matched but not verified" in one(exact)
    assert "company rule: known alias" in one(alias)
    assert "company rule: similar name (0.96)" in one(similar)
    assert "Result: rejected, first by the company the job site reports (ownership not established)" in one(similar)
    assert 'page states "Northwind Traders"' in one(other) and "company rule: rejected" in one(other)
    assert "Result: rejected, first by the company" in one(other)
    assert "title: failed" in one(title) and "Result: rejected, first by the title" in one(title)
    assert "place: failed" in one(place) and "Result: rejected, first by the place" in one(place)
    assert "one exact posting: failed" in one(listing_page) and "Result: rejected, first by one exact posting" \
        in one(listing_page)
    (cisco_line,) = [text for text in workday if text.startswith("Posting ") and " on Workday:" in text]
    assert "company rule: Workday legal-name rule (J-03)" in cisco_line
    assert any("not recognized (careers.unknownboard.example)" in text for text in workday)
    journal.finish("completed")
    text = summary_text(journal.directory)
    (greenhouse,) = [line for line in text.splitlines() if "Job site Greenhouse:" in line]
    assert "postings checked 7" in greenhouse and "matched 2" in greenhouse and "verified 0" in greenhouse
    # A similar name passes the identity check, but a job site's own company must match exactly (P1c-1).
    assert ("rejected 5 (company 1; company the job site reports 1; one exact posting 1; place 1; title 1)"
            in greenhouse)
    (workday_line,) = [line for line in text.splitlines() if "Job site Workday:" in line]
    assert "accepted by the Workday legal-name rule (J-03) 1" in workday_line
    assert any("Sites not recognized: 1 site(s), 1 posting address(es). The most frequent: careers.unknownboard.example 1."
               in line for line in text.splitlines())


# ---------------------------------------------------------------- 4. which code ran
@pytest.fixture
def git(monkeypatch):
    """A made-up git: its answers can change between the app's start and a run's start."""
    answers = {"rev-parse": "a" * 40, "status": "", "ls-files": "src/run_journal.py\n"}

    def run(*args):
        name = args[0]
        if answers.get(name) is None:
            return None
        return answers[name]
    monkeypatch.setattr(code_version, "_git", run)
    monkeypatch.setattr(code_version, "_STARTUP", None)
    return answers


def recorded_run(tmp_path, monkeypatch, *, settings=()):
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "1")
    run = obs.Workflow("daily")
    with obs.bind(run):
        for name, value in settings:
            rj.setting(name, value)
        rj.note("work", step="05-ats")
    run.finish()
    return run.directory


def test_a_commit_that_changed_after_the_app_started_is_warned_about(git, tmp_path, monkeypatch):
    code_version.startup()
    git["rev-parse"] = "b" * 40                                       # git pull, app not restarted
    folder = recorded_run(tmp_path, monkeypatch)
    warning = "The app was not restarted after an update. This run may have used older code."
    assert warning in summary_text(folder)
    info = json.loads((folder / "run-info.json").read_text())
    assert info["code"]["app_start_commit"] == "a" * 40 and info["code"]["run_start_commit"] == "b" * 40
    assert warning in info["code"]["warnings"]
    with zipfile.ZipFile(rj.find_zip(folder)) as archive:
        assert "run-info.json" in archive.namelist()


def test_no_change_gives_no_warning(git, tmp_path, monkeypatch):
    code_version.startup()
    folder = recorded_run(tmp_path, monkeypatch)
    text = summary_text(folder)
    assert "not restarted" not in text and f"Code: commit {'a' * 12}" in text


def test_a_code_file_changed_on_disk_after_the_start_is_named(git, tmp_path, monkeypatch):
    source = tmp_path / "code.py"
    source.write_text("x = 1\n")
    git["ls-files"] = str(source) + "\n"
    code_version.startup()
    future = datetime.now().timestamp() + 60
    import os
    os.utime(source, (future, future))
    folder = recorded_run(tmp_path, monkeypatch)
    assert f"A code file changed on disk after the app started: {source.name}" in summary_text(folder)


def test_untracked_files_alone_are_not_modified_and_changed_tracked_files_are_listed(git, tmp_path, monkeypatch):
    code_version.startup()
    git["status"] = "?? notes.txt\n?? scratch/\n"
    text = summary_text(recorded_run(tmp_path / "a", monkeypatch))
    assert "Modified tracked files: none." in text and "Untracked files: 2." in text
    git["status"] = " M src/enrich_jobs.py\n?? notes.txt\nM  src/run_journal.py\n"
    text = summary_text(recorded_run(tmp_path / "b", monkeypatch))
    assert "Modified tracked files: src/enrich_jobs.py, src/run_journal.py." in text and "Untracked files: 1." in text


def test_git_without_an_answer_is_unknown(git, tmp_path, monkeypatch):
    git["rev-parse"] = git["status"] = None
    code_version.startup()
    text = summary_text(recorded_run(tmp_path, monkeypatch))
    assert "Code: commit unknown" in text and "Modified tracked files: unknown." in text


def test_settings_come_from_a_fixed_list_and_a_made_up_key_never_reaches_a_file(git, tmp_path, monkeypatch):
    monkeypatch.setenv("SERPER_API_KEY", MADE_UP_KEY)
    code_version.startup()
    folder = recorded_run(tmp_path, monkeypatch, settings=(
        ("search limit", 25), ("search provider order", "serper, tavily"), ("SERPER_API_KEY", MADE_UP_KEY),
        ("AI scoring model", MADE_UP_KEY), ("job board search", True)))
    text = summary_text(folder)
    assert "Settings: search limit 25; search provider order serper, tavily" in text and "job board search on" in text
    info = json.loads((folder / "run-info.json").read_text())
    assert "SERPER_API_KEY" not in info["settings"] and set(info["settings"]) <= set(rj.SETTINGS)
    for name, value in all_files_text(folder).items():
        assert MADE_UP_KEY not in value, name
