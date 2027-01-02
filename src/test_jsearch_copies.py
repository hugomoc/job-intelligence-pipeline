"""Descriptions from JSearch (Google's job listings) for jobs whose own site refuses us.

The real loader, rules, save and card against a scratch database. Every answer is made up: a
test that contacts JSearch or any other site fails.
"""
from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest

from src import closed_jobs, database, enrich_jobs, run_summary
from src.candidate_location import ResumeLocation, resolve_home_area
from src.enrichment import jsearch_copies as jsearch
from src.enrichment.public_search import TAVILY_URL
from src.residency_eligibility import Residency
from src.test_host_pauses import world  # noqa: F401
from src.test_p16_independent_budgets import attempt, disposable_enrichment_database, loaded, new_job, seed, seed_attempt, seed_pending
from src.test_r01_employer_first_recovery import FULL_JD as SAMPLE_JD, card_job
from src.test_streamlit_labels import compact_card_app
from src.ui import daily_workflow_service as service
from src.ui.job_links import select_job_open_target
from src.work_location import Candidate

KEY = "made-up-secret-key"
FULL_JD = SAMPLE_JD.strip()
TITLE, COMPANY, CITY = "Senior Data Engineer", "Raymond James Financial", "San Diego, CA"
ALERT = "https://www.glassdoor.com/job-listing/{}"
YESTERDAY = datetime.now(timezone.utc) - timedelta(days=1)


def listing(**changes):
    return dict(dict(job_id="x", job_title=TITLE, employer_name="Raymond James", job_city="San Diego",
                     job_state="California", job_country="US", job_is_remote=False, job_description=FULL_JD,
                     job_apply_link="https://www.ziprecruiter.com/c/made-up", job_publisher="ZipRecruiter"), **changes)


class Api:
    """JSearch with one made-up answer, or one per company."""

    def __init__(self, *listings, answer=None):
        self.answer = answer or httpx.Response(200, json={"status": "OK", "data": {"jobs": list(listings)}})
        self.requests = []

    def __call__(self, request):
        assert request.url.host == "api.openwebninja.com"
        self.requests.append(request)
        answer = self.answer(request) if callable(self.answer) else self.answer
        return httpx.Response(answer.status_code, content=answer.content)

    @property
    def queries(self):
        return [request.url.params["query"] for request in self.requests]


def job(n=1, **fields):
    return new_job(n, **{**dict(source="glassdoor", title=TITLE, company=COMPANY, location=CITY,
                                apply_url=ALERT.format(n)), **fields})


def refused(n, status="blocked", **fields):
    """The site refused us after a finished search, yesterday: the job is in its search cooldown."""
    seed_attempt(f"job{n}", **{**dict(status=status, http_status=403, official_status="OFFICIAL_NOT_FOUND",
                                      official_source="search", official_at=YESTERDAY, attempted_at=YESTERDAY), **fields})


@pytest.fixture
def ask(monkeypatch):
    """Run the step on these jobs with this made-up JSearch."""
    monkeypatch.setenv("JSEARCH_API_KEY", KEY)

    def run(api, jobs=(), refuse=True):
        monkeypatch.setattr(jsearch, "_client", lambda: httpx.Client(transport=httpx.MockTransport(api)))
        if jobs:
            seed(jobs)
            for one in jobs if refuse else ():
                refused(int(one["record_key"][3:]))
        return jsearch.run(resume_hash=None)
    with disposable_enrichment_database():
        yield run


def test_a_listing_gives_the_text_only_and_the_card_names_the_publisher(ask):
    api = Api(listing())
    report = ask(api, [job()])
    request, = api.requests
    assert dict(request.url.params) == {"query": f"{TITLE} {COMPANY} San Diego", "country": "us", "num_pages": "1"}
    assert request.url.path == "/jsearch/search-v2" and request.headers["x-api-key"] == KEY
    assert (report["asked"], report["accepted"], report["rejected"]) == (1, 1, {})
    row = card_job("job1")
    assert row["description_state"] == "FULL_JD" and row["description"] == FULL_JD
    assert row["description_source"] == "copy_jsearch"
    assert not row["official_job_url"] and not row["resolved_candidate_url"] and not row["verified_posting_key"]
    assert attempt("job1")["official_url_status"] == "OFFICIAL_NOT_FOUND"
    assert "ziprecruiter" not in str(select_job_open_target(row).url)
    with database.get_connection() as connection:
        # J-40: the address of an application is not the page that the text came from, and is saved nowhere.
        assert not connection.execute("SELECT url FROM company_page_links").fetchall()
        jsearch.attach_publishers(connection, [row])
    card = compact_card_app(description_source="copy_jsearch", jsearch_publisher=row["jsearch_publisher"])
    assert any("Description from Google job listings (via ZipRecruiter)" in item.value for item in card.caption)


def test_only_the_same_full_open_job_is_accepted(ask):
    wrong = {"another company": dict(employer_name="Raymond Jones"), "another title": dict(job_title="Senior Data Analyst"),
             "location not confirmed": dict(job_city="Denver", job_state="Colorado"),
             "no full description": dict(job_description=FULL_JD.rstrip(". ") + " ..."),
             "the job is closed": dict(job_description="This job is no longer accepting applications.\n" + FULL_JD)}
    companies = [f"Acme {word}" for word in ("One", "Two", "Three", "Four", "Five")]
    changes = dict(zip(companies, wrong.values()))

    def answer(request):
        company = next(name for name in companies if name in request.url.params["query"])
        return httpx.Response(200, json={"data": [listing(**{"employer_name": company, **changes[company]})]})
    api = Api(answer=answer)
    report = ask(api, [job(n, company=company) for n, company in enumerate(companies, 1)])
    assert report["accepted"] == 0 and report["rejected"] == {reason: 1 for reason in wrong}
    assert all(not loaded(f"job{n}")["description"] for n in range(1, 6))
    short = jsearch.decide(job(company_name=COMPANY), [listing(job_description="We need a data engineer.")])
    assert short.result is None and short.reason == "no full description"


def test_a_specific_title_takes_the_longest_text_and_a_rejected_answer_is_read_again_for_free(ask, monkeypatch):
    """Accenture and ClearanceJobs in the test of December 25, 2026."""
    title = "Data Engineer & Data Governance Specialist - Financial Services"
    longer = FULL_JD + " " + " ".join(f"Another requirement {n} for the platform team." for n in range(90))
    api = Api(listing(job_title=title), listing(job_title=title, job_description=longer, job_publisher="BeBee"))
    assert ask(api, [job(title=title)])["accepted"] == 1 and loaded("job1")["description"] == longer
    jobs = "Analytics and Insights Data Engineer III"
    assert jsearch.decide(job(title=jobs + " Jobs", company_name=COMPANY), [listing(job_title=jobs)]).result is not None

    sentara = job(title="Data Engineer - Remote", company_name="Sentara Hospitals", location="Virginia Beach, VA 23454")
    remote = dict(job_title="Data Engineer - Remote", job_city=None, job_state=None, job_is_remote=True)
    assert jsearch.decide(sentara, [listing(employer_name="Sentara Health", **remote)]).result is not None
    for other in ("Sentara Staffing", "Virginia Health"):
        assert jsearch.decide(sentara, [listing(employer_name=other, **remote)]).reason == "another company"

    api = Api(listing(employer_name="RJ Holding"))
    assert ask(api, [job(2, company="Acme Two")])["rejected"] == {"another company": 1}
    assert not loaded("job2")["description"]
    monkeypatch.setattr("src.enrichment.readable_copies.same_company", lambda *_: True)      # a corrected rule
    report = ask(api)
    assert (report["asked"], report["accepted"]) == (0, 1) and loaded("job2")["description"] == FULL_JD
    assert len(api.requests) == 1 and report["month_used"] == 2


def test_two_different_texts_for_a_general_title_are_not_used(ask):
    other = " ".join(f"Another requirement {n} for the platform team in Python and SQL." for n in range(60))
    found = jsearch.decide(job(company_name=COMPANY), [listing(), listing(job_description=FULL_JD + "\n" + other)])
    assert found.result is None and found.reason == "different texts"
    same = jsearch.decide(job(company_name=COMPANY), [
        listing(job_title="Product Manager"), listing(job_publisher="BeBee"),
        listing(job_description=FULL_JD.replace(" ", "\n"))])
    assert same.result.description == FULL_JD and same.publisher == "BeBee"


def test_which_jobs_are_asked_and_in_what_order(ask, monkeypatch):
    home = resolve_home_area(ResumeLocation("San Diego", "CA", None))
    monkeypatch.setattr("src.candidate_location.candidate_for_resume", lambda *_: Candidate.of(Residency(), home))
    old = datetime.now(timezone.utc) - timedelta(days=15)
    jobs = [job(1, location="Denver, CO"), job(2, company="Acme Two"), job(3, company="Acme Three", location="Remote"),
            job(4, company="Acme Four", title="Product Manager"), job(5, company="Acme Five", discovered_at=old),
            job(6, company="Acme Six"), job(7, company="Acme Seven"), job(8, company="Acme Eight"),
            job(9, company="Acme Nine", apply_url="https://www.ziprecruiter.com/km/made-up"),
            job(10, company="Acme Ten"), job(11, company="Acme Eleven"), job(12, company="Acme Twelve")]
    seed(jobs)
    for n in (1, 2, 3, 4, 5, 10, 11, 12):
        refused(n)
    refused(6, status="no_description", http_status=200)                    # its site let us read it
    refused(7, official_status="SEARCH_DEFERRED")
    seed_pending("job7", since=YESTERDAY)                                   # its search is not finished
    refused(9, status="policy_skipped", http_status=None)                   # a protected link; job8 was never tried
    with database.get_connection() as connection:
        connection.execute("INSERT INTO application_status (record_key, status) VALUES ('job10', 'applied')")
        connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = 'job11'", [FULL_JD])
    closed_jobs.mark_closed("job12")
    api = Api()
    report = ask(api)
    assert api.queries == [f"{TITLE} Acme Two San Diego", f"{TITLE} Acme Three remote", f"{TITLE} Acme Nine San Diego",
                           f"{TITLE} {COMPANY} Denver"]
    assert report["rejected"] == {"no results": 4}


def test_a_job_and_its_copies_are_asked_once_also_when_nothing_is_found(ask):
    api = Api()
    assert ask(api, [job(1), job(2, source="bebee", apply_url="https://bebee.com/us/jobs/2")])["asked"] == 1
    assert ask(api)["asked"] == 0 and len(api.requests) == 1
    with database.get_connection() as connection:
        assert connection.execute(f"SELECT result FROM {jsearch.TABLE}").fetchall() == [("no results",)]


def test_the_limits_per_run_and_per_month(ask, monkeypatch):
    api = Api()
    jobs = [job(n, company=f"Acme {word}") for n, word in enumerate(("One", "Two", "Three", "Four", "Five"), 1)]
    assert jsearch.limits() == (10, 190)
    monkeypatch.setenv("JSEARCH_MAX_REQUESTS_PER_RUN", "2")
    monkeypatch.setenv("JSEARCH_MAX_REQUESTS_PER_MONTH", "3")
    first, second, third = ask(api, jobs), ask(api), ask(api)
    assert [report["asked"] for report in (first, second, third)] == [2, 1, 0]
    assert first["waiting"] == 3 and third["month_used"] == 3 and "monthly limit" in third["stopped"]
    jsearch._counter().unlink()                                   # the saved jobs still count
    assert ask(api)["asked"] == 0 and len(api.requests) == 3


@pytest.mark.parametrize("status", (401, 403, 429))
def test_a_refusal_stops_the_step_and_never_shows_the_key(ask, capsys, status):
    api = Api(answer=httpx.Response(status, json={"message": f"bad key {KEY}"}))
    report = ask(api, [job(1), job(2, company="Acme Two")])
    assert len(api.requests) == 1 and str(status) in report["stopped"] and report["accepted"] == 0
    with database.get_connection() as connection:                           # not answered: it may be asked later
        assert not database.table_exists(connection, jsearch.TABLE)
    shown = capsys.readouterr()
    assert KEY not in json.dumps(report) + shown.out + shown.err


def test_the_daily_run_asks_after_enrichment_and_the_summary_shows_it(world, monkeypatch):  # noqa: F811
    steps = []

    def web(request):
        steps.append("site")
        if str(request.url) == TAVILY_URL:
            return httpx.Response(200, json={"results": []})
        return httpx.Response(403 if "glassdoor" in str(request.url) else 404)
    api = Api(listing())
    monkeypatch.setattr(jsearch, "_client", lambda: steps.append("jsearch") or httpx.Client(transport=httpx.MockTransport(api)))
    monkeypatch.setattr(service, "refresh_rule_matches", lambda: steps.append("matches") or 1)
    seed([job()])
    without_key = world(web)
    assert "google_listings" not in without_key.run_summary.data and "jsearch" not in steps
    monkeypatch.setenv("JSEARCH_API_KEY", KEY)
    result = world(web)
    assert steps[-2:] == ["jsearch", "matches"] and result.descriptions_updated == 1
    data = run_summary.saved_runs()[0]["google_listings"]
    assert (data["asked"], data["accepted"], data["rejected"]) == (1, 1, {})
    assert any("JSearch" in line and "accepted 1" in line for line in result.log_lines)


def test_an_unexpected_failure_never_ends_the_run(ask):
    def broken(request):
        raise httpx.ConnectError(f"made-up failure {KEY}")
    jobs = [job(n, company=f"Acme {word}") for n, word in enumerate(("One", "Two", "Three", "Four"), 1)]
    report = ask(Api(answer=broken), jobs)
    assert report["asked"] == 3 and report["rejected"] == {"JSearch did not answer": 3} and report["stopped"]
    unreadable = ask(Api(answer=httpx.Response(200, text="<html>")))
    assert unreadable["rejected"] == {"no results": 4} and KEY not in json.dumps([report, unreadable])


def test_the_test_command_uses_a_copy_and_saves_nothing(ask, monkeypatch, tmp_path, capsys):
    api = Api(listing())
    ask(Api(), [job(1), job(2, company="Acme Two", source="bebee")], refuse=False)
    refused(1), refused(2)
    root = tmp_path / "main"
    (root / "data" / "backups").mkdir(parents=True)
    source = root / "data" / "backups" / "jobs_newest.duckdb"
    source.write_bytes(database.Path(database.DATABASE_PATH).read_bytes())
    before = source.read_bytes()
    monkeypatch.setattr(jsearch, "main_checkout", lambda: root)
    monkeypatch.setattr(jsearch, "_client", lambda: httpx.Client(transport=httpx.MockTransport(api)))
    assert jsearch.main(["--test", "5"]) == 0
    shown = capsys.readouterr().out
    assert "Raymond James Financial" in shown and "accepted" in shown and "ZipRecruiter" in shown
    assert "another company" in shown and "glassdoor: asked 1, accepted 1" in shown and "bebee: asked 1, accepted 0" in shown
    assert source.read_bytes() == before and KEY not in shown
    assert sorted(path.name for path in (root / "data").iterdir()) == ["backups", jsearch.COUNTER]
    assert len(api.requests) == 2
    monkeypatch.setattr(database, "DATABASE_PATH", root / "data" / "jobs.duckdb")
    assert list(jsearch._counted().values()) == [2]                         # the daily run sees them too
