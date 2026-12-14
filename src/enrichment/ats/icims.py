"""Thin iCIMS candidate discovery using static listings when available."""

from __future__ import annotations

from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup

from src.enrichment.ats.base import (
    OfficialJobCandidate,
    anchors_from_html,
    clean_text,
    company_slug_candidates,
    filter_and_rank_candidates,
    make_candidate,
    safe_get,
)


SOURCE = "icims"
# Same-host redirects tolerated while fetching the single results frame.
MAX_RESULTS_FRAME_REDIRECTS = 3


def parse_icims_jobs_from_html(
    html_text: str,
    base_url: str,
    company_name: str | None,
) -> list[OfficialJobCandidate]:
    soup = BeautifulSoup(
        html_text,
        "html.parser",
    )
    candidates: list[OfficialJobCandidate] = []

    for element in soup.select("[data-job-title], [data-title]"):
        title = (
            element.get("data-job-title")
            or element.get("data-title")
            or element.get_text(" ", strip=True)
        )
        anchor = element.find("a", href=True)

        if anchor is None and element.name == "a" and element.has_attr("href"):
            anchor = element

        if anchor is None:
            continue

        parent_text = clean_text(
            element.get_text(" ", strip=True)
        )
        location = parent_text.replace(
            clean_text(title),
            " ",
        ).strip()
        candidate = make_candidate(
            url=anchor.get("href"),
            title=title,
            company=company_name,
            location=location,
            source=SOURCE,
            base_url=base_url,
        )

        if candidate:
            candidates.append(candidate)

    candidates.extend(
        anchors_from_html(
            html_text=html_text,
            base_url=base_url,
            source=SOURCE,
            expected_company=company_name,
        )
    )

    return candidates


def _is_results_frame(url: httpx.URL, host: str) -> bool:
    """The tenant's results frame: ``https://<host>/jobs/search?...in_iframe=1``.

    HTTPS on exactly ``host`` at the default port, with no embedded
    credentials, on the inventory path and carrying the iframe marker.
    """
    return (
        url.scheme == "https"
        and url.host == host
        and url.port is None
        and not url.userinfo
        and url.path == "/jobs/search"
        and "1" in url.params.get_list("in_iframe")
    )


def results_frame_url(
    html_text: str,
    page_url: str | httpx.URL,
) -> httpx.URL | None:
    """The tenant's own results frame (``/jobs/search?...in_iframe=1``), if embedded.

    URLs are parsed as HTTPX will request them. Only a results frame on the
    page's own host qualifies (see ``_is_results_frame``); the first one
    wins. Malformed frame URLs are skipped and never raised, so a bad frame
    cannot discard the outer page's candidates.
    """
    try:
        page = httpx.URL(str(page_url))
    except (httpx.InvalidURL, ValueError, TypeError):
        return None

    if page.scheme != "https" or not page.host:
        return None

    soup = BeautifulSoup(html_text, "html.parser")

    for frame in soup.find_all("iframe", src=True):
        try:
            url = page.join(str(frame["src"]).strip())
            qualifies = _is_results_frame(url, page.host)
        except (httpx.InvalidURL, ValueError, TypeError):
            continue

        if qualifies:
            return url

    return None


def fetch_results_frame(
    client: httpx.Client,
    frame_url: httpx.URL,
) -> httpx.Response | None:
    """Fetch the results frame once, without leaving the results frame.

    Redirects are not followed automatically: each Location is resolved by
    HTTPX and followed only while it is itself an eligible results frame on
    the same host (``_is_results_frame``: HTTPS, default port, no
    credentials, inventory path, iframe marker), up to a small bound. A
    redirect to an application, login or any other path ends the fetch. The
    client's request and response hooks (retrieval policy, run guards) still
    run on every hop. Nothing inside the frame is followed. Failures return
    ``None``.
    """
    host = frame_url.host
    url = frame_url

    for _ in range(MAX_RESULTS_FRAME_REDIRECTS + 1):
        try:
            response = client.get(url, follow_redirects=False)
        except (httpx.RequestError, httpx.InvalidURL):
            return None

        if response.next_request is None:
            return response if response.is_success else None

        url = response.next_request.url

        if not _is_results_frame(url, host):
            return None

    return None


def discover_candidates(
    job: dict,
    client: httpx.Client,
) -> list[OfficialJobCandidate]:
    company_name = str(job.get("company_name") or "")
    title = str(job.get("title") or "")
    candidates: list[OfficialJobCandidate] = []
    encoded_title = quote_plus(title)

    for slug in company_slug_candidates(company_name):
        search_urls = [
            (
                f"https://careers-{slug}.icims.com/jobs/search"
                f"?ss=1&searchKeyword={encoded_title}"
            ),
            (
                f"https://{slug}.icims.com/jobs/search"
                f"?ss=1&searchKeyword={encoded_title}"
            ),
        ]

        for search_url in search_urls:
            response = safe_get(client, search_url)

            if response is None:
                continue

            candidates.extend(
                parse_icims_jobs_from_html(
                    html_text=response.text,
                    base_url=search_url,
                    company_name=company_name,
                )
            )

            # Results are often rendered only inside the tenant's own results
            # frame. Parse that one frame in addition to the outer page; the
            # combined list goes through the shared dedup and ranking below.
            # Frames nested inside it are never followed.
            frame_url = results_frame_url(
                response.text,
                getattr(response, "url", None) or search_url,
            )

            if frame_url is not None and frame_url.host == httpx.URL(search_url).host:
                framed = fetch_results_frame(client, frame_url)

                if framed is not None:
                    candidates.extend(
                        parse_icims_jobs_from_html(
                            html_text=framed.text,
                            base_url=str(framed.url),
                            company_name=company_name,
                        )
                    )

            if candidates:
                break

        if candidates:
            break

    return filter_and_rank_candidates(
        job=job,
        candidates=candidates,
    )
