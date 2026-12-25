"""How each job board site's list and posting are read, from made-up answers in each site's format."""
import json

import httpx
import pytest

from src.ats_search import boards
from src.ats_search.reader import BLOCKED, FAILED, REFUSALS_PER_SITE, Reader, Unreadable
from src.enrichment import host_pauses
from src.enrichment.host_pauses import RateLimitGuard

UUID = "0f8fad5b-d9cb-469f-a165-70867728950e"
WORDS = "We build data pipelines with SQL and Python for the whole company every day. " * 12
HTML = f"<p>{WORDS}</p>"


def ld(company="Harbor Freight Lines", title="Data Engineer"):
    data = {"@context": "https://schema.org", "@type": "JobPosting", "title": title, "description": HTML,
            "hiringOrganization": {"@type": "Organization", "name": company},
            "jobLocation": {"@type": "Place", "address": {"addressLocality": "Austin", "addressRegion": "TX", "addressCountry": "US"}}}
    return f'<html><head><script type="application/ld+json">{json.dumps(data)}</script></head><body><h1>{title}</h1></body></html>'


@pytest.fixture
def reader(monkeypatch):
    monkeypatch.setattr(host_pauses, "_sleep", lambda seconds: None)

    def build(answers, statuses=None):
        """``answers``: {start of an address: JSON data or text}."""
        def handler(request):
            handler.requests.append(request)
            if status := (statuses or {}).get(request.url.host):
                return httpx.Response(status)
            for start in sorted(answers, key=len, reverse=True):
                if str(request.url).startswith(start):
                    answer = answers[start](request) if callable(answers[start]) else answers[start]
                    return httpx.Response(200, text=answer) if isinstance(answer, str) else httpx.Response(200, json=answer)
            return httpx.Response(404)
        handler.requests = []
        guard = RateLimitGuard()
        client = httpx.Client(transport=httpx.MockTransport(handler))
        guard.install(client)
        made = Reader(client, guard)
        made.handler = handler
        return made
    return build


def test_smartrecruiters(reader):
    base = "https://api.smartrecruiters.com/v1/companies/Acme/postings"
    item = {"id": "743999", "name": "Data Engineer", "company": {"name": "Acme Holdings"}, "releasedDate": "2026-12-20T10:00:00Z",
            "location": {"city": "Austin", "region": "TX", "country": "us", "remote": True}}
    ad = {"jobAd": {"sections": {"jobDescription": {"title": "Job", "text": HTML}, "qualifications": {"title": "Requirements", "text": "<li>SQL</li>"}}}}
    page = reader({base + "?": {"content": [item]}, base + "/743999": {**item, **ad}})
    (job,), complete = boards.read_list(page, boards.Board("smartrecruiters", "Acme"), ())
    assert complete and (job.company, job.location, job.posted) == ("Acme Holdings", "Austin, TX, US (Remote)", "2026-12-20")
    text = boards.plain(boards.read(page, job).description)
    assert "data pipelines" in text and "Requirements\nSQL" in text


def test_workable_and_a_posting_that_left_the_list(reader):
    page = reader({"https://apply.workable.com/api/v1/widget/accounts/acme": {"name": "Acme Holdings", "jobs": [
        {"shortcode": "AB12CD34EF", "title": "Data Engineer", "city": "Austin", "state": "Texas", "country": "United States", "description": HTML}]}})
    (job,), complete = boards.read_list(page, boards.Board("workable", "acme"), ())
    assert complete and job.company == "Acme Holdings" and job.location == "Austin, Texas, United States"
    assert boards.read(page, boards.named("https://apply.workable.com/acme/j/FFFFFFFFFF/")).closed
    assert len(page.handler.requests) == 1                              # the list is requested once


def test_ashby_leaves_out_unlisted_jobs(reader):
    jobs = [{"id": UUID, "title": "Data Engineer", "location": "Austin", "isRemote": True, "workplaceType": "Remote",
             "descriptionHtml": HTML, "publishedAt": "2026-12-20T00:00:00Z"},
            {"id": UUID[:-1] + "f", "title": "Hidden", "isListed": False}]
    page = reader({"https://api.ashbyhq.com/posting-api/job-board/acme": {"jobs": jobs}, "https://jobs.ashbyhq.com/acme/": ld()})
    (job,), _ = boards.read_list(page, boards.Board("ashby", "acme"), ())
    assert job.location == "Austin (Remote)" and not job.company
    assert boards.read(page, job).company == "Harbor Freight Lines"


def test_bamboohr(reader):
    base = "https://acme.bamboohr.com/careers"
    page = reader({base + "/list": {"result": [{"id": "12", "jobOpeningName": "Data Engineer", "atsLocation": {"city": "Austin", "state": "Texas"}}]},
                   base + "/12/detail": {"result": {"jobOpening": {"jobOpeningName": "Data Engineer", "description": HTML, "jobOpeningStatus": "Open",
                                                                   "atsLocation": {"city": "Austin", "state": "Texas", "country": "United States"}}}},
                   base + "/company-info": {"result": {"name": "Acme Holdings"}}})
    (job,), _ = boards.read_list(page, boards.Board("bamboohr", "acme"), ())
    read = boards.read(page, job)
    assert (read.company, read.location) == ("Acme Holdings", "Austin, Texas, United States") and "SQL" in boards.plain(read.description)


def test_a_marketing_page_instead_of_a_list_is_a_failure(reader):
    page = reader({"https://acme.bamboohr.com/careers/list": "<html>Try BambooHR</html>"})
    with pytest.raises(Unreadable) as error:
        boards.read_list(page, boards.Board("bamboohr", "acme"), ())
    assert error.value.kind == FAILED


def test_jazzhr_and_icims_lists_from_their_pages(reader):
    page = reader({
        "https://acme.applytojob.com/apply": '<h3><a href="/apply/AbCdEf1234/Data-Engineer">Data Engineer</a></h3><a href="/apply">All</a>',
        "https://careers-acme.icims.com/jobs/search": lambda request: (
            '<a href="https://careers-acme.icims.com/jobs/77/data-engineer/job?in_iframe=1"><h3>Data Engineer</h3></a>'
            if request.url.params["pr"] == "0" else "<p>No jobs</p>"),
        "https://careers-acme.icims.com/jobs/77/data-engineer/job?in_iframe=1": ld()})
    (job,), complete = boards.read_list(page, boards.Board("jazzhr", "acme"), ())
    assert complete and (job.posting_id, job.title) == ("AbCdEf1234", "Data Engineer")
    (job,), complete = boards.read_list(page, boards.Board("icims", "careers-acme"), ("data engineer",))
    assert not complete and boards.read(page, job).company == "Harbor Freight Lines"


def test_breezy_rippling_and_jobvite(reader):
    page = reader({
        "https://acme.breezy.hr/json": [{"url": "https://acme.breezy.hr/p/0123456789ab-data-engineer", "name": "Data Engineer",
                                         "company": {"name": "Acme Holdings"}, "location": {"name": "Austin, TX", "is_remote": False}}],
        "https://api.rippling.com/platform/api/ats/v1/board/acme/jobs": [
            {"uuid": UUID, "name": "Data Engineer", "workLocation": {"label": "Austin, TX"}},
            {"uuid": UUID, "name": "Data Engineer", "workLocation": {"label": "Remote (US)"}}],
        "https://jobs.jobvite.com/acme/jobs": '<a href="/acme/job/oAbC123">Data Engineer</a>'})
    (job,), _ = boards.read_list(page, boards.Board("breezy", "acme"), ())
    assert (job.company, job.location) == ("Acme Holdings", "Austin, TX")
    (job,), _ = boards.read_list(page, boards.Board("rippling", "acme"), ())
    assert job.location == "Austin, TX; Remote (US)"
    (job,), complete = boards.read_list(page, boards.Board("jobvite", "acme"), ())
    assert job.url == "https://jobs.jobvite.com/acme/job/oAbC123" and not complete


def test_pinpoint_teamtailor_and_gem_take_the_company_from_the_posting(reader):
    rss = ('<?xml version="1.0"?><rss xmlns:tt="https://teamtailor.com/locations"><channel><item><title>Data Engineer</title>'
           f"<link>https://acme.teamtailor.com/jobs/123-data-engineer</link><description>&lt;p&gt;{WORDS}&lt;/p&gt;</description>"
           "<remoteStatus>fully</remoteStatus><tt:locations><tt:location><tt:city>Austin</tt:city><tt:country>United States</tt:country>"
           "</tt:location></tt:locations></item></channel></rss>")
    page = reader({
        "https://acme.pinpointhq.com/postings.json": {"data": [{"url": f"https://acme.pinpointhq.com/postings/{UUID}", "title": "Data Engineer",
                                                                "description": HTML, "location": {"city": "Austin", "province": "Texas"}}]},
        f"https://acme.pinpointhq.com/postings/{UUID}": ld(), "https://acme.teamtailor.com/jobs.rss": rss,
        "https://acme.teamtailor.com/jobs/123-data-engineer": ld(),
        "https://api.gem.com/job_board/v0/acme/job_posts/": [{"id": "abcdefgh12", "title": "Data Engineer", "content": HTML,
                                                             "absolute_url": "https://jobs.gem.com/acme/abcdefgh12", "location": {"name": "Austin"}}],
        "https://jobs.gem.com/acme/abcdefgh12": ld()})
    for site in ("pinpoint", "teamtailor", "gem"):
        (job,), complete = boards.read_list(page, boards.Board(site, "acme"), ())
        assert complete and not job.company and "SQL" in boards.plain(job.description), site
        assert boards.read(page, job).company == "Harbor Freight Lines", site
    assert "Austin, United States (Remote)" == boards.read_list(page, boards.Board("teamtailor", "acme"), ())[0][0].location


def test_paylocity(reader):
    data = {"Jobs": [{"JobId": 42, "JobTitle": "Data Engineer", "LocationName": "Austin", "PublishedDate": "2026-12-20T00:00:00"}]}
    page = reader({f"https://recruiting.paylocity.com/recruiting/jobs/All/{UUID}/": f"<script>window.pageData = {json.dumps(data)};</script>",
                   "https://recruiting.paylocity.com/Recruiting/Jobs/Details/42": ld()})
    (job,), _ = boards.read_list(page, boards.Board("paylocity", UUID), ())
    assert job.key == boards.named("https://recruiting.paylocity.com/Recruiting/Jobs/Details/42/Acme-Data-Engineer").key
    assert boards.read(page, job).company == "Harbor Freight Lines"


def test_oracle_names_a_company_only_when_the_posting_does(reader):
    base = "https://eeho.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/"
    detail = {"Title": "Data Engineer", "ExternalDescriptionStr": HTML, "PrimaryLocation": "Austin, TX, United States"}
    page = reader({base + "recruitingCEJobRequisitions?": {"items": [{"requisitionList": [
        {"Id": "9", "Title": "Data Engineer", "PrimaryLocation": "Austin, TX, United States"}]}]},
        base + "recruitingCEJobRequisitionDetails?": {"items": [detail]}})
    (job,), complete = boards.read_list(page, boards.Board("oracle", "eeho.fa.us2.oraclecloud.com/CX_1"), ("data engineer",))
    assert not complete and boards.read(page, job).company == ""
    detail["LegalEmployer"] = "Acme Holdings"
    assert boards.read(page, job).company == "Acme Holdings"


def test_workday_stops_at_the_first_page_without_the_role(reader):
    def jobs(request):
        body = json.loads(request.content)
        title = "Data Engineer" if body["offset"] < 40 else "Warehouse Clerk"
        return {"jobPostings": [{"title": title, "externalPath": f"/job/Austin/{title.replace(' ', '-')}_R{body['offset'] + n}",
                                 "locationsText": "Austin"} for n in range(20)]}
    page = reader({"https://acme.wd1.myworkdayjobs.com/wday/cxs/acme/Careers/jobs": jobs})
    found, complete = boards.read_list(page, boards.Board("workday", "acme.wd1.myworkdayjobs.com/Careers"), ("data engineer",))
    assert len(page.handler.requests) == 3 and len(found) == 60 and not complete


def test_a_site_is_left_after_several_hosts_refuse(reader):
    hosts = [f"company{n}.breezy.hr" for n in range(REFUSALS_PER_SITE + 1)]
    page = reader({}, dict.fromkeys(hosts, 403))
    for host in hosts:
        with pytest.raises(Unreadable) as error:
            boards.read_list(page, boards.Board("breezy", host.split(".")[0]), ())
        assert error.value.kind == BLOCKED
    assert len(page.handler.requests) == REFUSALS_PER_SITE and page.stopped("breezy") and not page.stopped("lever")


def test_a_security_check_counts_as_a_refusal(reader):
    page = reader({"https://jobs.jobvite.com/acme/job/oAbC123":
                   "<html><head><title>Just a moment...</title></head><body>Verify you are human. Checking your browser.</body></html>"})
    listing = boards.named("https://jobs.jobvite.com/acme/job/oAbC123")
    with pytest.raises(Unreadable) as error:
        boards.read(page, listing)
    assert error.value.kind == BLOCKED


def test_every_searched_and_left_out_site_of_the_request_is_named():
    names = {site.name for site in boards.SITES.values()} | set(boards.LEFT_OUT)
    assert len(boards.SITES) == 19 and len(names) == 25


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
