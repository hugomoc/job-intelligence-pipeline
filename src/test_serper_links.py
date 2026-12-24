"""Serper results that come back as Google goto links: resolved for free, or dropped, never opened.

Offline: made-up responses over httpx.MockTransport and a clock that only moves when told to.
"""
from __future__ import annotations

import json

import httpx
import pytest

from src import run_summary
from src.enrichment import official_job_resolver as resolver
from src.enrichment import public_search
from src.enrichment.host_pauses import RateLimitGuard, WorkDeadline
from src.enrichment.public_search import SearchRequestBudget, provider_metrics, serper_search
from src.test_official_job_resolver import lensa_job

KEY = "made-up-secret-key"
RESOLVE = "https://google.serper.dev/resolve"
REAL = [f"https://boards.greenhouse.io/seismic/jobs/{n}" for n in range(1, 6)]


def goto(n):
    return f"https://www.google.com/goto?url=CAES{n}opaque"


def search(*links, **extra):
    return {"searchParameters": {"q": "made up"}, "credits": 1, **extra,
            "organic": [{"link": link, "title": f"Job {n}", "position": n} for n, link in enumerate(links, 1)]}


class Clock:
    def __init__(self):
        self.now, self.slept = 1000.0, []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class Serper:
    """/search gives the first answer; each /resolve gives the next one, after ``takes`` seconds."""

    def __init__(self, clock, found, *resolved, takes=30.0):
        self.clock, self.found, self.resolved, self.takes = clock, found, list(resolved), takes
        self.sent, self.at = [], []

    def __call__(self, request):
        assert request.url.host == "google.serper.dev", f"opened {request.url}"
        self.sent.append(request)
        self.at.append(self.clock.now)
        if request.url.path == "/search":
            return httpx.Response(200, json=self.found, request=request)
        self.clock.now += self.takes
        answer = self.resolved.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer, request=request)

    @property
    def resolves(self):
        return [request for request in self.sent if request.url.path == "/resolve"]


@pytest.fixture
def clock(monkeypatch):
    monkeypatch.setenv("SERPER_API_KEY", KEY)
    monkeypatch.setenv("TAVILY_API_KEY", "")
    monkeypatch.setenv("PUBLIC_SEARCH_PROVIDER", "")
    made = Clock()
    monkeypatch.setattr(public_search, "time", made, raising=False)
    return made


def client_for(web, budget=5):
    client = httpx.Client(transport=httpx.MockTransport(web), follow_redirects=True)
    client.search_request_budget = SearchRequestBudget(budget)
    return client


def dropped(client):
    return provider_metrics(client)["serper"].get("goto_links_dropped", 0)


def test_all_links_are_resolved_without_a_search_charge(clock):
    found = search(REAL[0], goto(2), goto(3))
    web = Serper(clock, found, search(*REAL[:3]))
    with client_for(web) as client:
        assert serper_search("made up", client).urls == tuple(REAL[:3])
        (request,) = web.resolves
        assert request.method == "POST" and str(request.url) == RESOLVE
        assert request.headers["x-api-key"] == KEY and request.headers["content-type"] == "application/json"
        assert json.loads(request.content) == found                      # the full search response
        assert request.extensions["timeout"]["read"] == 45
        assert client.search_request_budget.attempted == 1
        assert provider_metrics(client)["serper"]["search_requests"] == 1 and dropped(client) == 0
        serper_search("made up", client)
        assert len(web.sent) == 2                                        # the run's cache holds the real links


def test_no_goto_links_means_no_resolve_call(clock):
    web = Serper(clock, search(*REAL[:3], "https://example.com/goto?url=x", "https://www.google.com/about/careers"))
    with client_for(web) as client:
        assert len(serper_search("made up", client).urls) == 5
    assert not web.resolves


def test_links_that_are_not_ready_are_asked_again_only_after_the_wait(clock):
    partly = search(REAL[0], REAL[1], goto(3), retryAfter=12)
    web = Serper(clock, search(REAL[0], goto(2), goto(3)), partly, search(*REAL[:3]))
    with client_for(web) as client:
        assert serper_search("made up", client).urls == tuple(REAL[:3])
    first, second = web.resolves
    assert json.loads(second.content) == partly                          # that reply, not the first response
    assert clock.slept == [12] and web.at[2] - (web.at[1] + 30) >= 12
    assert second.extensions["timeout"]["read"] == 45                    # 48 of 90 seconds are left


@pytest.mark.parametrize("wait, takes, resolves", [
    (60, 30.0, 1),          # 30 + 60 leaves no time in the 90 seconds
    (10, 30.0, 2),          # 30 + 10 + 30, then 10 more would leave 10: see the timeout below
    (1, 2.0, 3),            # as often as the replies ask for it
])
def test_never_more_than_90_seconds_for_one_search(clock, wait, takes, resolves):
    still = search(REAL[0], goto(2), retryAfter=wait)
    web = Serper(clock, still, *[still] * 2, search(REAL[0], REAL[1]), takes=takes)
    if resolves == 2:
        web.takes = 38.0                                                 # 38 + 10 + 38 = 86; 10 more do not fit
    with client_for(web) as client:
        urls = serper_search("made up", client).urls
        assert len(web.resolves) == resolves
        assert urls == ((REAL[0], REAL[1]) if resolves == 3 else (REAL[0],))
        assert dropped(client) == (0 if resolves == 3 else 1)
    assert clock.now - 1000 <= 90
    for request, at in zip(web.sent[1:], web.at[1:]):
        assert at - 1000 + request.extensions["timeout"]["read"] <= 90


@pytest.mark.parametrize("wait", [None, "soon", -5, True, float("inf")])
def test_an_unusable_wait_is_not_guessed(clock, wait):
    content = json.dumps(search(REAL[0], goto(2), retryAfter=wait)).encode()
    web = Serper(clock, search(goto(1), goto(2)), httpx.Response(200, content=content))
    with client_for(web) as client:
        assert serper_search("made up", client).urls == (REAL[0],)
        assert len(web.resolves) == 1 and clock.slept == [] and dropped(client) == 1


def test_a_wait_of_zero_never_becomes_a_tight_loop(clock):
    still = search(goto(1), retryAfter=0)
    web = Serper(clock, still, *[still] * 200, takes=0.0)
    with client_for(web) as client:
        assert serper_search("made up", client).urls == ()
    assert len(web.resolves) <= 90


@pytest.mark.parametrize("reply", [
    search(REAL[1]), search(*REAL), {"organic": "no list"}, {"message": "ok"}, ["a list"],
    {"organic": [{"link": REAL[1]}, None, {"link": REAL[2]}]}, {"organic": [{"title": "no link"}] * 3},
])
def test_a_reply_of_the_wrong_shape_keeps_the_original_results(clock, reply):
    web = Serper(clock, search(REAL[0], goto(2), REAL[2]), httpx.Response(200, json=reply))
    with client_for(web) as client:
        assert serper_search("made up", client).urls == (REAL[0], REAL[2])
        assert dropped(client) == 1


def test_a_failed_second_try_keeps_what_the_first_one_resolved(clock):
    web = Serper(clock, search(goto(1), goto(2)), search(REAL[0], goto(2), retryAfter=5), httpx.Response(500))
    with client_for(web) as client:
        assert serper_search("made up", client).urls == (REAL[0],) and dropped(client) == 1


@pytest.mark.parametrize("failure", [
    httpx.Response(429, json={"message": "slow down"}), httpx.Response(500), httpx.Response(403),
    httpx.Response(302, headers={"location": "https://elsewhere.example/steal"}),
    httpx.Response(200, text="not json"),
    httpx.ReadTimeout(KEY), httpx.ConnectError(KEY),
], ids=["429", "500", "403", "redirect", "not-json", "timeout", "network"])
def test_a_resolve_failure_never_fails_the_search_or_shows_the_key(clock, failure, caplog, capsys):
    web = Serper(clock, search(REAL[0], goto(2)), failure)
    with caplog.at_level("DEBUG"), client_for(web) as client:
        circuit = resolver.PublicSearchCircuit()
        job = lensa_job()
        assert [found.url for found in circuit.search(job, client)] == [REAL[0]]
        metrics = provider_metrics(client)["serper"]
        assert circuit.errors == 0 and not circuit.open
        assert metrics["successful_responses"] == 1 and metrics["rate_limit"] == metrics["transient_error"] == 0
        assert client.search_request_budget.attempted == 1 and dropped(client) == 1
    assert len(web.sent) == 2                                            # no retry, no redirect followed
    output = capsys.readouterr()
    assert KEY not in caplog.text + output.out + output.err + json.dumps(job, default=str)


def test_a_goto_link_is_in_no_list_that_a_later_step_could_open(clock):
    web = Serper(clock, search(goto(1), "http://google.com/goto?url=x", "https://www.google.co.uk/goto?url=x", REAL[0]),
                 httpx.Response(500))
    with client_for(web) as client:
        job = lensa_job()
        resolver.search_candidates(job, client, provider="serper")
        assert dropped(client) == 3
    assert "/goto" not in json.dumps(job["public_search_trace"])


def test_the_time_for_resolving_is_not_taken_from_the_job(clock, monkeypatch):
    """Otherwise the job's 60 seconds would be over and the paid search's links never read."""
    import src.enrichment.host_pauses as host_pauses
    monkeypatch.setattr(host_pauses, "time", clock)
    web = Serper(clock, search(goto(1)), search(goto(1), retryAfter=10), search(REAL[0]))
    guard = RateLimitGuard(clock=lambda: 0.0)
    with client_for(web) as client:
        guard.install(client)
        deadline = WorkDeadline(60, guard)
        assert serper_search("made up", client).urls == (REAL[0],)
        assert deadline - clock.now == pytest.approx(60)


class Page:
    def __init__(self):
        self.text = []

    def columns(self, count):
        return [self] * count

    def __getattr__(self, name):
        return lambda *args, **kwargs: self.text.append(" ".join(map(str, args)))


def test_the_run_summary_shows_how_many_links_were_dropped(clock, monkeypatch, tmp_path):
    monkeypatch.setattr(run_summary, "folder", lambda: tmp_path / "runs")
    guard = RateLimitGuard()
    summary = run_summary.RunSummary(selected=1, search_limit=5, guard=guard)
    web = Serper(clock, search(goto(1), goto(2), REAL[0]), httpx.Response(500))
    with client_for(web) as client:
        serper_search("made up", client)
        summary.finish(reason=None, coverage={}, budget=client.search_request_budget, client=client)
    (run,) = run_summary.saved_runs()
    assert run["search_links_dropped"] == 2 and run["searches"]["used"] == 1
    page = Page()
    run_summary.render(page, run)
    assert "Search results left out because Google hid the real link: 2" in page.text
    del run["search_links_dropped"]                                      # a run saved before this change
    run_summary.render(Page(), run)
