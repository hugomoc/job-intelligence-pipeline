"""iCIMS results rendered inside the tenant's own results frame.

The outer search page and at most one same-host HTTPS results frame are both
parsed; the frame cannot leave its tenant host, and nested frames are ignored.
"""
import httpx
import pytest

from src.enrichment.ats import icims

HOST = "https://careers-acme.icims.com"
OUTER = HOST + "/jobs/search?ss=1&searchKeyword=Data+Engineer"
FRAME = OUTER + "&in_iframe=1"
FRAME_SRC = FRAME.replace(HOST, "")
JOB_OUTER = HOST + "/jobs/1001/data-engineer/job"
JOB_FRAME = HOST + "/jobs/1990/data-engineer/job"


def link(url, title="Data Engineer"):
    return f'<a href="{url}">{title}</a>'


def iframe(src):
    return f'<iframe src="{src}"></iframe>'


def run(routes, hooks=None):
    """Serve ``routes`` (URL -> response, exception, or HTML) and record requests."""
    requested = []

    def handler(request):
        url = str(request.url)
        requested.append(url)
        route = routes.get(url)
        if route is None:
            return httpx.Response(404)
        if isinstance(route, Exception):
            raise route
        if isinstance(route, httpx.Response):
            return route
        return httpx.Response(200, text=route, headers={"content-type": "text/html"})

    job = {"title": "Data Engineer", "company_name": "Acme"}
    with httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
        event_hooks=hooks or {},
    ) as client:
        candidates = icims.discover_candidates(job, client)
    return [candidate.url for candidate in candidates], requested


def redirect(location, status=302):
    return httpx.Response(status, headers={"location": location})


# Outer-page candidates survive an empty or failed frame.

@pytest.mark.parametrize(
    "frame_route",
    [
        "",
        "<html><body>No results</body></html>",
        httpx.Response(500),
        httpx.Response(404),
        httpx.Response(304),
        httpx.ConnectError("connection refused"),
        httpx.ReadTimeout("timed out"),
        httpx.RemoteProtocolError("bad response"),
        redirect("https://[::1/broken"),
        httpx.Response(302),
    ],
    ids=[
        "empty", "no-results", "http-500", "http-404", "http-304", "connect-error",
        "timeout", "protocol-error", "malformed-location", "redirect-without-location",
    ],
)
def test_outer_candidates_survive_an_empty_or_failed_frame(frame_route):
    urls, requested = run({OUTER: link(JOB_OUTER) + iframe(FRAME_SRC), FRAME: frame_route})
    assert urls == [JOB_OUTER]
    assert requested.count(FRAME) == 1


def test_outer_and_frame_candidates_are_combined():
    urls, requested = run({OUTER: link(JOB_OUTER) + iframe(FRAME_SRC), FRAME: link(JOB_FRAME)})
    assert sorted(urls) == sorted([JOB_OUTER, JOB_FRAME])
    assert requested == [OUTER, FRAME]


def test_frame_only_candidates_are_recovered():
    urls, requested = run({OUTER: iframe(FRAME_SRC), FRAME: link(JOB_FRAME)})
    assert urls == [JOB_FRAME]
    assert requested == [OUTER, FRAME]


def test_relative_frame_links_resolve_against_the_frame():
    urls, _ = run({OUTER: iframe(FRAME_SRC), FRAME: link("/jobs/1990/data-engineer/job")})
    assert urls == [JOB_FRAME]


def test_duplicate_candidates_are_reported_once():
    outer = link(JOB_OUTER) + link(JOB_FRAME) + iframe(FRAME_SRC)
    frame = link(JOB_FRAME) + link(JOB_FRAME) + link("/jobs/1001/data-engineer/job")
    urls, _ = run({OUTER: outer, FRAME: frame})
    assert sorted(urls) == sorted([JOB_OUTER, JOB_FRAME])


# Malformed frame URLs are skipped without interrupting discovery.

MALFORMED = [
    "https://[::1/jobs/search?in_iframe=1",
    "https://careers-acme.icims.com:abc/jobs/search?in_iframe=1",
    "\x00/jobs/search?in_iframe=1",
    "javascript:alert(1)",
    "",
    "   ",
]


@pytest.mark.parametrize("src", MALFORMED)
def test_malformed_frame_urls_keep_outer_candidates(src):
    urls, requested = run({OUTER: link(JOB_OUTER) + f'<iframe src="{src}"></iframe>'})
    assert urls == [JOB_OUTER]
    assert requested == [OUTER]


def test_malformed_frame_does_not_hide_a_later_valid_frame():
    outer = link(JOB_OUTER) + iframe(MALFORMED[0]) + iframe(MALFORMED[1]) + iframe(FRAME_SRC)
    urls, requested = run({OUTER: outer, FRAME: link(JOB_FRAME)})
    assert sorted(urls) == sorted([JOB_OUTER, JOB_FRAME])
    assert requested == [OUTER, FRAME]


def test_results_frame_url_never_raises_on_malformed_input():
    for src in MALFORMED:
        assert icims.results_frame_url(f'<iframe src="{src}"></iframe>', OUTER) is None
    for page in ("https://[::1/broken", "", "not a url", None):
        assert icims.results_frame_url(iframe(FRAME_SRC), page) is None


# Frame selection boundary: host, scheme, port, credentials, path, marker.

@pytest.mark.parametrize(
    "src",
    [
        "https://evil.example/jobs/search?in_iframe=1",
        "https://other-tenant.icims.com/jobs/search?in_iframe=1",
        "http://careers-acme.icims.com/jobs/search?in_iframe=1",
        "//evil.example/jobs/search?in_iframe=1",
        "https://careers-acme.icims.com@evil.example/jobs/search?in_iframe=1",
        "https://user:secret@careers-acme.icims.com/jobs/search?in_iframe=1",
        "https://user@careers-acme.icims.com/jobs/search?in_iframe=1",
        "https://careers-acme.icims.com:8443/jobs/search?in_iframe=1",
        "https://careers-acme.icims.com:80/jobs/search?in_iframe=1",
        "https://careers-acme.icims.com/jobs/intro?in_iframe=1",
        "https://careers-acme.icims.com/jobs/search?in_iframe=0",
        "https://careers-acme.icims.com/jobs/search?ss=1",
        "/\\evil.example/jobs/search?in_iframe=1",
    ],
)
def test_frames_outside_the_tenant_boundary_are_not_requested(src):
    urls, requested = run({OUTER: link(JOB_OUTER) + f'<iframe src="{src}"></iframe>'})
    assert urls == [JOB_OUTER]
    assert requested == [OUTER]


def test_explicit_default_port_is_the_same_boundary():
    src = "https://careers-acme.icims.com:443" + FRAME_SRC
    urls, requested = run({OUTER: iframe(src), FRAME: link(JOB_FRAME)})
    assert urls == [JOB_FRAME]
    assert requested == [OUTER, FRAME]


def test_outer_page_redirected_off_tenant_does_not_supply_a_frame():
    elsewhere = "https://jobs.example.com/jobs/search?ss=1&searchKeyword=Data+Engineer"
    routes = {
        OUTER: redirect(elsewhere),
        elsewhere: iframe("/jobs/search?ss=1&in_iframe=1"),
    }
    urls, requested = run(routes)
    assert urls == []
    assert not any("in_iframe" in url for url in requested)


# Redirects while fetching the frame cannot leave its HTTPS tenant host.

@pytest.mark.parametrize(
    "location",
    [
        "https://evil.example/jobs/search?in_iframe=1",
        "https://other-tenant.icims.com/jobs/search?in_iframe=1",
        "http://careers-acme.icims.com/jobs/search?ss=1&in_iframe=1",
        "//evil.example/jobs/search?in_iframe=1",
        "https://careers-acme.icims.com@evil.example/jobs/search",
        "https://user:secret@careers-acme.icims.com/jobs/search?in_iframe=1",
        "https://careers-acme.icims.com:8443/jobs/search?in_iframe=1",
    ],
    ids=[
        "cross-host", "other-tenant", "https-to-http", "scheme-relative-cross-host",
        "userinfo-host-confusion", "credentials", "unexpected-port",
    ],
)
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_frame_redirects_off_the_boundary_are_not_followed(location, status):
    routes = {
        OUTER: link(JOB_OUTER) + iframe(FRAME_SRC),
        FRAME: redirect(location, status),
        location: link(JOB_FRAME),
    }
    urls, requested = run(routes)
    assert urls == [JOB_OUTER]
    assert requested == [OUTER, FRAME]


# Same-host redirects must remain an eligible results frame: inventory path
# and iframe marker, not just the tenant origin.

SAME_HOST_INELIGIBLE = [
    "/jobs/1990/apply",
    "/jobs/1990/data-engineer/job?in_iframe=1&mode=apply",
    "/jobs/1990/data-engineer/login?in_iframe=1",
    "/jobs/login?in_iframe=1",
    "/icims2/servlet/icims2?module=AppInert&action=login",
    "/login?return=/jobs/search?in_iframe=1",
    "/jobs/intro?in_iframe=1",
    "/jobs/search/apply?in_iframe=1",
    "/jobs/search?ss=1",
    "/jobs/search?ss=1&in_iframe=0",
    "/",
]


@pytest.mark.parametrize(
    "path",
    SAME_HOST_INELIGIBLE,
    ids=[
        "application", "posting-apply-mode", "posting-login", "jobs-login", "servlet-login",
        "root-login", "unrelated-intro", "search-subpath", "missing-marker", "marker-zero", "root",
    ],
)
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_same_host_redirects_off_the_results_frame_are_not_followed(path, status):
    destination = HOST + path
    routes = {
        OUTER: link(JOB_OUTER) + iframe(FRAME_SRC),
        FRAME: redirect(path, status),
        destination: link(JOB_FRAME),
    }
    urls, requested = run(routes)
    assert urls == [JOB_OUTER]
    assert requested == [OUTER, FRAME]
    assert destination not in requested


@pytest.mark.parametrize("path", SAME_HOST_INELIGIBLE)
def test_second_hop_same_host_redirect_off_the_results_frame_is_not_followed(path):
    hop = HOST + "/jobs/search?ss=1&in_iframe=1&hashed=1"
    destination = HOST + path
    routes = {
        OUTER: link(JOB_OUTER) + iframe(FRAME_SRC),
        FRAME: redirect(hop),
        hop: redirect(path),
        destination: link(JOB_FRAME),
    }
    urls, requested = run(routes)
    assert urls == [JOB_OUTER]
    assert requested == [OUTER, FRAME, hop]


def test_results_frame_eligibility_is_shared_by_frames_and_redirects():
    host = "careers-acme.icims.com"
    assert icims._is_results_frame(httpx.URL(FRAME), host)
    for path in SAME_HOST_INELIGIBLE:
        assert not icims._is_results_frame(httpx.URL(HOST + path), host)


def test_second_hop_cross_host_redirect_is_not_followed():
    hop = HOST + "/jobs/search?ss=1&in_iframe=1&hashed=1"
    routes = {
        OUTER: iframe(FRAME_SRC),
        FRAME: redirect(hop),
        hop: redirect("https://evil.example/jobs/search?in_iframe=1"),
        "https://evil.example/jobs/search?in_iframe=1": link(JOB_FRAME),
    }
    urls, requested = run(routes)
    assert urls == []
    assert requested[:3] == [OUTER, FRAME, hop]
    assert not any(url.startswith("https://evil.example") for url in requested)


def test_same_host_https_redirect_is_followed():
    hop = HOST + "/jobs/search?ss=1&in_iframe=1&hashed=1"
    urls, requested = run({OUTER: iframe(FRAME_SRC), FRAME: redirect("/jobs/search?ss=1&in_iframe=1&hashed=1"),
                           hop: link("/jobs/1990/data-engineer/job")})
    assert urls == [JOB_FRAME]
    assert requested == [OUTER, FRAME, hop]


def test_same_host_redirect_loop_is_bounded():
    a, b = FRAME, HOST + "/jobs/search?ss=1&in_iframe=1&loop=1"
    urls, requested = run({OUTER: link(JOB_OUTER) + iframe(FRAME_SRC), a: redirect(b), b: redirect(a)})
    assert urls == [JOB_OUTER]
    assert len(requested) - 1 == icims.MAX_RESULTS_FRAME_REDIRECTS + 1


def test_client_request_hooks_run_on_every_frame_hop():
    hop = HOST + "/jobs/search?ss=1&in_iframe=1&hashed=1"
    seen = []
    urls, _ = run(
        {OUTER: iframe(FRAME_SRC), FRAME: redirect(hop), hop: link(JOB_FRAME)},
        hooks={"request": [lambda request: seen.append(str(request.url))]},
    )
    assert urls == [JOB_FRAME]
    assert seen == [OUTER, FRAME, hop]


def test_retrieval_policy_refusal_on_the_frame_keeps_outer_candidates():
    def refuse_frames(request):
        if "in_iframe" in str(request.url):
            raise httpx.RequestError("refused by policy", request=request)

    urls, requested = run({OUTER: link(JOB_OUTER) + iframe(FRAME_SRC), FRAME: link(JOB_FRAME)},
                          hooks={"request": [refuse_frames]})
    assert urls == [JOB_OUTER]
    assert FRAME not in requested


# One frame per search page; frames inside the frame are never followed.

def test_nested_frames_are_not_followed():
    nested = HOST + "/jobs/search?ss=1&in_iframe=1&nested=1"
    frame = link(JOB_FRAME) + iframe("/jobs/search?ss=1&in_iframe=1&nested=1")
    urls, requested = run({OUTER: iframe(FRAME_SRC), FRAME: frame, nested: link(HOST + "/jobs/7/data-engineer/job")})
    assert urls == [JOB_FRAME]
    assert requested == [OUTER, FRAME]


def test_only_the_first_qualifying_frame_is_fetched():
    second = HOST + "/jobs/search?ss=1&in_iframe=1&second=1"
    outer = iframe(FRAME_SRC) + iframe("/jobs/search?ss=1&in_iframe=1&second=1")
    urls, requested = run({OUTER: outer, FRAME: "", second: link(JOB_FRAME)})
    assert urls == []
    assert requested.count(FRAME) == 1 and second not in requested


def test_pages_without_a_results_frame_are_unchanged():
    urls, requested = run({OUTER: link(JOB_OUTER)})
    assert urls == [JOB_OUTER]
    assert requested == [OUTER]
