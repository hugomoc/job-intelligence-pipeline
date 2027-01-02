"""Offline J-40 regression tests for the Jan 1 patch based on 38bb8fc.

Run from the patched checkout with python -m pytest -q path/to/test_j40_link_review.py
These tests perform no network requests and need no user data or database.
"""
import json
from types import SimpleNamespace
from unittest.mock import patch

from src.enrichment import company_pages as pages
from src.enrichment import job_description as jd
from src.enrichment.retrieval_policy import opaque_email_tracker

BASE = "https://careers.example.com/jobs/"
OTHER = "Text from another employer. " * 60


def posting(company, number=None, url=None, text=None):
    data = {"@type": "JobPosting", "title": "Data Engineer",
            "hiringOrganization": {"@type": "Organization", "name": company}}
    if number:
        data["identifier"] = {"@type": "PropertyValue", "value": number}
    if url:
        data["url"] = url
    if text:
        data["description"] = text
    return data


def extract(url, nodes):
    script = SimpleNamespace(string=json.dumps(nodes))
    soup = SimpleNamespace(find_all=lambda *a, **kw: [script])
    return jd.extract_json_ld_job_metadata(soup, url), jd.extract_json_ld_description(soup, url)


def test_same_title_cannot_supply_another_employers_description():
    url = BASE + "1111"
    a = posting("Example", "1111", url)
    b = posting("Other Health", text=OTHER)
    for pair in ([a, b], [b, a]):
        meta, text = extract(url, pair)
        assert not text, (meta, text[:70])


def test_exact_posting_keeps_its_own_shorter_description():
    url = BASE + "1111"
    a = posting("Example", "1111", url, "Build data pipelines.")
    b = posting("Other Health", text=OTHER)
    meta, text = extract(url, [a, b])
    assert meta["job_id"] == "1111"
    assert text.strip() == "Build data pipelines.", text[:70]


def candidates(param, reverse):
    urls = [BASE + "open?" + param + "=" + v for v in ("1", "2")]
    nodes = [posting("Example", key, url, "Requirements for requisition " + key)
             for key, url in zip(("1111", "2222"), urls)]
    results = []
    for key, url in zip(("1111", "2222"), urls):
        meta, text = extract(url, nodes)
        assert meta["job_id"] == key and key in text
        results.append(SimpleNamespace(final_url=url, resolved_job_id=key,
                                       resolved_job_id_source="jobposting_json_ld",
                                       description=text, postings_listed=0))
    if reverse:
        results.reverse()
    job = dict(record_key="synthetic", title="Data Engineer", company_name="Example",
               rejected_postings=results)
    # Both pages already passed content checks. Test only the subsequent
    # question of whether the employer link selector preserves two distinct IDs.
    with patch.object(pages, "rejection", return_value=""):
        pages.settle(job)
    return job["employer_pages"]


def test_distinct_identified_openings_never_leave_one_arbitrary_button():
    errors = {}
    for param in ("guid", "ref", "s", "opportunity"):
        for reverse in (False, True):
            found = candidates(param, reverse)
            if len(found) == 1:
                errors[(param, reverse)] = found
    assert not errors, errors


def test_opaque_private_click_links_are_not_stored_as_description_sources():
    urls = ["https://alerts.example.com/ls/click/PRIVATE",
            "https://delivery.example.com/track/click/PRIVATE",
            "https://www.ziprecruiter.com/ekm/PRIVATE"]
    assert all(opaque_email_tracker(u) for u in urls)
    assert not [u for u in urls if pages.source_address(SimpleNamespace(final_url=u))]


def test_real_final_posting_url_survives():
    url = BASE + "open?opportunity=1111"
    result = SimpleNamespace(requested_url="https://alerts.example.com/ls/click/PRIVATE", final_url=url)
    assert pages.source_address(result) == url
