"""Focused offline checks for the consolidated daily run view."""
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from src import actionability, database, enrich_jobs, workflow_diagnostics as diag, workflow_observability as obs
from src.enrichment import employer_careers, official_job_resolver as resolver
from src.enrichment.job_description import JobDescriptionResult
from src.enrichment.public_search import SearchRequestBudget, reserve_search_request
from src.ingestion_observer import Route
from src.test_daily_workflow_service import disposable_enrichment_database
from src.test_enrich_jobs_official_retry import job_posting_html
from src.test_enrichment_retrieval_policy import _admit_test_employer_ownership, _employer_attested, _queue, _seed
from src.ui.job_visibility import classify_job_review_bucket
from src.verified_posting_identity import verified_posting_key_from_url
from src.workflow_diagnostics import clean_detail, emit_employer_trace, ingestion_metrics, public_url


SOURCE = dict(source_id="linkedin", mailbox_folder="jobs/LinkedIn")
GREENHOUSE = "https://boards.greenhouse.io/example/jobs/7809974003"
SECOND = "https://boards.greenhouse.io/example/jobs/456"
WORKDAY = "https://fixture.wd1.myworkdayjobs.com/External/job/US/Data-Engineer_R26_0612"
PRIVATE = "synthetic-secret-payload"
NOW = datetime(2026, 12, 12, 19, tzinfo=timezone.utc)


@pytest.fixture
def recording(tmp_path, monkeypatch):
    monkeypatch.setenv("JOB_OBSERVABILITY_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "1")
    return obs.Workflow("daily")


def add_mail_routes(run):
    message = dict(email_message_id="<same@fixture.invalid>", mailbox_account="user@fixture.invalid")
    for index in (1, 2):
        route = Route(run, dict(SOURCE, mailbox_folder=f"folder-{index}"), True)
        route.metric(fetched=1)
        route.prepare([message])
        route.begin(message)
        route.message("started", dispatched=1)
        route.message("positive", positive=1, returned=1)
        route.row("committed" if index == 1 else "existing", "synthetic-record")
        route.message("completed", marker_completed=1)
        route.finish("completed")
    empty = Route(run, dict(source_id="indeed", mailbox_folder="jobs/Indeed"), True)
    empty.metric(matches=0)
    empty.finish("empty_search")


def test_rollup_counts_distinct_deliveries_and_actual_writes(recording):
    with obs.bind(recording):
        obs.configured_ingestion_sources([SOURCE, {"source_id": "indeed"}, {"source_id": "glassdoor"}])
    add_mail_routes(recording)
    metrics = ingestion_metrics(recording)
    overall = metrics["overall"]
    assert overall == metrics["sources"]["linkedin"]
    assert {field: overall[field] for field in ("retrieved", "parser_dispatched", "parser_positive",
                                                "records_extracted", "new_records", "existing_records",
                                                "markers_completed", "zero_output")} == {
        "retrieved": 1, "parser_dispatched": 1, "parser_positive": 1, "records_extracted": 1,
        "new_records": 1, "existing_records": 1, "markers_completed": 2, "zero_output": 0,
    }
    assert set(metrics["sources"]["indeed"].values()) == {0}
    assert set(metrics["sources"]["glassdoor"].values()) == {None}
    assert metrics["coverage"] == {"overall": "complete", "glassdoor": "not_attempted",
                                   "indeed": "complete", "linkedin": "complete"}


def test_incomplete_retained_deliveries_do_not_supply_totals(recording):
    route = Route(recording, SOURCE, True)
    route.metric(fetched=2, selected=2)
    route.begin({})
    route.message("started", dispatched=1)
    route.message("positive", positive=1, returned=1)
    route.row("committed", "synthetic-record")
    route.message("completed", marker_completed=1)
    route.finish("completed")

    metrics = ingestion_metrics(recording)
    totals = metrics["overall"]
    assert all(totals[key] is None for key in ("retrieved", *diag.INGESTION_MESSAGES))
    assert metrics["coverage"]["overall"] == "partial"
    assert totals["new_records"] == totals["markers_completed"] == 1
    assert totals["db_write_failures"] == 0


@pytest.mark.parametrize("missing_fetch", [False, True])
def test_partial_route_distinguishes_completed_parser_error_from_missing_delivery(recording, missing_fetch):
    route = Route(recording, SOURCE, True)
    route.metric(fetched=1, selected=2 if missing_fetch else 1)
    if missing_fetch:
        route.metric(fetch_failures=1)
    route.begin({})
    route.message("started", dispatched=1)
    if missing_fetch:
        route.message("positive", positive=1, returned=1)
        route.row("committed", "synthetic-record")
        route.message("completed", marker_completed=1)
    else:
        route.message("parser_exception", parser_exceptions=1)
    route.finish("partial")

    metrics = ingestion_metrics(recording)
    totals = metrics["overall"]
    if missing_fetch:
        assert metrics["coverage"]["overall"] == "partial"
        assert all(value is None for value in totals.values())
        assert metrics["observed_operations"]["overall"] == {"new_records": 1, "markers_completed": 1}
    else:
        assert metrics["coverage"]["overall"] == "complete"
        assert totals["retrieved"] == totals["parser_dispatched"] == totals["parser_exceptions"] == 1
        assert totals["parser_positive"] == totals["new_records"] == 0


def test_disabled_route_records_zero_without_obscuring_other_route(recording):
    disabled = Route(recording, dict(source_id="indeed", mailbox_folder="jobs/Indeed", enabled=False), True)
    disabled.finish("disabled")
    route = Route(recording, SOURCE, True)
    route.metric(fetched=1)
    route.begin({})
    route.message("marker_hit", marker_hits=1)
    route.finish("completed")

    metrics = ingestion_metrics(recording)
    assert metrics["sources"]["indeed"] == dict.fromkeys(diag.INGESTION_METRICS, 0)
    assert metrics["coverage"]["indeed"] == "disabled"
    assert metrics["overall"]["retrieved"] == metrics["overall"]["previously_processed"] == 1


def test_missing_cross_route_proof_does_not_guess_a_distinct_count(recording):
    for index in (1, 2):
        route = Route(recording, dict(SOURCE, mailbox_folder=f"folder-{index}"), True)
        route.metric(fetched=1)
        route.begin({})
        route.message("started", dispatched=1)
        route.message("zero_output", zero_output=1)
        route.finish("completed")
    row = ingestion_metrics(recording)["overall"]
    assert row["retrieved"] is None and row["parser_dispatched"] is None
    assert row["new_records"] == 0


def fetched(url, *, title="Data Engineer", company="Example Co", status="enriched", canonical=None):
    return JobDescriptionResult(
        requested_url=url, final_url=url, status=status, http_status=200 if status == "enriched" else None,
        extraction_method="fixture", description="synthetic job requirements " * 100 if title else "",
        word_count=300 if title else 0, error_message=None, resolved_title=title, resolved_company=company,
        resolved_location="Remote" if title else None, resolved_location_source="jobposting_json_ld",
        resolved_job_id=url.split("/")[-1] if title else None, resolved_job_id_source="jobposting_json_ld",
        resolved_title_source="jobposting_json_ld", resolved_company_source="jobposting_json_ld",
        canonical_url=canonical,
    )


def evaluate_candidates(monkeypatch, run, pages, *, original=None):
    job = {"source": "linkedin", "record_key": "synthetic-record", "title": "Data Engineer",
           "company_name": "Example Co", "location": "Remote", "original_requisition_id": original}
    fetch = Mock(side_effect=lambda candidate, client: pages[candidate.url])
    monkeypatch.setattr(resolver, "fetch_candidate_description", fetch)
    with obs.bind(run), httpx.Client(transport=httpx.MockTransport(lambda _: pytest.fail("unexpected HTTP"))) as client:
        result = resolver.resolve_from_candidates(job, client, [
            resolver.OfficialJobCandidate(url, "", "search") for url in pages
        ], "search")
    return (result.status, result.official_job_url, result.official_url_validation_reason,
            [call.args[0].url for call in fetch.call_args_list])


def test_candidates_record_actual_validations_and_ranking_without_changing_selection(recording, monkeypatch):
    pages = {GREENHOUSE: fetched(GREENHOUSE), SECOND: fetched(SECOND)}
    expected = evaluate_candidates(monkeypatch, None, pages)
    assert evaluate_candidates(monkeypatch, recording, pages) == expected
    assert expected[0] == resolver.OFFICIAL_AMBIGUOUS
    # P7: neither tied candidate is official-eligible (asserted below), so the
    # reason must not call them verified official candidates.
    assert expected[2].startswith("multiple matched postings were too close to choose safely")
    assert "verified official" not in expected[2]
    details = [event["detail"] for event in recording.diagnostics]
    candidate = next(row for row in details if row["kind"] == "Candidate")
    assert candidate["exact_id"] == "not evaluated"
    assert candidate["posting_integrity"] == candidate["match_to_original"] == "passed"
    assert candidate["employer_ownership"] == "unavailable"
    ranks = [row for row in details if row["kind"] == "Ranking"]
    assert [row["rank"] for row in ranks] == [1, 2]
    assert ranks[0]["posting_key"] and ranks[0]["word_count"] == 300
    assert all(row["official_eligible"] is False for row in ranks)
    resolution = next(row for row in details if row["kind"] == "Resolution")
    assert "passed posting identity checks" in resolution["reason"]
    assert "verified official candidates" not in resolution["reason"]
    selection = next(row for row in details if row["kind"] == "Selection")
    assert selection["outcome"] == "AMBIGUOUS"
    assert selection["confidence_difference"] == 0
    assert selection["ambiguity_threshold"] == resolver.AMBIGUOUS_CONFIDENCE_MARGIN


@pytest.mark.parametrize(
    "page,stage,integrity,match",
    [
        (fetched(GREENHOUSE, title=None, company=None, status="fetch_error"),
         "fetch_candidate_description", "unavailable", "unavailable"),
        (fetched(GREENHOUSE, canonical=SECOND), "posting_urls_equivalent", "failed", "not evaluated"),
        (fetched(GREENHOUSE, title="Pharmacist"), "validate_job_identity", "passed", "failed"),
    ],
)
def test_candidate_rejection_stage_is_the_executed_check(recording, monkeypatch, page, stage, integrity, match):
    evaluate_candidates(monkeypatch, recording, {GREENHOUSE: page})
    candidate = next(event["detail"] for event in recording.diagnostics if event["detail"]["kind"] == "Candidate")
    assert (candidate["stage"], candidate["posting_integrity"], candidate["match_to_original"]) == (stage, integrity, match)
    assert candidate["employer_ownership"] == ("unavailable" if stage == "fetch_candidate_description" else "not evaluated")
    assert candidate["accepted"] is False


@pytest.mark.parametrize("helper", [
    "_candidate_diagnostic", "match_details", "_record_ranking", "_record_resolution", "clean_detail", "emit",
])
def test_faulty_candidate_diagnostics_preserve_selection_and_fetches(recording, monkeypatch, helper):
    pages = {GREENHOUSE: fetched(GREENHOUSE), SECOND: fetched(SECOND)}
    expected = evaluate_candidates(monkeypatch, None, pages)
    failure = Mock(side_effect=RuntimeError("synthetic diagnostic fault"))
    target = resolver if helper.startswith("_") else diag
    monkeypatch.setattr(target, helper, failure)

    assert evaluate_candidates(monkeypatch, recording, pages) == expected
    assert failure.called
    assert recording.health == "degraded"


@pytest.mark.parametrize("url, adapter", [
    ("https://example.breezy.hr/p/123456abcdef", "breezy"),
    ("https://example.pinpointhq.com/postings/00000000-1111-2222-3333-444444444444", "hosted_tenants"),
])
def test_faulty_ownership_diagnostic_does_not_change_existing_ownership_check(recording, monkeypatch, url, adapter):
    from importlib import import_module

    proof = _employer_attested(url).employer_provenance
    lookup = Mock(return_value=proof)
    monkeypatch.setattr(import_module(f"src.enrichment.ats.{adapter}"), "employer_provenance", lookup)
    page = fetched(url)
    if adapter == "breezy":
        page = replace(page, resolved_job_id_source="breezy_embedded_position")
    pages = {url: page}
    expected = evaluate_candidates(monkeypatch, None, pages)
    assert expected[0] == resolver.OFFICIAL_FOUND_VERIFIED
    failure = Mock(side_effect=RuntimeError("synthetic ownership fault"))
    monkeypatch.setattr(diag, "emit_ownership_attempt", failure)

    assert evaluate_candidates(monkeypatch, recording, pages) == expected
    assert lookup.call_count == 2 and failure.call_count == 1
    assert recording.health == "degraded"


def test_candidate_public_identifiers_and_privacy():
    result = clean_detail({
        "url": GREENHOUSE + "?gh_jid=7809974003&token=" + PRIVATE,
        "final_url": WORKDAY + "?tracking_id=" + PRIVATE,
        "posting_id": "R26_0612",
        "posting_key": "greenhouse:7809974003",
        "resolved_company": "Example Co contact_id=" + PRIVATE,
        "resolved_title": "Engineer user@fixture.invalid",
        "reason": "Authorization: Bearer " + PRIVATE,
    })
    assert "7809974003" in result["url"] and "R26_0612" in result["final_url"]
    assert result["posting_id"] == "R26_0612" and result["posting_key"] == "greenhouse:7809974003"
    assert PRIVATE not in str(result) and "fixture.invalid" not in str(result)
    assert "opaque" not in public_url("https://user:password@fixture.example/redirect/opaque123?token=x")


@pytest.mark.parametrize("diagnostic_fault", [None, "match_details", "emit_employer_trace"])
def test_persisted_enrichment_ownership_retries_and_search_budget_match(recording, monkeypatch, diagnostic_fault):
    ats_url = "https://boards.greenhouse.io/example/jobs/123"
    monkeypatch.setattr(resolver, "discover_ats_candidates", lambda *a, **kw: [])
    def discover(job, client, **kwargs):
        reserve_search_request(client, "serper")
        job.setdefault("employer_discovery_trace", []).extend([
            dict(url="https://example.com/", method="GET", http_status=200),
            dict(url="https://example.com/", reason="corporate_brand_confirmed", corporate_basis="A_jsonld"),
            dict(url="https://example.com/careers", reason="published_careers_link_found"),
            dict(reason="registry_ownership_reused", scopes=["synthetic-board"]),
        ])
        return [_employer_attested(ats_url, job["title"])]
    monkeypatch.setattr(employer_careers, "discover_employer_candidates", discover)

    def scenario(run):
        job = dict(_queue()[0], title="Data Engineer", company_name="Example Co", location="Remote",
                   source="linkedin", apply_url="https://linkedin.com/jobs/view/123", needs_official_resolution=True)
        handler = Mock(return_value=httpx.Response(
            200, headers={"content-type": "text/html"}, text=job_posting_html(),
        ))
        with disposable_enrichment_database(), httpx.Client(transport=httpx.MockTransport(handler)) as client:
            _seed([job])
            _admit_test_employer_ownership(ats_url)
            client.search_request_budget = SearchRequestBudget(2)
            console = []
            with obs.bind(run):
                summary = enrich_jobs.process_enrichment_batch([job], client, emit=console.append)
            assert tuple(console) == summary.log_lines
            assert any("Employer chain diagnostic" in line for line in console)
            with database.get_connection() as connection:
                persisted = connection.execute(
                    "SELECT status, official_job_url, official_url_status, verified_posting_key_trust, attempt_count "
                    "FROM job_enrichment_attempts"
                ).fetchall()
                description = connection.execute("SELECT description FROM raw_jobs").fetchall()
            retry = [row["record_key"] for row in enrich_jobs.load_jobs_to_enrich(
                limit=5, minimum_words=80, source=None, retry_failed=True, force=False, retry_official_search=True)]
            return (summary.descriptions_updated, persisted, description, retry,
                    client.search_request_budget.attempted, [str(call.args[0].url) for call in handler.call_args_list])
    expected = scenario(None)
    if diagnostic_fault:
        failure = Mock(side_effect=RuntimeError("synthetic persistence diagnostics fault"))
        monkeypatch.setattr(diag, diagnostic_fault, failure)
    actual = scenario(recording)
    assert actual == expected and actual[0] == 1 and actual[4:] == (1, [ats_url])
    assert actual[1][0][2] == "FOUND_VERIFIED"
    if diagnostic_fault:
        assert failure.called and recording.health == "degraded"
        return
    assert len(recording.recovery_identities) == 1
    assert {row["detail"].get("reason") for row in recording.diagnostics
            if row["detail"].get("outcome") == "passed"} >= {
        "corporate_brand_confirmed", "published_careers_link_found", "registry_ownership_reused",
    }


def scored_rows():
    config = actionability.settings()
    key = verified_posting_key_from_url(GREENHOUSE)
    basic = dict(title="Data Engineer", has_current_complete_ai_assessment=True, recommendation="apply",
                 ai_score=91, confidence="high", application_status="new")
    return [
        dict(basic, record_key="active", official_job_url=GREENHOUSE, official_url_status="FOUND_VERIFIED",
             verified_posting_key=key, verified_posting_key_source="official_found_verified", verified_posting_key_trust="trusted",
             actionability_status="ACTIVE", actionability_checked_at=NOW.isoformat(), actionability_official_url=GREENHOUSE,
             actionability_posting_key=key, actionability_candidate_context=config.context),
        dict(basic, record_key="unconfirmed"),
        dict(basic, record_key="previous", ai_score=20, recommendation="skip"),
    ], (config, NOW)


@pytest.mark.parametrize("cohort_fault", [False, True])
def test_scoring_provider_calls_saved_verdicts_and_review_buckets_are_invariant(recording, monkeypatch, cohort_fault):
    from src.score_jobs_ai import initialize_ai_tables
    from src.test_scoring_queue_guards import mocked_backlog
    from src.test_recommendation_repository import with_temp_review_database

    def scenario(run):
        with_temp_result = []
        def execute():
            initialize_ai_tables()
            rows, evaluation = scored_rows()
            jobs = rows[:2]
            matcher = Mock(side_effect=[
                SimpleNamespace(overall_score=91, recommendation="apply",
                                analysis=SimpleNamespace(confidence="high")) for _ in jobs
            ])
            with obs.bind(run):
                summary, log, mocks = mocked_backlog(jobs, gemini=matcher)
            with_temp_result.append((
                summary.scores_saved, summary.saved_record_keys, summary.jobs_failed,
                [call.kwargs["job"]["record_key"] for call in matcher.call_args_list],
                [call.kwargs["match"].recommendation for call in mocks["save_job_score"].call_args_list],
                [classify_job_review_bucket(row, *evaluation) for row in jobs],
            ))
        with_temp_review_database(execute)
        return with_temp_result[0]
    result = scenario(recording)
    assert result == scenario(None)
    assert result == (2, ("active", "unconfirmed"), 0, ["active", "unconfirmed"],
                      ["apply", "apply"], ["recommended", "needs_review"])
    assert sum(event["metrics"].get("apply", 0) for event in recording.stages
               if event["event"] == "stage_counts") == 2
    if cohort_fault:
        failure = Mock(side_effect=RuntimeError("synthetic cohort diagnostics fault"))
        monkeypatch.setattr(diag, "observe_cohort", failure)
        recording.finish()
        assert recording.health == "degraded" and failure.called


def test_consolidated_artifact_covers_daily_stages_and_uses_only_new_scores(recording, monkeypatch):
    add_mail_routes(recording)
    evaluate_candidates(monkeypatch, recording, {GREENHOUSE:fetched(GREENHOUSE), SECOND:fetched(SECOND)})
    rows, evaluation = scored_rows()
    assert [classify_job_review_bucket(row, *evaluation) for row in rows] == ["recommended", "needs_review", "low_fit"]
    recording.scored_keys = {"active", "unconfirmed"}
    recording.projection = {"status":"unavailable"}  # no application database reads in this report test
    with obs.bind(recording):
        obs.configured_ingestion_sources([SOURCE, {"source_id":"indeed"}])
        emit_employer_trace({"source":"linkedin","record_key":"synthetic-record"},
             {"url":"https://example.com/careers","reason":"published_careers_link_found"})
        recording.event("stage_finished", stage="ingestion", outcome="completed", metrics={})
        recording.event("stage_finished", stage="enrichment", outcome="completed", metrics={"jobs_processed":2,
            "blocked":1,"search_requests":1,"search_request_limit":25,"search_serper":1,"search_tavily":0})
        recording.event("stage_started", stage="enrichment_batch")
        recording.event("stage_counts", stage="enrichment_batch", metrics={"attempts":2})
        recording.event("source_outcome", stage="enrichment_batch", source="linkedin",
                        metrics={"newly_recovered_complete":1,"newly_verified":0,"newly_matched":1})
        recording.event("stage_finished", stage="enrichment_batch", outcome="completed", metrics={})
        recording.event("stage_finished", stage="screening", outcome="completed", metrics={"attempts":2,"screened":2})
        recording.event("stage_counts", stage="scoring", metrics={"apply":2})
        recording.event("stage_finished", stage="scoring", outcome="completed", metrics={"scores_saved":2,"jobs_failed":0})
        recording.event("stage_counts", stage="backlog", metrics={"remaining_eligible":3,"fresh_relevant":3,
                                                                 "fresh_attempted":2,"fresh_scored":2})
        recording.event("stage_finished", stage="backlog", outcome="completed", metrics={})
    recording.finish(jobs=rows, evaluation=evaluation)
    # J-07: the report goes into 14-finish, without the candidate lines its steps' files already hold.
    assert not (recording.directory / "workflow.log").exists()
    from src import run_journal
    # The report's own lines; lines about a job (with its record key and links) are allowed in step files.
    published = "\n".join(line.text for line in map(run_journal.parse, run_journal.read_lines(
        recording.directory, "14-finish")) if not line.record_key)
    assert all(section in published for section in ("Email ingestion", "Enrichment", "AI screening", "Final workflow report"))
    assert "recording_health=available / recording_evidence=complete" in published
    assert "fixture.invalid" not in published and "synthetic-record" not in published
    content = recording.consolidated_log
    assert all(section in content for section in ("Email ingestion", "Enrichment", "Candidate identity", "AI screening", "Final workflow report"))
    assert "recording_health=available | recording_evidence=complete" in content
    assert recording.consolidated_publication == "published"
    assert "ai_apply=2" in content and "actionable_recommended=1" in content and "low_fit=0" in content
    assert "cohort_verified=1" in content and "cohort_unverified=1" in content and "remaining_eligible=3" in content
    assert "description_recovery_rate=50.0%" in content and "unique_recovered_postings=unavailable" in content
    assert "fixture.invalid" not in content and "synthetic-record" not in content
    assert obs.read_prefix(recording.directory / "events.jsonl")[1] == "complete"
    assert all((recording.directory / name).exists() for name in ("summary.json","routes.csv","recording.json"))
    if sample := os.getenv("P1B_SYNTHETIC_SAMPLE"):
        Path(sample).write_text(content)


@pytest.mark.parametrize("stage", ["ingestion", "enrichment_batch", "scoring"])
def test_degraded_workflow_labels_recorded_values_as_observed(recording, monkeypatch, stage):
    recording.projection = {"status": "unavailable"}
    if stage == "ingestion":
        route = Route(recording, SOURCE, True)
        route.metric(fetched=2)
        route.begin({})
        route.row("committed", "synthetic-record")
    elif stage == "enrichment_batch":
        recording.event("stage_counts", stage=stage, metrics={"attempts": 1})
        recording.event("source_outcome", stage=stage, source="linkedin",
                        metrics={"newly_recovered_complete": 1})
    else:
        recording.event("stage_counts", stage=stage, metrics={"scores_saved": 1, "apply": 1})
    with monkeypatch.context() as patch:
        patch.setattr(obs, "_payload_is_valid", lambda *_: False)
        recording.event("stage_finished", stage=stage, outcome="completed", metrics={})
    assert recording.health == "degraded"
    recording.finish()

    content = recording.consolidated_log
    assert "recording_health=degraded | recording_evidence=observed_prefix" in content
    assert recording.consolidated_publication == "published"
    assert "newly_complete=unavailable | description_recovery_rate=unavailable" in content
    assert "successfully_scored=unavailable" in content and "ai_apply=unavailable" in content
    if stage == "ingestion":
        assert "Overall | retrieved=unavailable" in content
        assert "Observed route counters | source=linkedin | outcome=started | fetched=2" in content
        assert "Observed ingestion operations (overall) | new_records=1" in content
    elif stage == "enrichment_batch":
        assert "Observed stage counters (enrichment_batch) | attempts=1" in content
        assert "Observed source outcomes (linkedin) | newly_recovered_complete=1" in content
    else:
        assert "Observed stage counters (scoring) | scores_saved=1 | apply=1" in content
    assert obs.read_prefix(recording.directory / "events.jsonl")[1] == "unfinished"


def test_healthy_recording_of_interrupted_stage_has_only_observed_counts(recording):
    recording.event("stage_started", stage="scoring")
    recording.event("stage_counts", stage="scoring", metrics={"scores_saved": 1})
    recording.event("stage_finished", stage="scoring", outcome="interrupted", metrics={})
    recording.finish()
    content = recording.consolidated_log
    assert "recording_health=available | recording_evidence=complete" in content
    assert "successfully_scored=unavailable" in content
    assert "Observed stage counters (scoring) | scores_saved=1" in content


@pytest.mark.parametrize("fault", ["render", "write"])
def test_consolidated_publication_failure_preserves_existing_receipt(recording, monkeypatch, fault):
    from src import run_journal
    write = run_journal._Stream.write

    def fail_write(stream, data):
        if stream.stem == "14-finish" and b"final report" in data:
            assert recording.consolidated_log is None
            raise OSError("synthetic consolidated publication failure")
        write(stream, data)

    if fault == "render":
        monkeypatch.setattr(diag, "consolidated_log", Mock(side_effect=ValueError("synthetic rendering failure")))
    else:
        monkeypatch.setattr(run_journal._Stream, "write", fail_write)

    status = recording.finish()
    assert "Workflow recording available." in status
    assert recording.consolidated_log is None and not (recording.directory / "workflow.log").exists()
    assert recording.consolidated_publication == "failed"
    assert obs.read_prefix(recording.directory / "events.jsonl")[1] == "complete"
    assert recording.finish() == status and recording.consolidated_publication == "failed"


def test_consolidated_publication_unavailable_when_recorder_disabled(monkeypatch):
    monkeypatch.setenv("JOB_OBSERVABILITY_ENABLED", "0")
    daily = obs.Workflow("daily")
    caption = daily.finish()
    assert caption == "Workflow recording disabled."
    assert daily.consolidated_publication == "unavailable"
    assert daily.consolidated_log is None


def test_p2_last_published_daily_log_survives_streamlit_reruns():
    import ast
    from src.ui import run_logs

    tree = ast.parse(Path("streamlit_app.py").read_text())
    record = next(node for node in tree.body
                  if isinstance(node, ast.FunctionDef) and node.name == "show_workflow_recording")
    jobs_tab = next(node for node in tree.body if isinstance(node, ast.With) and
                    any(ast.unparse(item.context_expr) == "jobs_tab" for item in node.items))
    render = [node for node in jobs_tab.body if isinstance(node, ast.Expr)
              and ast.unparse(node).startswith("run_logs.show_log(st, 'workflow'")]
    ui = SimpleNamespace(session_state={}, warning=Mock(), caption=Mock())
    renderer = Mock()
    record_code = compile(ast.Module(body=[record], type_ignores=[]), "streamlit_app.py", "exec")
    render_code = compile(ast.Module(body=render, type_ignores=[]), "streamlit_app.py", "exec")

    def rerun(workflow):
        scope = {"st": ui, "observed_workflow": workflow,
                 "run_logs": SimpleNamespace(show_log=renderer, run_file_name=run_logs.run_file_name,
                                             NAMES=run_logs.NAMES, show_run_results=Mock(),
                                             has_zip=run_logs.has_zip), "latest_run_shown": True}
        exec(record_code, scope)
        scope["show_workflow_recording"]()
        exec(render_code, scope)

    lines = ("Daily workflow | run_id=retained | started_utc=2026-12-13T03:33:31+00:00", "Daily results")
    daily = SimpleNamespace(id="retained", log_problems={}, kind="daily", health="available", consolidated_publication="published",
                            consolidated_log="\n".join(lines), finish=Mock(return_value="saved"))
    rerun(daily)
    rerun(None)  # Filter-only rerun
    rerun(SimpleNamespace(log_problems={}, kind="scoring", health="available", consolidated_publication="not_applicable",
                          consolidated_log=None, finish=Mock(return_value="scoring saved")))
    rerun(SimpleNamespace(log_problems={}, problem="disk full", kind="daily", health="available", consolidated_publication="failed",
                          consolidated_log=None, finish=Mock(return_value="daily report unavailable")))
    assert renderer.call_count == 4
    assert all(call.args == (ui, "workflow", lines) for call in renderer.call_args_list)
    assert all(call.kwargs["file_name"] == "workflow-retained.log" for call in renderer.call_args_list)
    ui.warning.assert_called_once()
