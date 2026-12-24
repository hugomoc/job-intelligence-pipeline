"""Fewer requests per site: spacing, one reading of each board per run, remembered 404 guesses.

Offline: the real daily run over httpx.MockTransport and a scratch database (test_host_pauses).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from src.enrichment import ats, employer_careers, host_pauses
from src.enrichment.host_pauses import RateLimitGuard
from src.test_host_pauses import GREENHOUSE, LEVER, Web, greenhouse_pages, posting, publishes, world  # noqa: F401 (fixture)
from src.test_host_pauses import new_job  # "Remote, US": a guessed board needs a confirmed location
from src.test_p16_independent_budgets import attempt, seed

BOARD = f"https://{GREENHOUSE}/v1/boards/acmeanalytics1/jobs?content=true"


class FakeTime:
    def __init__(self):
        self.now, self.slept = 1000.0, []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def paced(answer):
    clock, sent = FakeTime(), []

    def transport(request):
        sent.append((request.url.host, clock.now))
        return answer(request)
    client = httpx.Client(transport=httpx.MockTransport(transport), follow_redirects=True)
    RateLimitGuard(monotonic=clock, sleeper=clock.sleep).install(client)
    return client, clock, sent


def forget_process_caches():
    """A new run in a new process: only what was saved on disk is left."""
    ats.ATS_DISCOVERY_CACHE.clear()
    employer_careers.CAREERS_CACHE.clear()


# --- A1. One second between two requests to one site ------------------------------------------

def test_the_same_site_waits_a_second_and_other_sites_do_not():
    client, clock, sent = paced(lambda request: httpx.Response(200, request=request))
    client.get("https://one.example/a")
    client.get("https://two.example/a")
    assert clock.slept == []
    client.get("https://one.example/b")
    assert [round(at - 1000, 3) for host, at in sent if host == "one.example"] == [0, 1]
    clock.now += 0.4
    client.get("https://two.example/b")
    assert len(clock.slept) == 1                               # its own second had passed already


def test_only_the_missing_part_of_the_second_is_waited():
    client, clock, _ = paced(lambda request: httpx.Response(200, request=request))
    client.get("https://one.example/a")
    clock.now += 0.7
    client.get("https://one.example/b")
    assert [round(seconds, 3) for seconds in clock.slept] == [0.3]


def test_a_redirect_on_the_same_site_waits_too():
    client, _, sent = paced(lambda request: httpx.Response(
        302, headers={"location": "/b"}, request=request) if request.url.path == "/a" else httpx.Response(200, request=request))
    client.get("https://one.example/a")
    assert sent[1][1] - sent[0][1] >= 1


@pytest.mark.parametrize("host", ["www.linkedin.com", "api.tavily.com", "google.serper.dev", "html.duckduckgo.com"])
def test_linkedin_and_search_providers_keep_their_own_rules(host):
    client, clock, _ = paced(lambda request: httpx.Response(200, request=request))
    for _ in range(3):
        client.get(f"https://{host}/x")
    assert clock.slept == []


def test_a_paused_site_is_refused_without_waiting():
    client, clock, _ = paced(lambda request: httpx.Response(429, request=request))
    client.get("https://one.example/a")
    with pytest.raises(httpx.RequestError):
        client.get("https://one.example/b")
    assert clock.slept == []


def test_the_daily_run_never_asks_a_site_twice_within_a_second(world, monkeypatch):  # noqa: F811
    clock, sent = FakeTime(), defaultdict(list)
    monkeypatch.setattr(host_pauses, "_sleep", clock.sleep, raising=False)
    monkeypatch.setattr(host_pauses, "_monotonic", clock, raising=False)
    web = Web()

    def answer(request):
        sent[request.url.host].append(clock.now)
        return web(request)
    world(answer, [new_job(1), new_job(2)])
    assert len(sent[GREENHOUSE]) > 1
    for host in set(sent) - {"api.tavily.com"}:
        assert all(later - earlier >= 1 for earlier, later in zip(sent[host], sent[host][1:])), host


def test_waiting_does_not_use_up_a_jobs_own_time_limit():
    import time
    guard = RateLimitGuard()
    limit = host_pauses.WorkDeadline(60, guard)
    assert time.monotonic() < limit and not time.monotonic() >= limit
    limit.end -= 61
    assert time.monotonic() >= limit
    guard.waited += 30
    assert time.monotonic() < limit and 28 < limit - time.monotonic() <= 30


# --- A2. Each board is read once per run ------------------------------------------------------

def three_jobs():
    return [new_job(n, company="Acme Analytics 1", title=title) for n, title in enumerate(
        ("Senior Data Engineer", "Analytics Engineer", "Senior BI Developer"), 1)]


@pytest.fixture
def slow_run(monkeypatch):
    """Minutes pass between any two steps of the run, as in a real one."""
    minutes = iter(range(0, 10**9, 120))
    monkeypatch.setattr(ats.base, "time", SimpleNamespace(monotonic=lambda: next(minutes)), raising=False)


@pytest.mark.parametrize("known", [True, False])
def test_a_board_is_read_once_for_all_jobs_of_the_company(world, slow_run, known):  # noqa: F811
    web = Web(pages={**greenhouse_pages(1), **(publishes(1) if known else {})})
    result = world(web, three_jobs())
    assert result.jobs_processed == 3 and web.sent.count(BOARD) == 1
    assert attempt("job1")["official_url_status"] == "MATCHED_UNVERIFIED"


def test_a_board_that_is_both_published_and_guessed_is_read_once(world, slow_run):  # noqa: F811
    """No posting fits, so the guesses follow the published board at the same address."""
    pages = {**publishes(1), BOARD: {"jobs": [{"id": 9, "title": "Office Manager", "location": {"name": "Reno"},
                                             "absolute_url": "https://boards.greenhouse.io/acmeanalytics1/jobs/9"}]}}
    web = Web(pages=pages)
    world(web, three_jobs())
    assert web.sent.count(BOARD) == 1


def test_an_address_without_a_board_is_asked_once_per_run(world, slow_run):  # noqa: F811
    web = Web()
    world(web, three_jobs())
    boards = [url for url in web.sent if urlsplit(url).hostname in (GREENHOUSE, LEVER)]
    assert boards and len(boards) == len(set(boards))


def test_a_large_board_is_reused_too():
    from src.enrichment.ats.base import safe_get
    sent = []

    def answer(request):
        sent.append(request.url)
        return httpx.Response(200, content=b"[" + b" " * 3_000_000 + b"]", request=request)
    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        first, again = safe_get(client, BOARD), safe_get(client, BOARD)
    assert len(sent) == 1 and first.json() == again.json() == []


@pytest.mark.parametrize("status", [403, 429, 500, 503])
def test_a_refusal_is_not_an_answer_to_reuse(status):
    from src.enrichment.ats.base import safe_get
    sent = []

    def answer(request):
        sent.append(request.url)
        return httpx.Response(status, request=request)
    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        assert safe_get(client, BOARD) is None and safe_get(client, BOARD) is None
    assert len(sent) == 2


# --- A3. A guessed address that answered 404 is remembered for 14 days ------------------------

def later_run(world, web, n, **extra):  # noqa: F811
    forget_process_caches()
    return world(web, [new_job(n, company="Acme Analytics 1", title=f"Data Warehouse Engineer {n}", **extra)])


def test_a_guessed_404_is_not_asked_again_in_a_later_run(world):  # noqa: F811
    first, second = Web(), Web()
    world(first, [new_job(1)])
    assert first.to(GREENHOUSE) and first.to(LEVER)
    result = later_run(world, second, 2)
    assert result.jobs_processed == 1 and not second.to(GREENHOUSE) and not second.to(LEVER)
    assert attempt("job2")["official_url_status"] == "OFFICIAL_NOT_FOUND"      # the other steps went on
    assert len(second.to("api.tavily.com")) == 1


def test_the_memory_ends_after_fourteen_days(world, monkeypatch):  # noqa: F811
    from src.enrichment import guessed_boards
    world(Web(), [new_job(1)])
    now = guessed_boards._now
    monkeypatch.setattr(guessed_boards, "_now", lambda: now() + timedelta(days=13, hours=23))
    web = Web()
    later_run(world, web, 2)
    assert not web.to(GREENHOUSE)
    monkeypatch.setattr(guessed_boards, "_now", lambda: now() + timedelta(days=14, minutes=1))
    web = Web()
    later_run(world, web, 3)
    assert web.to(GREENHOUSE)


@pytest.mark.parametrize("answer", [429, 403, 500, 503, "timeout", "empty"])
def test_nothing_else_is_remembered_as_not_found(world, answer):  # noqa: F811
    web = Web()

    def busy(request):
        if request.url.host != GREENHOUSE:
            return web(request)
        if answer == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        if answer == "empty":
            return httpx.Response(200, json={"jobs": []}, request=request)
        return httpx.Response(answer, request=request)
    world(busy, [new_job(1)])
    second = Web()
    later_run(world, second, 2)
    assert second.to(GREENHOUSE) and not second.to(LEVER)


def test_a_published_board_is_asked_although_its_address_was_a_404_guess(world):  # noqa: F811
    world(Web(), [new_job(1)])
    web = Web(pages={**publishes(1), BOARD: greenhouse_pages(1)[BOARD]})
    later_run(world, web, 2)
    assert web.sent.count(BOARD) == 1


def test_a_known_platform_is_asked_although_its_address_was_a_404_guess(world):  # noqa: F811
    """The company's platform is known from a stored link; its board addresses are not guesses."""
    from src.enrichment.ats import discover_ats_candidates
    from src.enrichment.guessed_boards import GuessedBoards
    memory = GuessedBoards()
    memory.remember("greenhouse", BOARD)
    web = Web()
    with httpx.Client(transport=httpx.MockTransport(web)) as client:
        client.guessed_boards = memory
        discover_ats_candidates(new_job(1), client)
        assert BOARD not in web.sent and web.to(LEVER)
        discover_ats_candidates(dict(new_job(1), resolved_candidate_url="https://boards.greenhouse.io/acme/jobs/5"), client)
    assert web.sent.count(BOARD) == 1


def test_the_memory_is_per_platform_and_address_without_the_search_words(world):  # noqa: F811
    from src.enrichment.guessed_boards import GuessedBoards
    memory = GuessedBoards()
    memory.remember("icims", "https://careers-acme.icims.com/jobs/search?ss=1&searchKeyword=Data+Engineer")
    again = GuessedBoards()
    assert again.not_found("icims", "https://careers-acme.icims.com/jobs/search?ss=1&searchKeyword=Analyst")
    assert not again.not_found("icims", "https://acme.icims.com/jobs/search?ss=1&searchKeyword=Analyst")
    assert not again.not_found("lever", "https://careers-acme.icims.com/jobs/search")


def test_a_damaged_memory_file_never_stops_a_run(world):  # noqa: F811
    from src.enrichment.guessed_boards import GuessedBoards
    memory = GuessedBoards()
    memory.remember("lever", f"https://{LEVER}/v0/postings/acme?mode=json")
    with memory.path.open("ab") as file:
        file.write(b"\xff\xfe torn")
    assert GuessedBoards().not_found("lever", f"https://{LEVER}/v0/postings/acme?mode=json")
    assert world(Web(), [new_job(1)]).jobs_processed == 1


# --- C. The search limit ----------------------------------------------------------------------

def test_the_search_limit_goes_up_to_400_and_keeps_its_default():
    from streamlit.testing.v1 import AppTest
    from pathlib import Path
    app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / "streamlit_app.py"), default_timeout=60)
    app.run()
    (field,) = [box for box in app.number_input if box.label == "Maximum search provider requests"]
    assert (field.min, field.max, field.value) == (0, 400, 25)


def test_the_chosen_limit_reaches_the_run_uncut(world, monkeypatch):  # noqa: F811
    """More than the earlier maximum of 100 searches are really sent when 400 are allowed."""
    from src import enrich_jobs
    from src.test_p16_independent_budgets import Stages
    monkeypatch.setattr(enrich_jobs, "resolve_official_job", Stages())
    web = Web()
    result = world(web, [new_job(n) for n in range(1, 106)], budget=400)
    assert result.search_request_limit == 400 and len(web.to("api.tavily.com")) == result.search_requests == 105
