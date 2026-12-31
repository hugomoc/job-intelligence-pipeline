"""The posting check gives real open/closed answers (J-24): every due posting, the job's other links,
the job board's own data, pages whose Apply link a script draws, and an honest log.

Pages and board data are saved, constructed files in ``test_fixtures/posting_check``. Nothing is requested.
"""

from collections import Counter
from datetime import timedelta
import json
from pathlib import Path
import re

import duckdb
import httpx
import pytest

from src import actionability, closed_jobs, database, run_journal as rj
from src.actionability import Settings, check_job, refresh
from src.enrichment.closed_notice import CLOSED, OPEN, UNKNOWN, page_state
from src.enrichment.host_pauses import RateLimitGuard
from src.enrichment.job_description import extract_job_description_from_html
from src.test_actionability import job, page
from src.test_closed_jobs import copy_of, saw, state_of
from src.test_duplicate_jobs import NOW, db, isolated_db, snapshot  # noqa: F401 (fixtures)

FILES = Path("test_fixtures/posting_check")
GREENHOUSE = "https://job-boards.greenhouse.io/acme/jobs/123"
GREENHOUSE_LIST = "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
OPEN_ID, GONE_ID = "cc804573-0000-4ed1-b162-34364bb5308b", "fe858684-0000-4eda-ac99-b3f218306661"
ASHBY = "https://jobs.ashbyhq.com/northwind/"
ASHBY_LIST = "https://api.ashbyhq.com/posting-api/job-board/northwind"
BUILT_IN = "https://builtin.com/job/lead-data-engineer/13200001"
TRACKER = ("https://abcd1234.r.us-west-2.awstrack.me/L0/https:%2F%2Fbuiltin.com%2Fjob%2Flead-data-engineer%2F13200001"
           "%3Fi=11111111-2222-4333-8444-555555555555%26utm_source=ses%26preference_id=66666666-7777-4888-8999-000000000000"
           "/1/0101010101010101-aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee-000000/InventedSignature00000000000=474")


def saved(name):
    return (FILES / name).read_text()


def web(answer, requests):
    """``answer(url)``: a status, HTML, (status, HTML), a dict or list (JSON), or an address to redirect to."""
    def handler(request):
        url = str(request.url)
        requests.append(url)
        found = answer(url)
        if isinstance(found, int):
            return httpx.Response(found, text="Not found" if found == 404 else "", headers={"content-type": "text/html"})
        if isinstance(found, (dict, list)):
            return httpx.Response(200, json=found)
        if isinstance(found, tuple):
            return httpx.Response(found[0], text=found[1], headers={"content-type": "text/html"})
        if found.startswith("https://"):
            return httpx.Response(302, headers={"location": found})
        return httpx.Response(200, text=found, headers={"content-type": "text/html"})
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def run(jobs, answer, settings=None, at=NOW, connection=None, **options):
    """(metrics, requests) of one run of the check, on its own database unless one is given."""
    requests, own = [], connection or duckdb.connect(":memory:")
    with web(answer if callable(answer) else answer.__getitem__, requests) as client:
        metrics = refresh(jobs, own, client, settings or Settings(), at, **options)
    return metrics, requests


def verified(number, **fields):
    return job(**{**dict(record_key=f"v{number}", official_job_url=f"https://job-boards.greenhouse.io/acme/jobs/{number}",
                         verified_posting_key=f"greenhouse:{number}"), **fields})


def on_ashby(posting_id, **fields):
    url = ASHBY + posting_id
    return job(**{**dict(record_key=posting_id[:8], company_name="Northwind Health", source="ashby", official_job_url=url,
                         verified_posting_key="ashby:" + posting_id), **fields})


def site_job(key, *urls, **fields):
    """A job without a verified employer page: its own link, and one copy for each further link."""
    base = dict(official_url_status=None, official_job_url=None, verified_posting_key=None, verified_posting_key_source=None,
                verified_posting_key_trust=None, source="linkedin", **fields)
    copies = [job(**{**base, "record_key": f"{key}-{at}", "apply_url": url, "discovered_at": f"2026-12-{20 - at}"})
              for at, url in enumerate(urls)]
    return {**copies[0], "job_copies": copies[1:]}


def stored(connection, key):
    return connection.execute("SELECT state FROM job_closures WHERE record_key = ? AND page_url <> ? ORDER BY checked_at DESC",
                              [key, closed_jobs.LEFT_OUT]).fetchall()


OUTCOMES = ("open", "closed", "possibly_closed", "no_answer", "blocked", "not_asked")


def adds_up(metrics):
    return sum(metrics[name] for name in OUTCOMES) == metrics["candidates"]


# --- A: every posting that is due ----------------------------------------------------------

def test_200_postings_due_are_all_checked_in_one_run():
    def answer(url):
        return page(ident=url.rsplit("/", 1)[1])
    metrics, requests = run([verified(1000 + n) for n in range(200)], answer)
    assert metrics["checks"] == metrics["ACTIVE"] == metrics["open"] == 200 and len(set(requests)) == 200
    assert metrics["deferred"] == metrics["not_asked"] == 0 and adds_up(metrics)


def test_there_is_no_limit_by_default_and_the_configuration_sets_none():
    assert Settings().batch_size is None and actionability.settings().batch_size is None
    with pytest.raises(ValueError):
        Settings(batch_size=0)


def test_the_optional_batch_size_still_works():
    metrics, requests = run([verified(1000 + n) for n in range(5)], lambda url: page(ident=url.rsplit("/", 1)[1]),
                            Settings(batch_size=2))
    assert len(requests) == metrics["checks"] == 2 and metrics["deferred"] == metrics["not_asked"] == 3 and adds_up(metrics)


def test_a_host_that_blocks_twice_is_not_asked_again_and_the_others_are_all_checked(db):  # noqa: F811
    jobs = [site_job(f"bebee{n}", f"https://bebee.com/us/jobs/data-engineer-{n}", ai_score=99) for n in range(8)]
    jobs += [site_job(f"dice{n}", f"https://jobs.example/{n}", ai_score=60) for n in range(12)]
    page_html = Path("test_fixtures/closed_jobs/open.html").read_text()
    words = "Alpha Bravo Coral Delta Ember Flint Grove Haven Ivory Jade Karma Lotus Maple Noble Ocean Pearl Quartz River Stone Tiger"
    for one, word in zip(jobs, words.split(), strict=True):
        copy_of(one["record_key"], url=one["apply_url"], text=f"text {word}", title=f"Data Engineer {word}")
    with database.get_connection() as connection:
        _blocked_twice(jobs, page_html, connection)


def _blocked_twice(jobs, page_html, connection):
    metrics, requests = run(jobs, lambda url: 403 if "bebee" in url else page_html.replace("Northwind Health", "Acme"),
                            connection=connection)
    assert Counter(httpx.URL(url).host for url in requests) == {"bebee.com": 2, "jobs.example": 12}
    assert (metrics["open"], metrics["blocked"], metrics["not_asked"]) == (12, 2, 6) and adds_up(metrics)
    # The two blocked attempts are stored, so the next run starts with others.
    assert connection.execute("SELECT count(*) FROM job_closures WHERE page_url LIKE '%bebee%'").fetchone()[0] == 2
    _, again = run(jobs, lambda url: 403, at=NOW + timedelta(hours=1), connection=connection)
    assert len(again) == 2 and not set(again) & set(requests)


def test_a_redirect_to_a_host_that_blocked_us_twice_is_not_followed():
    jobs = [site_job(f"a{n}", f"https://bebee.com/us/jobs/{n}", ai_score=99) for n in range(2)]
    jobs.append(site_job("b", "https://alerts.example/9", ai_score=60))
    metrics, requests = run(jobs, lambda url: "https://bebee.com/us/jobs/9" if "alerts" in url else 403)
    assert requests[-1] == "https://alerts.example/9" and len(requests) == 3 and adds_up(metrics)


def test_a_429_keeps_its_own_pause():
    requests = []
    jobs = [site_job(f"a{n}", f"https://jobs.example/{n}") for n in range(4)]
    with web(lambda url: 429, requests) as client:
        guard = RateLimitGuard().install(client)
        metrics = refresh(jobs, duckdb.connect(":memory:"), client, Settings(), NOW)
    assert len(requests) == 1 and guard.not_sent == {"jobs.example": 3}
    assert (metrics["blocked"], metrics["not_asked"]) == (1, 3) and adds_up(metrics)


def test_a_429_from_a_posting_does_not_send_the_check_to_its_board():
    requests = []
    link = ASHBY + OPEN_ID
    jobs = [on_ashby(OPEN_ID), site_job("a", link.replace(OPEN_ID, GONE_ID))]
    with web(lambda url: 429, requests) as client:
        RateLimitGuard().install(client)
        metrics = refresh(jobs, duckdb.connect(":memory:"), client, Settings(), NOW)
    assert requests == [link] and (metrics["blocked"], metrics["not_asked"]) == (1, 1)


def test_the_check_alone_pauses_and_spaces_hosts_too(monkeypatch):
    seen = {}
    monkeypatch.setattr(actionability, "refresh", lambda jobs, connection, client: seen.update(guard=client.rate_limit_guard))
    monkeypatch.setattr(database, "get_connection", lambda: duckdb.connect(":memory:"))
    actionability.refresh_daily([])
    assert isinstance(seen["guard"], RateLimitGuard)
    mine = RateLimitGuard()
    actionability.refresh_daily([], guard=mine)
    assert seen["guard"] is mine


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def test_after_ten_minutes_no_check_starts_and_the_jobs_left_out_come_first_next_time():
    clock, connection = Clock(), duckdb.connect(":memory:")
    jobs = [verified(1000 + n, ai_score=90 - n) for n in range(5)]

    def answer(url):
        clock.now += 200
        return page(ident=url.rsplit("/", 1)[1])
    metrics, requests = run(jobs, answer, connection=connection, clock=clock)
    assert [url[-4:] for url in requests] == ["1000", "1001", "1002"]
    assert metrics["left_out_for_time"] == metrics["not_asked"] == 2 and adds_up(metrics)
    # A better new job, and one with a newer alert, do not go before them.
    more = [verified(2000, ai_score=100), verified(2001, ai_score=100), *jobs]
    clock.now = 0
    _, second = run(more, answer, at=NOW + timedelta(hours=25), connection=connection, clock=clock)
    assert [url[-4:] for url in second[:2]] == ["1003", "1004"]
    # Time enough: nobody is left out, and nobody keeps an old place.
    run(more, answer, at=NOW + timedelta(hours=50), connection=connection, clock=lambda: 0.0)
    assert closed_jobs.left_out_for_time(connection) == set()


def test_a_place_in_the_next_run_is_not_a_page_check(db):  # noqa: F811
    copy_of("a")
    before = state_of("a")
    with database.get_connection() as connection:
        closed_jobs.save_left_out_for_time(connection, {"a"}, {"a"}, NOW)
        assert closed_jobs.left_out_for_time(connection) == {"a"}
    assert state_of("a") == before


# --- B: the job's other links --------------------------------------------------------------

LISTING = Path("test_fixtures/closed_jobs/open.html").read_text().replace("Northwind Health", "Acme")
FIRST, SECOND, THIRD, FOURTH = (f"https://{name}.example/jobs/1" for name in ("first", "second", "third", "fourth"))


@pytest.mark.parametrize("first", [403, 500, "<h1>Careers</h1>"])
def test_the_second_link_answers_when_the_first_is_blocked_or_inconclusive(first):
    metrics, requests = run([site_job("a", FIRST, SECOND, THIRD)], {FIRST: first, SECOND: LISTING})
    assert requests == [FIRST, SECOND] and metrics["open"] == 1 and adds_up(metrics)


def test_at_most_three_links_of_a_job_are_asked():
    metrics, requests = run([site_job("a", FIRST, SECOND, THIRD, FOURTH)], lambda url: 403)
    assert requests == [FIRST, SECOND, THIRD] and metrics["blocked"] == 1 and adds_up(metrics)


def checked_cards(keys, answer):
    """The check on records in the database, as the Jobs page groups them."""
    from src.repositories import recommendation_repository as repo
    jobs = [card for card in repo.prepare_job_display(snapshot()) if card["record_key"] in keys]
    for card in jobs:
        card.update(has_current_complete_ai_assessment=True, ai_score=90, recommendation="apply")
    with database.get_connection() as connection:
        return run(jobs, answer, connection=connection)


@pytest.mark.parametrize("first_seen_closed", [False, True])
def test_a_closed_second_link_follows_the_closing_rules_for_copies(db, first_seen_closed):  # noqa: F811
    first, second = copy_of("a", days=1), copy_of("b", "builtin", days=3)
    if first_seen_closed:
        saw("a", first, CLOSED, at=NOW - timedelta(days=30))
        first = copy_of("again", days=1)
        saw("again", first, UNKNOWN, "", at=NOW - timedelta(days=30))
    closed = Path("test_fixtures/closed_jobs/closed_banner.html").read_text()
    metrics, requests = checked_cards(["a", "b", "again"], lambda url: closed if url == second else 403)
    assert second in requests and adds_up(metrics)
    # The other link still opens for a person, so one closed job site closes its copy and not the job.
    assert not state_of("b")["job_closed"] and state_of("b")["copy_closed"]
    assert (metrics["closed"], metrics["possibly_closed"]) == (0, 1)


def test_every_link_closed_closes_the_job(db):  # noqa: F811
    copy_of("a", days=1), copy_of("b", "builtin", days=3)
    closed = Path("test_fixtures/closed_jobs/closed_banner.html").read_text()
    metrics, requests = checked_cards(["a", "b"], lambda url: closed)
    assert len(requests) == 2 and state_of("a")["job_closed"] and metrics["closed"] == 1 and adds_up(metrics)


# --- C: the job board's own data -------------------------------------------------------------

def board(name="ashby_board.json", **changes):
    return {**json.loads(saved(name)), **changes}


def test_a_verified_posting_that_left_the_complete_list_is_closed():
    connection = duckdb.connect(":memory:")
    metrics, requests = run([on_ashby(GONE_ID)], {ASHBY + GONE_ID: 404, ASHBY_LIST: board()}, connection=connection)
    assert requests == [ASHBY + GONE_ID, ASHBY_LIST]
    assert metrics["INACTIVE"] == metrics["closed"] == 1 and stored(connection, GONE_ID[:8]) == [(CLOSED,)]


@pytest.mark.parametrize("listing, why", [
    (404, "the list is gone"), (500, "failed"), ({"jobs": []}, "empty"), ({}, "not a list"), ("<html></html>", "not JSON"),
])
def test_a_404_alone_and_a_list_that_proves_nothing_stay_unknown(listing, why):
    connection = duckdb.connect(":memory:")
    metrics, _ = run([on_ashby(GONE_ID)], {ASHBY + GONE_ID: 404, ASHBY_LIST: listing}, connection=connection)
    assert metrics["UNKNOWN"] == metrics["no_answer"] == 1 and stored(connection, GONE_ID[:8]) == [(UNKNOWN,)], why
    assert adds_up(metrics)


def test_a_partial_or_paged_list_is_no_proof():
    partial = board("greenhouse_board.json", meta={"total": 30})
    gone = verified(999)["official_job_url"]
    assert run([verified(999)], {gone: 404, GREENHOUSE_LIST: partial})[0]["UNKNOWN"] == 1
    assert run([verified(999)], {gone: 404, GREENHOUSE_LIST: board("greenhouse_board.json")})[0]["INACTIVE"] == 1
    # Lever gives 100 postings a page: a list of several pages can change while it is read.
    lever = "https://jobs.lever.co/acme/"
    posting = lever + GONE_ID
    item = lambda n: dict(id=f"{n:08d}-0000-4000-8000-000000000000", text="Office Manager")      # noqa: E731

    def pages(url):
        if url.startswith(lever):
            return 404
        return [item(n) for n in range(100)] if "skip=0" in url else [item(200)]
    several = job(official_job_url=posting, verified_posting_key="lever:" + GONE_ID, source="lever")
    assert run([several], pages)[0]["UNKNOWN"] == 1


def test_a_posting_the_board_holds_but_does_not_list_is_not_closed():
    hidden = board()
    hidden["jobs"].append(dict(hidden["jobs"][0], id=GONE_ID, isListed=False))
    assert run([on_ashby(GONE_ID)], {ASHBY + GONE_ID: 404, ASHBY_LIST: hidden})[0]["UNKNOWN"] == 1


def test_a_posting_whose_own_page_is_still_there_is_not_closed_by_the_list():
    only_other = board(jobs=board()["jobs"][:1])
    metrics, _ = run([on_ashby(OPEN_ID)], {ASHBY + OPEN_ID: saved("ashby_posting.html"), ASHBY_LIST: only_other})
    assert metrics["UNKNOWN"] == metrics["no_answer"] == 1 and metrics["closed"] == 0


def test_the_board_shows_it_open_but_active_needs_its_own_proof():
    connection, checked = duckdb.connect(":memory:"), on_ashby(OPEN_ID)
    metrics, requests = run([checked], {ASHBY + OPEN_ID: saved("ashby_posting.html"), ASHBY_LIST: board()},
                            connection=connection)
    assert metrics["ACTIVE"] == 0 and metrics["UNKNOWN"] == metrics["open"] == 1 and len(requests) == 2
    assert checked["actionability_status"] == "UNKNOWN" and stored(connection, OPEN_ID[:8]) == [(OPEN,)]
    assert checked["actionability_reason"].startswith("Exact posting has no confirmed application control")


def test_an_employer_link_to_the_boards_data_is_read_as_data():
    """Upstart: the verified link is Greenhouse's data address, which is not a page."""
    link = "https://boards-api.greenhouse.io/v1/boards/acme/jobs/123"
    whole = board("greenhouse_board.json")
    metrics, _ = run([job(official_job_url=link)], {link: whole["jobs"][1], GREENHOUSE_LIST: whole})
    assert (metrics["UNKNOWN"], metrics["open"]) == (1, 1)


@pytest.mark.parametrize("change", [dict(company_name="Other Corporation"), dict(title="Office Manager")])
def test_a_posting_id_of_another_company_or_job_is_unknown(change):
    whole = board("greenhouse_board.json")
    whole["jobs"][1].update(change)
    metrics, _ = run([job()], {GREENHOUSE: 404, GREENHOUSE_LIST: whole})
    assert metrics["UNKNOWN"] == metrics["no_answer"] == 1


@pytest.mark.parametrize("place, text", [("Europe only", "Build pipelines."),
                                         ("Remote", "Candidates must be based in Europe.")])
def test_the_boards_residency_restriction_is_a_location_mismatch(place, text):
    whole = board("greenhouse_board.json")
    whole["jobs"][1].update(location={"name": place}, content=f"&lt;p&gt;{text}&lt;/p&gt;")
    metrics, _ = run([job()], {GREENHOUSE: 404, GREENHOUSE_LIST: whole})
    assert metrics["LOCATION_MISMATCH"] == metrics["open"] == 1 and metrics["ACTIVE"] == 0


def test_each_board_is_read_once_in_a_run_also_when_it_fails():
    others = [on_ashby(GONE_ID[:-1] + str(n), record_key=f"r{n}") for n in range(4)]
    for listing, closed in ((board(), 4), (500, 0)):
        metrics, requests = run([dict(one) for one in others], lambda url: listing if url == ASHBY_LIST else 404)
        assert requests.count(ASHBY_LIST) == 1 and metrics["closed"] == closed


def test_a_job_site_link_to_a_board_posting_asks_the_board():
    known = dict(company_name="Northwind Health")
    pages = {ASHBY + OPEN_ID: saved("ashby_posting.html"), ASHBY + GONE_ID: 404, ASHBY_LIST: board()}
    assert run([site_job("a", ASHBY + OPEN_ID, **known)], pages)[0]["open"] == 1
    assert run([site_job("b", ASHBY + GONE_ID, **known)], pages)[0]["closed"] == 1


def test_careerplug_is_read_from_its_list_and_the_application_form_is_never_opened():
    link, listed = "https://acme.careerplug.com/jobs/3732801", "https://acme.careerplug.com/jobs"
    node = {"@type": "JobPosting", "title": "Data Engineer", "identifier": {"value": "3732801"},
            "hiringOrganization": {"name": "Acme"}, "description": "Build pipelines."}
    html = f'<script type="application/ld+json">{json.dumps([node])}</script>'
    metrics, requests = run([site_job("a", link)], {listed: html})
    assert requests == [listed] and metrics["open"] == 1
    metrics, requests = run([site_job("a", link)], {listed: html.replace("3732801", "3732802")})
    assert requests == [listed] and metrics["no_answer"] == 1     # nothing says that this page is the whole list


def test_an_open_board_ends_an_earlier_closing_and_keeps_an_earlier_location_result():
    for earlier, kept in (("INACTIVE", ""), ("LOCATION_MISMATCH", "LOCATION_MISMATCH")):
        connection, checked = duckdb.connect(":memory:"), on_ashby(OPEN_ID)
        connection.execute(actionability.SCHEMA)
        connection.execute("INSERT INTO job_actionability VALUES (?, ?, ?, 'earlier', ?, ?, ?, '{}')", [
            OPEN_ID[:8], earlier, (NOW - timedelta(days=3)).isoformat(), "ashby:" + OPEN_ID, ASHBY + OPEN_ID,
            Settings().context])
        run([checked], {ASHBY + OPEN_ID: saved("ashby_posting.html"), ASHBY_LIST: board()}, connection=connection)
        assert actionability.recorded_exclusion(checked, Settings()) == kept


# --- D: pages that were read but gave no answer ------------------------------------------------

@pytest.mark.parametrize("name, state", [
    ("builtin_open.html", OPEN), ("builtin_past_end_date.html", CLOSED), ("builtin_removed.html", CLOSED),
    ("builtin_without_apply.html", UNKNOWN), ("builtin_other_title_in_data.html", UNKNOWN),
    ("builtin_without_company.html", UNKNOWN), ("ashby_posting.html", UNKNOWN),
    ("builtin_easy_apply.html", OPEN), ("builtin_sign_in_only.html", UNKNOWN), ("builtin_easy_apply_other_job.html", UNKNOWN),
])
def test_an_apply_link_drawn_by_the_pages_script_needs_the_pages_own_job_data(name, state):
    assert page_state(saved(name), requested_url=BUILT_IN, now=NOW).state == state


def test_a_built_in_page_of_another_job_says_nothing_about_this_one():
    result = extract_job_description_from_html(TRACKER, BUILT_IN, 200, saved("builtin_open.html"))
    mine = dict(title="Lead Data Engineer", company_name="Northwind Health")
    assert closed_jobs.reading(mine, result).state == OPEN
    assert closed_jobs.reading(dict(mine, company_name="Acme"), result).state == UNKNOWN


# --- E: the log ------------------------------------------------------------------------------

@pytest.fixture
def journal(tmp_path):
    folder = tmp_path / "run-test"
    folder.mkdir(mode=0o700)
    return rj.Journal(folder, kind="posting_check", run_id="0" * 32)


def log_of(journal, jobs, answer, **options):
    with rj.bound(journal), rj.in_step("13-closed-jobs"):
        metrics, _ = run(jobs, answer, **options)
    journal.close_steps()
    journal.close()
    return metrics, [rj.parse(raw) for raw in rj.read_lines(journal.directory, "13-closed-jobs")]


def test_the_totals_of_the_log_add_up_to_the_postings_to_check(journal):
    northwind = dict(company_name="Northwind Health")
    jobs = [on_ashby(GONE_ID, ai_score=99), on_ashby(OPEN_ID, ai_score=98), job(record_key="page", ai_score=97),
            site_job("no", title="Data Engineer", *["https://www.ziprecruiter.com/ekm/x"], ai_score=80),
            site_job("away", "https://away.example/jobs/5", ai_score=70),
            site_job("dull", "https://dull.example/jobs/5", ai_score=69),
            *(site_job(f"bebee{n}", f"https://bebee.com/us/jobs/{n}", ai_score=60 - n) for n in range(4))]
    answers = {ASHBY + GONE_ID: 404, ASHBY + OPEN_ID: saved("ashby_posting.html"), ASHBY_LIST: board(), GREENHOUSE: page(),
               "https://away.example/jobs/5": "https://away.example/", "https://away.example/": "<h1>Welcome</h1>",
               "https://dull.example/jobs/5": 500}
    metrics, lines = log_of(journal, jobs, lambda url: 403 if "bebee" in url else answers[url])
    assert {name: metrics[name] for name in OUTCOMES} == dict(open=2, closed=1, possibly_closed=1, no_answer=1, blocked=2,
                                                              not_asked=3)
    assert adds_up(metrics) and northwind
    totals = next(line.text for line in lines if line.text.startswith("Totals"))
    assert "confirmed open: 2; confirmed closed: 1; possibly closed: 1; asked without an answer: 1; blocked: 2; not asked: 3" in totals
    assert "bebee.com blocked us earlier in this run: 2" in totals and "no link that may be opened: 1" in totals
    numbers = [int(number) for number in re.findall(r": (\d+)", totals.split("(")[0])]
    assert int(re.search(r"Totals of the (\d+) postings", totals)[1]) == len(jobs) == sum(numbers)
    assert "succeeded: 3; failed: 4; skipped: 3" in lines[-1].text
    by_key = {line.record_key: line.text for line in lines if line.record_key}
    assert len(by_key) == len(jobs)
    assert f"{ASHBY}{GONE_ID}" in by_key[GONE_ID[:8]] and "HTTP 404" in by_key[GONE_ID[:8]]
    assert "Not checked: bebee.com blocked us earlier in this run." in by_key.values()


def test_jobs_left_out_for_time_have_their_own_line(journal):
    clock = Clock()

    def answer(url):
        clock.now += 700
        return page(ident=url.rsplit("/", 1)[1])
    metrics, lines = log_of(journal, [verified(1000), verified(1001)], answer, clock=clock)
    assert metrics["left_out_for_time"] == 1 and any("the 10 minutes of this step were over" in line.text and line.record_key
                                                     for line in lines)


def test_a_tracking_link_is_written_without_its_private_parts_and_counted(journal):
    known = dict(company_name="Northwind Health", title="Lead Data Engineer")
    metrics, lines = log_of(journal, [site_job("a", TRACKER, **known)],
                            lambda url: BUILT_IN if "awstrack" in url else saved("builtin_open.html"))
    text = "\n".join(line.text for line in lines)
    assert metrics["open"] == 1 and journal.removed == 1
    assert "https://builtin.com/job/lead-data-engineer/13200001" in text
    assert not re.search("preference_id|66666666|11111111|0101010101|InventedSignature|utm_", text)


def test_a_tracking_link_that_names_no_address_loses_its_path():
    assert rj.safe_link("https://x.awstrack.me/L0/abc123def/1/0101/tok=1") == "https://x.awstrack.me/[tracking link removed]"
    from src.enrichment.retrieval_diagnostics import sanitize_url
    assert "preference_id" not in sanitize_url(TRACKER) and "/1/0101" not in sanitize_url(TRACKER)


def test_one_check_alone_still_answers_from_the_page():
    """``check_job`` reads the page only; its rules for ACTIVE did not change."""
    requests = []
    with web(lambda url: page(), requests) as client:
        assert check_job(job(), client, Settings(), NOW).status == "ACTIVE" and requests == [GREENHOUSE]
