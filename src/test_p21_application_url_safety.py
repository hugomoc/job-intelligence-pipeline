"""P21: automated retrieval never enters application forms or sign-in pages.

Mocked HTTP only (httpx.MockTransport). No live requests, form submission,
authentication or paid search calls.
"""
from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from src import enrich_jobs
from src.enrichment import employer_careers as careers
from src.enrichment import official_job_resolver as resolver
from src.enrichment import retrieval_diagnostics
from src.enrichment.job_description import create_http_client, fetch_job_description
from src.enrichment.retrieval_policy import (
    APPLICATION_FORM, AUTHENTICATION, POLICY_SKIPPED, blocked_destination, protected_application_destination,
)
from src.test_daily_workflow_service import disposable_enrichment_database

TENANT = "https://intellitech-llc.careerplug.com"
DETAIL = TENANT + "/jobs/3455132"
FORM = TENANT + "/jobs/3455132/apps/new"            # observed P1 redirect target
PAGE = "<html><body><h1>Data Engineer</h1><p>" + "Build reliable data pipelines with SQL. " * 60 + "</p></body></html>"


class Site:
    def __init__(self, pages=None):
        self.pages = dict(pages or {})
        self.requests: list[str] = []

    def __call__(self, request):
        url = str(request.url)
        self.requests.append(url)
        body = self.pages.get(url, PAGE)
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200, text=body, headers={"content-type": "text/html"}, request=request)


def protected_client(site):
    from src.enrichment.retrieval_policy import protect_http_client
    return protect_http_client(httpx.Client(transport=httpx.MockTransport(site), follow_redirects=True))


def redirect(location, status=302):
    return httpx.Response(status, headers={"location": location})


# --------------------------------------------------------------- classification
@pytest.mark.parametrize("url", [
    FORM, FORM + "/", FORM + "?src=email&utm_source=x", TENANT + "/JOBS/3455132/APPS/NEW",
    TENANT + "/jobs/3455132/apps%2Fnew", TENANT + "/jobs/3455132/apps%252Fnew", TENANT + "/jobs/3455132/./apps/new",
    "https://acme.example-ats.com/jobs/77/applications/new",
    "https://acme.example-ats.com/careers/candidates/new?job=77",
    "https://acme.example-ats.com/job/77/easy-apply", "https://acme.example-ats.com/job/77/apply-now",
    "https://careers-acme.icims.com/jobs/1990/data-engineer/job?mode=apply",
    "https://jobs.lever.co/acme/11111111-2222-3333-4444-555555555555/apply",
    "https://jobs.ashbyhq.com/acme/c23f88f8-b476-4a43-b12c-8773086e65a1/application",
    "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Remote/Data-Engineer_R1/apply/applyManually",
    "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Remote/Data-Engineer_R1/apply/autofillWithResume",
])
def test_application_forms_are_protected(url):
    kind, destination = protected_application_destination(url)
    assert kind == APPLICATION_FORM and "?" not in destination
    assert blocked_destination(url) == destination


@pytest.mark.parametrize("url", [
    "https://careers.acme.com/login", "https://careers.acme.com/users/sign_in", "https://careers.acme.com/account/log-in",
    "https://careers-acme.icims.com/jobs/1990/data-engineer/login", "https://login.icims.com/x",
    "https://auth.workday.com/x", "https://careers.acme.com/oauth2/authorize?client_id=1",
    "https://careers.acme.com/sso/saml",
])
def test_sign_in_pages_are_protected(url):
    assert protected_application_destination(url)[0] == AUTHENTICATION and blocked_destination(url)


def test_existing_alert_and_account_protection_is_unchanged():
    assert blocked_destination("https://www.lensa.com/login") == "https://www.lensa.com/login"
    assert blocked_destination("https://email.lensa.com/f/a/token") == "https://email.lensa.com/f/a"
    assert blocked_destination("https://www.ziprecruiter.com/km/abc") == "https://www.ziprecruiter.com/km"
    assert blocked_destination("https://cts.indeed.com/v3/abc") == "https://cts.indeed.com"


@pytest.mark.parametrize("url", [
    DETAIL, TENANT + "/jobs", DETAIL + "/", DETAIL + "?src=email",
    "https://acme.applytojob.com/apply/AbC123xyZ9/Data-Engineer", "https://acme.applytojob.com/apply",
    "https://job-boards.greenhouse.io/acme/jobs/1990", "https://boards.greenhouse.io/acme/jobs/1990?gh_jid=1990",
    "https://jobs.lever.co/acme/11111111-2222-3333-4444-555555555555",
    "https://acme.wd5.myworkdayjobs.com/en-US/External/job/Remote/Data-Engineer_R1",
    "https://careers-acme.icims.com/jobs/1990/data-engineer/job?in_iframe=1",
    "https://jobs.ashbyhq.com/acme/c23f88f8-b476-4a43-b12c-8773086e65a1",
    "https://jobs.smartrecruiters.com/Acme/743999851547431-data-engineer",
    "https://acme.breezy.hr/p/1a2b3c4d5e6f-data-engineer", "https://apply.workable.com/acme/j/ABC123DEF/",
    "https://acme.pinpointhq.com/en/postings/1a2b3c4d-1111-2222-3333-444455556666",
    "https://examplewidget.avature.net/careers/ApplicationMethods?jobId=456",
    # Look-alike public postings.
    "https://careers.acme.com/jobs/123/new-grad-data-engineer", "https://careers.acme.com/jobs/applications-engineer-42",
    "https://careers.acme.com/job/apps-developer/42", "https://careers.acme.com/jobs/data-engineer-apply-today",
    "https://careers.acme.com/app/new-york-data-engineer", "https://careers.acme.com/jobs/login-systems-engineer-7",
    "https://applicants.example.com/job/339/243255/apply",   # trailing apply outside Lever/Ashby is not assumed
    "https://loginradius.com/careers/data-engineer",
])
def test_public_job_details_and_look_alikes_are_not_protected(url):
    assert protected_application_destination(url) is None and blocked_destination(url) is None


# ------------------------------------------------------------------ requests
def test_direct_careerplug_form_is_refused_before_any_request():
    site = Site()
    with protected_client(site) as client:
        result = fetch_job_description(FORM, client)
    assert site.requests == []
    assert result.status == POLICY_SKIPPED and result.http_status is None
    assert result.access_signal == "policy_skipped:application_form"
    assert "Automated retrieval not permitted (application form)" in result.error_message


def test_public_detail_redirecting_to_the_form_is_not_followed():
    site = Site({DETAIL: redirect("/jobs/3455132/apps/new")})
    with protected_client(site) as client:
        result = fetch_job_description(DETAIL, client)
    assert site.requests == [DETAIL] and FORM not in site.requests
    assert result.status == POLICY_SKIPPED and result.final_url == FORM
    assert result.word_count == 0 and not result.resolved_company and not result.resolved_job_id


def test_multiple_redirect_hops_ending_at_a_form_stop_before_the_form():
    hop = "https://track.example.net/r/abc"
    site = Site({hop: redirect(DETAIL, 301), DETAIL: redirect(TENANT + "/jobs/3455132/start", 302),
                 TENANT + "/jobs/3455132/start": redirect(FORM, 307)})
    with protected_client(site) as client:
        result = fetch_job_description(hop, client)
    assert site.requests == [hop, DETAIL, TENANT + "/jobs/3455132/start"]
    assert result.status == POLICY_SKIPPED


def test_redirect_to_a_sign_in_page_is_not_followed():
    site = Site({DETAIL: redirect("https://login.careerplug.com/session/new")})
    with protected_client(site) as client:
        result = fetch_job_description(DETAIL, client)
    assert "login.careerplug.com" not in " ".join(site.requests)
    assert result.access_signal == "policy_skipped:authentication"


@pytest.mark.parametrize("url", [DETAIL, TENANT + "/jobs", "https://acme.applytojob.com/apply/AbC123xyZ9/Data-Engineer",
                                 "https://acme.applytojob.com/apply"])
def test_public_careerplug_and_jazzhr_pages_are_still_retrieved(url):
    site = Site()
    with protected_client(site) as client:
        result = fetch_job_description(url, client)
    assert site.requests == [url] and result.status != POLICY_SKIPPED and result.http_status == 200


def test_jazzhr_listing_discovery_is_unchanged():
    from src.enrichment.ats import jazzhr
    listing = ("<a href='https://acme.applytojob.com/apply/AbC123xyZ9/Data-Engineer'>Data Engineer</a>")
    site = Site({"https://acme.applytojob.com/apply": listing})
    with protected_client(site) as client:
        candidates = jazzhr.discover_candidates({"company_name": "Acme", "title": "Data Engineer"}, client)
    assert "https://acme.applytojob.com/apply" in site.requests
    assert [c.url for c in candidates] == ["https://acme.applytojob.com/apply/AbC123xyZ9/Data-Engineer"]


def test_employer_chain_refuses_form_redirects_with_a_distinct_reason():
    trace = []
    site = Site({DETAIL: redirect(FORM)})
    with httpx.Client(transport=httpx.MockTransport(site)) as client:
        pages = careers.PublicPages(client, trace)
        assert pages.get(DETAIL) is None
    assert FORM not in site.requests
    assert {"url": FORM, "reason": "protected_application_form_not_requested"} in trace


# ---------------------------------------------------------------- diagnostics
def test_diagnostics_distinguish_protected_destinations_from_http_errors():
    site = Site({DETAIL: redirect(FORM), TENANT + "/jobs/999": httpx.Response(404)})
    with protected_client(site) as client:
        protected = fetch_job_description(DETAIL, client)
        missing = fetch_job_description(TENANT + "/jobs/999", client)
    job = {"record_key": "p21"}
    entry = retrieval_diagnostics.record(job, stage="source", url=DETAIL, result=protected, method="policy")
    error = retrieval_diagnostics.record(job, stage="source", url=TENANT + "/jobs/999", result=missing)
    assert entry["access"] == retrieval_diagnostics.PROTECTED_APPLICATION and entry["failure"] is None
    assert "not an HTTP error" in entry["uncertainty"] and entry["http_status"] is None
    assert error["access"] == retrieval_diagnostics.POSTING_NOT_FOUND and error["http_status"] == 404
    # Existing alert-tracker skips keep their own classification.
    with protected_client(site) as client:
        lensa = fetch_job_description("https://email.lensa.com/f/a/token", client)
        sign_in = fetch_job_description("https://careers.acme.com/users/sign_in", client)
    assert retrieval_diagnostics.access_classification(lensa) == "policy_skipped"
    assert retrieval_diagnostics.access_classification(sign_in) == retrieval_diagnostics.PROTECTED_AUTHENTICATION


# ------------------------------------------- manual links vs automated fetch
def test_manual_application_link_is_kept_while_automated_retrieval_is_refused():
    from src.ui.job_links import select_job_open_target
    job = {"source": "careerplug", "apply_url": FORM, "official_job_url": None, "official_url_status": None,
           "title": "Data Engineer", "company_name": "IntelliTech"}
    target = select_job_open_target(job)
    assert target.url == FORM                       # the user may still open it manually
    assert blocked_destination(FORM) is not None    # the pipeline never fetches it


# ------------------------------- no ownership, activity, exclusion or search
def test_actionability_reports_protected_destination_as_unknown_not_closed_or_active():
    from src.actionability import Settings, check_job
    from src.test_employer_careers import POST, trusted
    form = "https://careers.examplewidget.com/job/allen/data-engineer/12345/apps/new"
    site = Site({POST: redirect(form)})
    with protected_client(site) as client:
        checked = check_job(trusted(), client, Settings())
    assert form not in site.requests
    assert checked.status == "UNKNOWN"
    assert checked.reason == "Automated retrieval not permitted: application form destination"
    assert checked.evidence.get("error_category") == "protected_application"


class Discovery:
    def __init__(self):
        self.stages: list[tuple] = []

    def __call__(self, job, client, stages=None, **kwargs):
        self.stages.append(tuple(stages or ()))
        return resolver.OfficialJobResolutionResult(
            status=resolver.OFFICIAL_NOT_FOUND, official_job_url=None, official_url_source="employer",
            official_url_resolved_at=datetime.now(timezone.utc), official_url_confidence=None,
            official_url_validation_reason="synthetic", resolved_title=None, resolved_company=None,
            resolved_location=None)


def enrichment_job(apply_url, **extra):
    return {"record_key": "p21", "source": "jobright", "title": "Data Engineer", "company_name": "IntelliTech LLC",
            "location": "Remote", "apply_url": apply_url, "needs_description_enrichment": True,
            "description": "", "description_state": "NEEDS_ENRICHMENT", "current_word_count": 0, **extra}


@pytest.mark.parametrize("apply_url,pages,searches", [
    (FORM, {}, 0),                                        # protected source: no paid search added
    (DETAIL, {DETAIL: redirect(FORM)}, 0),                # protected redirect hop: same
    (DETAIL, {DETAIL: httpx.Response(404)}, 1),           # ordinary failure: existing search fallback unchanged
])
def test_protected_source_keeps_employer_discovery_and_adds_no_search(monkeypatch, apply_url, pages, searches):
    discovery = Discovery()
    monkeypatch.setattr(enrich_jobs, "resolve_official_job", discovery)
    site = Site(pages)
    job = enrichment_job(apply_url)
    with disposable_enrichment_database(), protected_client(site) as client:
        processed = enrich_jobs.process_enrichment_job(job, client)
    assert FORM not in site.requests
    assert sum(resolver.SEARCH_STAGE in s for s in discovery.stages) == searches
    assert any(resolver.DIRECT_STAGE in s for s in discovery.stages)          # employer/ATS discovery kept
    if searches == 0:
        assert processed.stored_status == POLICY_SKIPPED and processed.updated is False
        assert processed.official_resolution is None        # nothing verified or matched from a form
        assert processed.result.word_count == 0 and not processed.result.resolved_company


def test_protected_source_is_saved_as_a_policy_skip_not_an_exclusion(monkeypatch):
    from src import database
    from src.test_enrich_jobs_official_retry import create_supporting_tables
    monkeypatch.setattr(enrich_jobs, "resolve_official_job", Discovery())
    job = enrichment_job(FORM, job_fingerprint="fp", source_job_id="1", discovered_at=datetime.now(timezone.utc))
    with disposable_enrichment_database():
        create_supporting_tables()
        with database.get_connection() as connection:
            connection.execute(
                "INSERT INTO raw_jobs (record_key, job_fingerprint, source, source_job_id, title, company_name,"
                " apply_url, discovered_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [job[k] for k in ("record_key", "job_fingerprint", "source", "source_job_id", "title",
                                  "company_name", "apply_url", "discovered_at")])
        selected = enrich_jobs.load_jobs_to_enrich(5, 80, None, False, False)
        with protected_client(Site()) as client:
            summary = enrich_jobs.process_enrichment_batch(selected, client)
        with database.get_connection() as connection:
            row = connection.execute("SELECT status, attempt_count FROM job_enrichment_attempts").fetchone()
            stored_url = connection.execute("SELECT apply_url FROM raw_jobs").fetchone()[0]
        still_fresh = enrich_jobs.load_jobs_to_enrich(5, 80, None, False, False, never_attempted_only=True)
    # Existing policy-skip semantics (no conclusive employer result): nothing is
    # written, so no failed attempt, closure or exclusion; the job stays
    # first-attempt eligible and its application URL is kept for the user.
    assert row is None and stored_url == FORM
    assert [j["record_key"] for j in still_fresh] == ["p21"]
    assert summary.totals[POLICY_SKIPPED] == 1
    assert "access=protected_application_form" in "\n".join(summary.log_lines)


# -------------------------------------------------- P8 and P9 still work
def test_p8_linkedin_cooldown_still_works_alongside_the_guard():
    from src.enrichment.rate_limit_cooldown import RATE_LIMIT_DEFERRED
    linkedin = "https://www.linkedin.com/jobs/view/{}/"
    site = Site({linkedin.format(1): httpx.Response(429)})
    with create_http_client() as base:
        client = httpx.Client(transport=httpx.MockTransport(site), follow_redirects=True)
        client.event_hooks = base.event_hooks
        client.linkedin_cooldown = base.linkedin_cooldown
        with client:
            fetch_job_description(linkedin.format(1), client)
            skipped = fetch_job_description(linkedin.format(2), client)
            form = fetch_job_description(FORM, client)
    assert skipped.status == RATE_LIMIT_DEFERRED and form.status == POLICY_SKIPPED
    assert site.requests == [linkedin.format(1)]


def test_p9_aggregator_ownership_exclusion_still_works():
    assert careers.excluded_corporate_lead("https://talents.vaia.com/companies/x/y-1")
    assert not careers.excluded_corporate_lead("https://intellitech-llc.careerplug.com/")
    assert careers.OWNERSHIP_PROBE_SKIPPED == "ownership_probe_skipped_known_aggregator"


# ---------------------------------------------------------- review correction r2
# The protection kind is decided on the ORIGINAL URL and carried separately from
# the redacted destination, which drops the query (mode=apply / step=apply).
ICIMS_PUBLIC = "https://careers-acme.icims.com/jobs/1990/data-engineer/job"
ICIMS_FORM = ICIMS_PUBLIC + "?mode=apply&token=SECRET-TOKEN-123&email=person%40example.com"
STEP_FORM = "https://careers.acme.com/jobs/1990/data-engineer?step=apply&session=SECRET-SESSION"
SECRETS = ("SECRET-TOKEN-123", "SECRET-SESSION", "person", "mode=apply", "step=apply")


def no_secrets(*values):
    text = " ".join(str(value) for value in values)
    return not any(secret in text for secret in SECRETS)


def test_query_based_kind_is_carried_not_reconstructed():
    from src.enrichment.retrieval_policy import RetrievalPolicySkip, check_retrieval_url, classify_blocked_destination
    destination, kind = classify_blocked_destination(ICIMS_FORM)
    assert (destination, kind) == (ICIMS_PUBLIC, APPLICATION_FORM)
    # The redacted destination alone no longer carries the evidence: it must not be re-classified.
    assert classify_blocked_destination(destination) is None
    with pytest.raises(RetrievalPolicySkip) as raised:
        check_retrieval_url(STEP_FORM)
    assert raised.value.kind == APPLICATION_FORM and no_secrets(raised.value.destination, str(raised.value))


@pytest.mark.parametrize("start,pages", [
    (ICIMS_FORM, {}),                                                         # direct ?mode=apply
    (ICIMS_PUBLIC + "?in_iframe=1", {ICIMS_PUBLIC + "?in_iframe=1": redirect(ICIMS_FORM)}),   # redirect hop
    (STEP_FORM, {}),                                                          # direct ?step=apply
    ("https://careers.acme.com/jobs/1990", {"https://careers.acme.com/jobs/1990": redirect(STEP_FORM, 303)}),
])
def test_query_based_application_form_is_refused_with_form_diagnostics(start, pages):
    site = Site(pages)
    with protected_client(site) as client:
        result = fetch_job_description(start, client)
    assert all("apply" not in url for url in site.requests)                   # never requested
    assert result.status == POLICY_SKIPPED and result.access_signal == "policy_skipped:application_form"
    assert result.error_message.startswith("Automated retrieval not permitted (application form)")
    entry = retrieval_diagnostics.record({"record_key": "r2"}, stage="source", url=start, result=result,
                                         method="policy")
    assert entry["access"] == retrieval_diagnostics.PROTECTED_APPLICATION and entry["failure"] is None
    assert no_secrets(result.final_url, result.error_message, result.access_signal,
                      retrieval_diagnostics.format_line(entry))


def test_employer_chain_reports_query_based_form_redirects_as_application_forms():
    trace = []
    start = "https://careers.acme.com/jobs/1990"
    site = Site({start: redirect(ICIMS_FORM)})
    with httpx.Client(transport=httpx.MockTransport(site)) as client:
        assert careers.PublicPages(client, trace).get(start) is None
        assert careers.PublicPages(client, trace).get(STEP_FORM) is None
    assert site.requests == [start]
    reasons = [event for event in trace if "reason" in event]
    assert [event["reason"] for event in reasons] == ["protected_application_form_not_requested"] * 2
    assert no_secrets(*(event["url"] for event in reasons))


def test_actionability_reason_survives_query_based_redirects():
    from src.actionability import Settings, check_job
    from src.test_employer_careers import POST, trusted
    site = Site({POST: redirect(POST + "?mode=apply&token=SECRET-TOKEN-123")})
    with protected_client(site) as client:
        checked = check_job(trusted(), client, Settings())
    assert site.requests == [POST]
    assert checked.status == "UNKNOWN"
    assert checked.reason == "Automated retrieval not permitted: application form destination"
    assert checked.evidence.get("error_category") == "protected_application"
    assert no_secrets(checked.reason, json_dumps(checked.evidence))


def json_dumps(value):
    import json
    return json.dumps(value, default=str)


@pytest.mark.parametrize("apply_url,pages", [
    (ICIMS_FORM, {}),
    ("https://careers.acme.com/jobs/1990", {"https://careers.acme.com/jobs/1990": redirect(STEP_FORM)}),
])
def test_query_based_protected_source_adds_no_paid_search(monkeypatch, apply_url, pages):
    discovery = Discovery()
    monkeypatch.setattr(enrich_jobs, "resolve_official_job", discovery)
    site = Site(pages)
    job = enrichment_job(apply_url)
    with disposable_enrichment_database(), protected_client(site) as client:
        processed = enrich_jobs.process_enrichment_job(job, client)
    assert all("apply" not in url for url in site.requests)
    assert sum(resolver.SEARCH_STAGE in s for s in discovery.stages) == 0
    assert any(resolver.DIRECT_STAGE in s for s in discovery.stages)
    assert job.get("search_skipped_reason") == "protected_application_destination"
    assert processed.stored_status == POLICY_SKIPPED and processed.updated is False
    # Employer/ATS discovery may have run (here: nothing found); nothing is verified or matched.
    assert processed.official_resolution is None or processed.official_resolution.status not in {
        resolver.OFFICIAL_FOUND_VERIFIED, resolver.OFFICIAL_MATCHED_UNVERIFIED}
    log = "\n".join(retrieval_diagnostics.format_line(e) for e in job["retrieval_diagnostics"])
    assert "access=protected_application_form" in log and no_secrets(log)


def test_query_based_manual_link_is_unchanged_and_public_urls_still_retrieved():
    from src.ui.job_links import select_job_open_target
    target = select_job_open_target({"source": "icims", "apply_url": ICIMS_FORM, "official_job_url": None,
                                     "official_url_status": None, "title": "Data Engineer", "company_name": "Acme"})
    assert target.url == ICIMS_FORM          # the user's link is kept exactly as stored
    site = Site()
    with protected_client(site) as client:
        for url in (ICIMS_PUBLIC + "?in_iframe=1", ICIMS_PUBLIC, "https://careers.acme.com/jobs/1990?step=2",
                    "https://careers.acme.com/jobs/1990?mode=job"):
            assert fetch_job_description(url, client).http_status == 200
    assert len(site.requests) == 4
