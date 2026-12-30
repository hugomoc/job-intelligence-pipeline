"""A copyable workflow view over the existing workflow event stream."""

from collections import Counter, defaultdict
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from src.enrichment.retrieval_diagnostics import sanitize_url


# Preserve short, explicit posting identifiers. Do not print arbitrary
# tracking paths or accept opaque token strings as public identifiers.
REQ = re.compile(r"(?:R|JR|REQ|JOB)[-_]?[0-9]+(?:[-_][0-9]+)*", re.I)
NUMBER = re.compile(r"[0-9]{1,18}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
PUBLIC_IDS = {"id", "jobid", "job_id", "reqid", "req_id", "requisitionid", "postingid",
              "posting_id", "gh_jid", "jid"}
ATS_HOSTS = ("greenhouse.io", "myworkdayjobs.com", "workdayjobs.com", "lever.co", "ashbyhq.com",
             "breezy.hr", "icims.com", "jazz.co", "applytojob.com", "pinpointhq.com", "smartrecruiters.com",
             "rippling.com", "workable.com")
PUBLIC_SECTIONS = {"jobs", "job", "careers", "career", "about", "apply", "km", "ekm", "ls", "click",
                   "cgw", "tp-jobstop", "account", "login", "profile", "unsubscribe", "profile-settings"}

TEXT_FIELDS = frozenset("""kind stage reason basis root_source platform route discovery fetch_status
    posting_integrity match_to_original employer_ownership canonical exact_id title_check company_check
    location_check occupation_check resolved_title resolved_company resolved_location id_source
    posting_key comparison outcome method""".split())
URL_FIELDS = frozenset({"url", "final_url", "corporate_root", "corporate_url", "careers_url"})
ID_FIELDS = frozenset({"posting_id", "original_id"})
NUMBER_FIELDS = frozenset({"rank", "confidence", "confidence_difference", "ambiguity_threshold",
                           "word_count", "http_status", "title_similarity", "company_similarity",
                           "candidates_found", "registry_scopes",
                           "rate_limit_responses", "requests_not_sent", "jobs_deferred", "guesses_skipped"})
BOOL_FIELDS = frozenset({"official_eligible", "accepted"})
DIAGNOSTIC_FIELDS = TEXT_FIELDS | URL_FIELDS | ID_FIELDS | NUMBER_FIELDS | BOOL_FIELDS


def safe_public_id(value):
    value = str(value or "")
    return value if NUMBER.fullmatch(value) or REQ.fullmatch(value) or UUID.fullmatch(value) else None


def public_url(value):
    safe = sanitize_url(value)
    if not safe or safe == "<malformed>":
        return safe
    parts = urlsplit(safe)
    host = parts.hostname or ""
    if not re.fullmatch(r"[a-z0-9.-]{1,253}", host):
        return "<malformed>"
    ats = any(host == domain or host.endswith("." + domain) for domain in ATS_HOSTS)
    segments = parts.path.split("/")
    path = []
    for segment in segments:
        if segment.casefold() in PUBLIC_SECTIONS:
            path.append(segment.casefold())
        elif (match := re.search(r"(?:^|_)((?:R|JR|REQ|JOB)[-_]?[0-9]+(?:[-_][0-9]+)*)$", segment, re.I)):
            path.append(match[1])
        elif ats and safe_public_id(segment):
            path.append(segment)
    query = urlencode([(key, val) for key, val in parse_qsl(parts.query)
                       if ats and key.casefold() in PUBLIC_IDS and safe_public_id(val)])
    return f"https://{host}" + ("/" + "/".join(path) if path else "") + ("?" + query if query else "")


def public_text(value):
    from src.enrich_jobs import safe_enrichment_log_message
    if value is None:
        return None
    value = safe_enrichment_log_message(value)
    value = re.sub(r"(?i)\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b", "[email omitted]", value)
    value = re.sub(r"(?i)\b(?:auth[-_]?token|contact[-_]?id|tracking[-_]?id|session[-_]?id|"
                   r"signature|credential|sig)\s*[:=]\s*[^\s,;]+", "[credential omitted]", value)
    value = re.sub(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b", "[credential omitted]", value)
    return re.sub(r"\b[A-Za-z0-9_-]{32,}\b", "[opaque value omitted]", value)[:240].rstrip()


def posting_key_label(value):
    if not value:
        return None
    category, separator, identifier = str(value).partition(":")
    if not separator:
        return None
    if identifier.startswith(("https://", "http://")):
        return public_url(identifier)
    if re.fullmatch(r"[a-z0-9_-]{1,40}", category) and (visible := safe_public_id(identifier.rsplit(":", 1)[-1])):
        return f"{category}:{visible}"
    return None


def clean_detail(detail):
    output = {}
    for key, value in detail.items():
        if key in URL_FIELDS:
            output[key] = public_url(value)
        elif key in ID_FIELDS:
            output[key] = safe_public_id(value)
        elif key == "posting_key":
            output[key] = posting_key_label(value)
        elif key in TEXT_FIELDS:
            output[key] = public_text(value)
        elif key in NUMBER_FIELDS and (value is None or type(value) in (int, float)):
            output[key] = value
        elif key in BOOL_FIELDS and (value is None or type(value) is bool):
            output[key] = value
    return output


def detail_valid(detail):
    import math
    if type(detail) is not dict or not detail.keys() <= DIAGNOSTIC_FIELDS:
        return False
    for key, value in detail.items():
        if value is None:
            continue
        if key in NUMBER_FIELDS:
            if type(value) not in (int, float) or not math.isfinite(value) or abs(value) >= 2**63:
                return False
        elif key in BOOL_FIELDS:
            if type(value) is not bool:
                return False
        elif not isinstance(value, str) or len(value) > 512:
            return False
        elif key in ID_FIELDS and safe_public_id(value) != value:
            return False
        elif key in URL_FIELDS and value != "<malformed>" and public_url(value) != value:
            return False
        elif key not in URL_FIELDS | ID_FIELDS | {"posting_key"} and public_text(value) != value:
            return False
        elif key == "posting_key" and not (
            (value.startswith("https://") and public_url(value) == value)
            or (":" in value and posting_key_label(value) == value)
        ):
            return False
    return True


def emit(job, **detail):
    from src.workflow_observability import CURRENT, observe
    from src import run_journal_steps
    run_journal_steps.diagnostic(job, detail)      # the readable step files (J-07), reporting only
    run = CURRENT.get()
    if run is not None and run.health == "available":
        def record():
            from src.workflow_observability import SOURCES
            source = job.get("source")
            run.event("diagnostic", source=source if source in SOURCES else "other",
                      record=run.token("record", job.get("record_key") or ""),
                      detail=clean_detail(detail))
        observe(record)


def match_details(validation):
    """Read existing comparison results without re-running the validator."""
    title = validation.title_similarity
    company = validation.company_similarity
    location = validation.location_compatibility
    reason = validation.reason
    return {
        "reason": reason,
        "match_to_original": ("passed" if validation.accepted else "unavailable"
                              if title is None and company is None and location == "unknown" else "failed"),
        "confidence": validation.confidence, "title_similarity": title, "company_similarity": company,
        "title_check": "unavailable" if title is None else "failed" if "title mismatch" in reason else "passed",
        "company_check": "unavailable" if company is None else "failed" if "company mismatch" in reason else "passed",
        "location_check": {"compatible": "passed", "mismatch": "failed",
                           "disputed": "disputed"}.get(location, "unavailable"),
        "occupation_check": ("unavailable" if validation.occupation_match is None else "passed"
                             if validation.occupation_match else "failed"),
    }


def emit_ownership_attempt(job, url, method, proof):
    emit(job, kind="Ownership", method=method, url=url,
         outcome="passed" if proof else "unavailable",
         basis=(proof or {}).get("basis"),
         corporate_url=(proof or {}).get("corporate_url"),
         careers_url=(proof or {}).get("careers_url"),
         reason="employer chain established" if proof else "employer chain not independently established")


def emit_retrieval_evaluation(job, result, *, route, stage, validation=None,
                              exact=None, posting_key=None, reason=None):
    from src.workflow_observability import CURRENT
    if CURRENT.get() is None:
        return
    comparisons = match_details(validation) if validation is not None else {"match_to_original": "unavailable"}
    if reason:
        comparisons["reason"] = reason
    emit(job, kind="Candidate", route=route, stage=stage, url=result.requested_url, final_url=result.final_url,
         fetch_status=result.status, http_status=result.http_status, word_count=result.word_count,
         resolved_title=result.resolved_title, resolved_company=result.resolved_company,
         resolved_location=result.resolved_location, posting_id=result.resolved_job_id,
         id_source=result.resolved_job_id_source, posting_key=posting_key,
         posting_integrity="unavailable" if exact is None else "passed" if exact else "failed",
         exact_id="not evaluated" if exact is None else "passed" if exact else "failed",
         canonical="not evaluated", employer_ownership="not evaluated", **comparisons)


RATE_LIMITED_HOST = "Rate-limited host"


def emit_rate_limited_host(row):
    """One line per host that answered HTTP 429, ATS board lookups included (host_pauses)."""
    emit({}, kind=RATE_LIMITED_HOST, url=f"https://{row['host']}", platform=row["platform"], outcome=row["pause"],
         rate_limit_responses=row["responses"], requests_not_sent=row["requests_not_sent"],
         jobs_deferred=row["jobs_deferred"], guesses_skipped=row["guesses_skipped"])


def emit_employer_trace(job, event):
    evidence = event.get("reason")
    if not evidence and not event.get("method"):
        return
    outcome = event.get("detail")
    if evidence in {"corporate_brand_confirmed", "published_careers_link_found", "registry_ownership_reused"}:
        outcome = "passed"
    emit(job, kind="Ownership", url=event.get("url"), corporate_root=event.get("corporate_root"),
         corporate_url=event.get("corporate_url"), root_source=event.get("root_source"),
         basis=event.get("corporate_basis") or event.get("basis"),
         method=event.get("method"), http_status=event.get("http_status"), reason=evidence,
         outcome=outcome,
         candidates_found=event.get("candidates_found"),
         registry_scopes=len(event["scopes"]) if "scopes" in event else None)


INGESTION_MESSAGES = {
    "previously_processed": "marker_hits", "parser_dispatched": "dispatched", "parser_positive": "positive",
    "zero_output": "zero_output", "parser_exceptions": "parser_exceptions", "records_extracted": "returned",
}
INGESTION_OPERATIONS = {
    "new_records": "committed", "existing_records": "existing", "db_write_failures": "write_failed",
    "markers_completed": "marker_completed", "marker_failures": "marker_failures",
    # P15: full message bodies actually downloaded ("retrieved" counts messages examined).
    "bodies_downloaded": "bodies_downloaded",
}
INGESTION_METRICS = ("retrieved", *INGESTION_MESSAGES, *INGESTION_OPERATIONS)
COMPLETE_ROUTES = {"completed", "empty_search", "all_processed", "limited_all_processed", "disabled"}


def ingestion_metrics(run):
    grouped = defaultdict(list)
    by_source = defaultdict(list)
    for message in run.messages.values():
        grouped[message["route"]].append(message)
    for route in run.routes.values():
        by_source[route["source"]].append(route)
    source_names = sorted(run.configured_sources | by_source.keys())

    def route_finished(route):
        counts = route["metrics"]
        return route["outcome"] in COMPLETE_ROUTES or (
            route["outcome"] == "partial" and bool(counts.get("parser_exceptions"))
            and not counts.get("fetch_failures") and not counts.get("mime_failures")
        )

    def deliveries_retained(route):
        rows = grouped[route["route"]]
        counts = route["metrics"]
        fetched = counts.get("fetched")
        if fetched is None and route["outcome"] in {"empty_search", "disabled"}:
            fetched = 0
        if fetched != len(rows) or counts.get("selected", fetched) != fetched:
            return False
        if counts.get("fetch_failures") or counts.get("mime_failures"):
            return False
        # Each retained delivery must have completed its ingestion decision.
        # A message_started event alone does not evidence a parser outcome.
        return all(sum(row.get("counts", {}).get(key, 0)
                       for key in ("marker_hits", "positive", "zero_output", "parser_exceptions")) == 1
                   for row in rows)

    def report(routes):
        active = [route for route in routes if route["outcome"] != "disabled"]
        # Explicitly disabled routes contribute zero attempts. Unrecorded
        # sources are outside the overall population, not measured zeros.
        finished = bool(routes) and run.health == "available" and all(route_finished(r) for r in routes)
        totals = dict.fromkeys(INGESTION_METRICS)
        observed_operations = {
            name: sum(r["metrics"].get(metric, 0) for r in routes)
            for name, metric in INGESTION_OPERATIONS.items()
            if any(metric in r["metrics"] for r in routes)
        }
        if finished:
            totals.update({name: observed_operations.get(name, 0) for name in INGESTION_OPERATIONS})
        rows = [row for route in active for row in grouped[route["route"]]]
        populated = sum(bool(grouped[route["route"]]) for route in active)
        scoped = populated <= 1 or all(row.get("delivery") for row in rows)
        if finished and scoped and all(deliveries_retained(r) for r in routes):
            union = defaultdict(list)
            for row in rows:
                union[row.get("delivery") or row["message"]].append(row.get("counts", {}))
            totals["retrieved"] = len(union)
            for name, metric in INGESTION_MESSAGES.items():
                # A second route can skip a message already dispatched by the first.
                observed = [{item.get(metric, 0) for item in observations} - {0}
                            for observations in union.values()]
                if all(len(values) <= 1 for values in observed):
                    totals[name] = sum(next(iter(values), 0) for values in observed)

        coverage = ("not_attempted" if not routes else
                    "partial" if any(value is None for value in totals.values()) else
                    "disabled" if not active else "complete")
        return totals, coverage, {} if finished else observed_operations

    overall, coverage, observed = report(list(run.routes.values()))
    per_source = {source: report(by_source[source]) for source in source_names}
    return {
        "overall": overall,
        "sources": {source: data[0] for source, data in per_source.items()},
        "coverage": {"overall": coverage, **{source: data[1] for source, data in per_source.items()}},
        "observed_operations": {"overall": observed, **{source: data[2] for source, data in per_source.items()}},
    }


def record_recovery_identity(url, verified_key):
    """Associate a committed description recovery with an already verified identity."""
    from src.verified_posting_identity import recruitment_scope
    from src.workflow_observability import CURRENT
    run = CURRENT.get()
    if run is not None and run.health == "available" and url and verified_key:
        provider, tenant = recruitment_scope(url)
        if tenant:
            run.event("recovery_identity", posting=run.token("recovered-posting", provider, tenant, verified_key))


def observe_cohort(run, jobs, evaluation):
    from src.actionability import is_fit_recommended, now_utc, settings
    from src.ui.job_visibility import (REVIEW_BUCKET_RECOMMENDED, classify_job_review_bucket,
                                       count_job_review_buckets, is_employer_verified)
    if run.scored_keys is None or jobs is None:
        return
    rows = {row["record_key"]: row for row in jobs if row.get("record_key") in run.scored_keys}
    if rows.keys() != run.scored_keys:
        return
    config, now = evaluation or (settings(), now_utc())
    buckets = count_job_review_buckets(list(rows.values()), evaluation=(config, now))
    recommended = sum(is_fit_recommended(row)
                      and classify_job_review_bucket(row, actionability_config=config, now=now) == REVIEW_BUCKET_RECOMMENDED
                      for row in rows.values())
    verified = sum(is_employer_verified(row) for row in rows.values())
    run.event("stage_counts", stage="scoring", metrics={
        "cohort_recommended": recommended, "cohort_needs_review": buckets["needs_review"],
        "cohort_low_fit": buckets["low_fit"], "cohort_verified": verified,
        "cohort_unverified": len(rows) - verified,
    })


def consolidated_log(run, finished):
    from src.workflow_observability import fit_log
    before, diagnostics, after = consolidated_parts(run, finished)
    return fit_log(before, diagnostics, after, "diagnostic lines")


def consolidated_parts(run, finished):
    """The report before the candidate lines, the candidate lines, and the report after them."""
    from src.enrichment.queue_coverage import waiting_text
    from src.workflow_observability import EXPECTED_STAGES, _stage_coverage

    def display(val):
        return "unavailable" if val is None else str(val)

    def line(label, values):
        return label + " | " + " | ".join(f"{k}={display(v)}" for k, v in values.items())

    coverage = _stage_coverage(run.kind, run.stages)
    recording_complete = run.health == "available" and run.terminal_written

    def stage_has_totals(stage):
        return recording_complete and coverage.get(stage) in {"completed", "partial"}

    def observed_metrics(stage):
        found = {}
        for event in run.stages:
            if event.get("stage") != stage:
                continue
            if event["event"] == "stage_counts":
                for key, value in event["metrics"].items():
                    found[key] = found.get(key, 0) + value
            elif event["event"] == "stage_finished":
                for key, value in event["metrics"].items():
                    found.setdefault(key, value)
        return found

    def metrics(stage):
        return observed_metrics(stage) if stage_has_totals(stage) else {}

    lines = [line("Daily workflow", {"run_id": run.id, "started_utc": run.started, "finished_utc": finished,
                                    "git_revision": run.revision, "dirty": run.dirty, "outcome": run.outcome,
                                    "recording_health": run.health,
                                    "recording_evidence": "complete" if recording_complete else
                                    "observed_prefix" if run.seq else "unavailable"})]
    lines.append(line("Stage coverage", coverage))
    lines.append(line("Final metric evidence", {
        stage: "supported" if stage_has_totals(stage) else "unavailable"
        for stage in (*EXPECTED_STAGES.get(run.kind, ()), "backlog")
    }))
    ingest = ingestion_metrics(run)
    lines += ["", "Email ingestion", line("Overall", ingest["overall"])]
    lines.extend(line(source, values) for source, values in ingest["sources"].items())
    lines.append(line("Ingestion evidence", ingest["coverage"]))
    lines.append("Overall covers recorded non-disabled routes only. Unattempted configured sources are outside that total.")
    lines.append("Delivery metrics count distinct evidenced deliveries. Database and marker metrics count actual operations.")
    lines.append("Zero-output emails have no confirmed job-loss classification.")
    lines.extend(line(f"Observed ingestion operations ({source})", values)
                 for source, values in ingest["observed_operations"].items() if values)
    route_counters = {"fetched": "fetched", **INGESTION_MESSAGES}
    for route in run.routes.values():
        counts = route["metrics"]
        lines.append(line("Observed route counters", {
            "source": route["source"], "outcome": route["outcome"],
            **{name: counts[key] for name, key in route_counters.items() if key in counts},
            "db_write_failures": counts.get("write_failed"),
            "marker_failures": counts.get("marker_failures"),
        }))
    batch, enrich, screening, scoring, backlog = (
        metrics(stage) for stage in ("enrichment_batch", "enrichment", "screening", "scoring", "backlog"))
    attempts = batch.get("attempts")
    if attempts is None and batch.get("jobs_processed") == 0:
        attempts = 0
    sources = defaultdict(Counter)
    for event in run.stages:
        if event["event"] == "source_outcome" and event["stage"] == "enrichment_batch":
            sources[event["source"]].update(event["metrics"])
    def outcome(key):
        if not stage_has_totals("enrichment_batch"):
            return None
        if not sources:
            return 0 if attempts == 0 else None
        return sum(row.get(key, 0) for row in sources.values()) if all(key in row for row in sources.values()) else None
    recovered = outcome("newly_recovered_complete")
    unique_recovered = (len(set(run.recovery_identities))
                        if recovered == len(run.recovery_identities) else None)
    requested, budget = enrich.get("search_requests"), enrich.get("search_request_limit")
    lines += ["", "Enrichment", line("Batch", {key:enrich.get(key) for key in (
        "jobs_selected", "jobs_processed", "descriptions_updated", "blocked", "no_description",
        "policy_skipped", "fetch_error", "persistence_error", "search_tavily", "search_serper",
        "search_duckduckgo", "search_requests", "search_request_limit")})]
    lines.extend(line(source if stage_has_totals("enrichment_batch") else f"Observed source outcomes ({source})", row)
                 for source, row in sorted(sources.items()))
    queue = {k[6:]: v for k, v in observed_metrics("enrichment").items() if k.startswith("queue_")}
    if queue:
        status = ("interrupted" if queue.get("interrupted") else
                  "observed only" if not stage_has_totals("enrichment") else
                  (waiting_text({k[9:]: v for k, v in queue.items() if k.startswith("postings_")})
                   or "the jobs still waiting could not be counted") if queue.get("incomplete") else "complete")
        lines.append(line("Enrichment coverage", {"status": status, **queue}))
    hosts = [event["detail"] for event in run.diagnostics if event["detail"].get("kind") == RATE_LIMITED_HOST]
    lines.extend(line(RATE_LIMITED_HOST, {key: value for key, value in host.items() if key != "kind"}) for host in hosts)
    lines += ["", "Candidate identity, ownership and selection"]
    before, lines = lines, []
    diagnostics = [line(event["detail"].get("kind", "Diagnostic"), {
        "source":event["source"], "record":event["record"], **{
            key:value for key,value in event["detail"].items() if key != "kind"
        }
    }) for event in run.diagnostics if event["detail"].get("kind") != RATE_LIMITED_HOST]
    if not run.diagnostics:
        lines.append("Candidate evidence unavailable")
    saved = scoring.get("scores_saved", backlog.get("scores_saved"))
    verdicts = {key:scoring.get(key, 0) if saved is not None else None for key in ("apply","review","skip")}
    if saved is not None and sum(verdicts.values()) != saved:
        verdicts = dict.fromkeys(verdicts)
    lines += ["", "AI screening and scoring",
              line("Screening", {key:screening.get(key) for key in ("attempts","screened","failed")}),
              line("Cohort", {"successfully_scored":saved, "scoring_failures":scoring.get("jobs_failed", backlog.get("jobs_failed")),
                              **{"ai_" + key:value for key,value in verdicts.items()},
                              **{key:scoring.get(key) for key in ("cohort_recommended","cohort_needs_review",
                                                                  "cohort_low_fit","cohort_verified","cohort_unverified")}}),
              "", "Final workflow report",
              line("Enrichment", {"attempts":attempts,"newly_complete":recovered,
                                  "description_recovery_rate":f"{recovered / attempts:.1%}" if attempts and recovered is not None else None,
                                  "unique_recovered_postings":unique_recovered,
                                  "newly_verified":outcome("newly_verified"),
                                  "newly_matched_unverified":outcome("newly_matched"),
                                  "blocked":enrich.get("blocked"),"missing_descriptions":enrich.get("no_description"),
                                  "policy_skips":enrich.get("policy_skipped"),"retrieval_failures":enrich.get("fetch_error"),
                                  "persistence_failures":enrich.get("persistence_error")}),
              line("Search", {"tavily":enrich.get("search_tavily"),"serper":enrich.get("search_serper"),
                              "duckduckgo":enrich.get("search_duckduckgo"),
                              "requests":requested,"budget":budget,
                              "budget_used":f"{requested / budget:.1%}" if budget and requested is not None else None}),
              line("Fresh opportunity coverage", {key:backlog.get(key, enrich.get(key)) for key in (
                  "fresh_relevant","fresh_attempted","fresh_scored","remaining_eligible")}),
              line("Scoring", {"newly_scored":saved,"actionable_recommended":scoring.get("cohort_recommended"),
                               "needs_review":scoring.get("cohort_needs_review"),"low_fit":scoring.get("cohort_low_fit")})]
    for stage in ("enrichment_batch", "enrichment", "screening", "scoring", "backlog"):
        if not stage_has_totals(stage) and (observed := observed_metrics(stage)):
            lines.append(line(f"Observed stage counters ({stage})", observed))
    return before, diagnostics, lines
