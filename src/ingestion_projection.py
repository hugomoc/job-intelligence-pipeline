"""Measure message intersections under one read-only DuckDB transaction."""
from collections import defaultdict
from datetime import datetime, timezone

import duckdb

from src import database
from src.repositories import recommendation_repository as repo
from src.ui.date_filters import (default_date_range, apply_latest_ingestion_end_date,
                                 pacific_date, matches_date_range, TITLE_FIT_LABELS, matches_title_categories)
from src.ui.job_visibility import classify_job_review_bucket, is_visible_for_review_filter, REVIEW_FILTER_ALL_RELEVANT
from src.ui.pending_verification import pending_verification_rows


def project(run, resume, ui, *, evaluation=None):
    if not run.links:
        return {"status":"unavailable","reason":"no_proven_lineage"}
    from src.actionability import settings
    path = database.DATABASE_PATH
    if database._is_default_database(path):
        import os
        if os.getenv(database.FORBID_DEFAULT_DATABASE_ENV) == "1":
            raise ValueError("production access forbidden")
    with duckdb.connect(str(path),read_only=True) as connection:
        connection.execute("BEGIN TRANSACTION")
        now = connection.execute("SELECT current_timestamp").fetchone()[0].astimezone(timezone.utc)
        config, evaluation_time = evaluation or (settings(), now)
        if not resume and not ui:
            return {"status": "unavailable", "reason": "missing_cli_resume"}
        from src.candidate_assessments import CandidateIdentityError
        try:
            resume = repo.resolve_display_resume_hash(resume, snapshot=connection)
        except CandidateIdentityError:
            return {"status": "unavailable", "reason": "ambiguous_resume"}
        if connection.execute("SELECT count(*) FROM raw_jobs").fetchone()[0] > 50000:
            return {"status":"deferred","reason":"snapshot_inventory_bound"}
        snapshot = repo.load_all_jobs(resume,for_session_snapshot=True,snapshot=connection,evaluation=(config, evaluation_time))
        display = repo.prepare_job_display(snapshot)
        pending = {j["record_key"] for j in pending_verification_rows(snapshot, display, now=evaluation_time)}
        memberships = connection.execute("""
            SELECT r.record_key, s.local_key, s.application_status_group,
                   s.application_status_conflict, s.application_status_record_key, r.source, r.source_job_id
            FROM effective_application_status s JOIN raw_jobs r USING(record_key)
            WHERE r.record_key IN (SELECT unnest(?))
            """,[list(run.links)]).fetchall()
        default_available = ui
        latest_run = None
        if ui:
            from src.scoring_run_repository import load_latest_completed_ingestion_run
            try:
                latest_run = load_latest_completed_ingestion_run(snapshot=connection)
            except duckdb.CatalogException:
                default_available = False
    days = sorted({day for j in display if (day:=pacific_date(j.get("sent_at")))})
    start,end = default_date_range(days) if days else (pacific_date(evaluation_time),pacific_date(evaluation_time))
    state = {"end":end}
    apply_latest_ingestion_end_date(state,key="end",available_dates=days,latest_run=latest_run)
    end = state["end"]
    data = evaluate(snapshot,display,pending,memberships,run.links,start,end,default_available,config,evaluation_time)
    run.projected = data
    return dict(status="complete",revision=2,as_of=now.isoformat(), evaluation_utc=evaluation_time.isoformat(), timezone="America/Los_Angeles",
                broad="all_dates_new_all", default="fresh_new_all_relevant" if default_available else "unavailable",
                default_reason=None if default_available else ("missing_ingestion_history" if ui else "missing_cli_dates"),
                start_date=start.isoformat() if default_available else None,end_date=end.isoformat() if default_available else None,
                resume=run.token("resume",resume), actionability_ttl_hours=config.ttl_hours,
                candidate_settings=run.token("settings",config.country,config.residency),
                admission="session_snapshot")


def evaluate(snapshot, display, pending, memberships, links, start, end, default_available, config, now):
    by_local = {}
    for job in snapshot:
        own = repo._conflicting_status_action(job)
        by_local[job["exact_posting_key"],job["record_key"] if own else None] = job
    shown = {repo.ui_duplicate_key(j):j for j in display}
    result = defaultdict(lambda:defaultdict(set))
    for key, local, group, conflict, action_key, source, native in memberships:
        member = by_local.get((local,key if conflict and action_key==key else None))
        card = repo.ui_duplicate_key(member) if member else None
        visible = shown.get(card)
        for msg in links[key]:
            item = result[msg]
            item["observations"].add(key)
            item["exact"].add(group)
            if native:
                item["stored_native"].add((source,native))
            if conflict:
                item["conflict"].add(group)
            if member and member["record_key"] in pending:
                item["pending"].add(card)
            if member is None:
                item["association_missing"].add(key)
                continue
            if visible is None:
                if not repo.job_admitted_for_display(member):
                    item["admission_excluded"].add(group)
                    item["hidden"].add(group)
                else:
                    item["association_missing"].add(key)
                continue
            item["ui"].add(card)
            status = visible.get("application_status","new")
            if status in ("applied","removed"):
                item[status].add(card)
                item["handled"].add(group)
            if status == "new":
                item["broad"].add(card)
                bucket = classify_job_review_bucket(visible,config,now)
                item[bucket].add(card)
                if default_available:
                    if not matches_date_range(visible, start, end):
                        item["default_date_excluded"].add(card)
                    elif not matches_title_categories(visible, TITLE_FIT_LABELS):
                        item["default_title_excluded"].add(card)
                    elif not is_visible_for_review_filter(visible, REVIEW_FILTER_ALL_RELEVANT, config, now):
                        item["default_review_excluded"].add(card)
                    else:
                        item["default"].add(card)
    for key in links.keys() - {row[0] for row in memberships}:
        for message in links[key]:
            result[message]["association_missing"].add(key)
    return result


def accounting(run):
    from src.workflow_observability import OBSERVED_POSTING_SOURCES

    projected = getattr(run,"projected",{})
    linked = set().union(*run.links.values()) if run.links else set()
    complete = run.projection.get("status")=="complete"
    default = complete and run.projection.get("default")=="fresh_new_all_relevant"
    default_groups = {"default", "default_date_excluded", "default_title_excluded", "default_review_excluded"}

    records_by_message = defaultdict(set)
    for record, messages in run.links.items():
        for message in messages:
            records_by_message[message].add(record)

    def summarize(messages, scope_complete):
        rows = {m: run.messages[m] for m in messages}
        confirmed = {m for m, row in rows.items() if row["classification"] == "confirmed_job"}
        non_job = {m for m, row in rows.items() if row["classification"] == "confirmed_non_job"}
        positive = {m for m, row in rows.items() if row.get("positive")}
        accepted = {m for m, row in rows.items() if row.get("counts", {}).get("handed_off")}
        traced = messages & linked
        parser_unknown = {m for m, row in rows.items() if row["outcome"] in {"started", "marker_hit"}} - positive
        # A zero parse or exception is evidence about the parser. It does not
        # establish that a historical card cannot be associated with the mail.
        linkage_unknown = {
            m for m, row in rows.items()
            if row["outcome"] in {"marker_hit", "started", "failed", "positive", "zero_output", "parser_exception"}
            or row.get("counts", {}).get("existing_untraceable")
            or row.get("counts", {}).get("write_failed")
        } - {m for m in traced if rows[m]["outcome"] == "completed"
             and not rows[m].get("counts", {}).get("existing_untraceable")}
        visibility_unknown = linkage_unknown | {
            m for m in traced
            if projected.get(m, {}).get("association_missing")
            or records_by_message[m] - projected.get(m, {}).get("observations", set())
        }
        groups = {}
        for name in ("observations", "stored_native", "exact", "ui", "handled", "applied", "removed",
                     "conflict", "broad", "default", "recommended", "needs_review", "low_fit", "pending",
                     "hidden", "admission_excluded", "default_date_excluded", "default_title_excluded",
                     "default_review_excluded", "association_missing"):
            sets = [projected[m].get(name, set()) for m in messages if m in projected]
            groups[name] = len(set().union(*sets)) if complete and (name not in default_groups or default) else None

        rates = {}
        cohorts = (
            ("confirmed_job", confirmed, messages - confirmed - non_job),
            ("parser_positive", positive, parser_unknown),
            ("handed_to_persistence", accepted, parser_unknown | (positive - accepted)),
            ("traceable", traced, set()),
        )
        for cohort, members, unknown_members in cohorts:
            for target in ("observations", "broad", "default"):
                if target == "observations" and cohort not in {"confirmed_job", "handed_to_persistence"}:
                    continue
                supported = target == "observations" or (default if target == "default" else complete)
                reached = traced if target == "observations" else {m for m in projected if projected[m].get(target)}
                uncertain = linkage_unknown if target == "observations" else visibility_unknown
                rates[f"{cohort}_to_{target}"] = _conversion(
                    cohort, messages, members, unknown_members, reached, uncertain, supported, scope_complete,
                )
        return dict(
            groups=groups, rates=rates, examined_distinct=len(messages), unclassified=len(messages-confirmed-non_job),
            confirmed_job=len(confirmed), confirmed_non_job=len(non_job), parser_positive=len(positive),
            handed_to_persistence=len(accepted), traceable=len(traced), untraceable=len(messages-traced),
            linkage_unknown=len(linkage_unknown), coverage="measured" if scope_complete else "partial",
        )

    for route in run.routes.values():
        route["coverage"] = _route_coverage(run.health, route["outcome"])
        scope = {m for m, row in run.messages.items() if row["route"] == route["route"]}
        summary = summarize(scope, route["coverage"] == "measured")
        summary.pop("coverage")
        route.update(summary)
        if route["coverage"] == "measured":
            for field in ("examined","marker_hits","dispatched","positive","zero_output","parser_exceptions",
                          "handed_off","returned","attempted","committed","existing","existing_linked","existing_untraceable",
                          "write_failed","marker_attempts",
                          "marker_completed","marker_failures","company","title","both","location"):
                route["metrics"].setdefault(field,0)
            if "matches" in route["metrics"]:
                for field in ("fetch_attempts","fetched","fetch_failures","mime_started","mime_failures","normalized"):
                    route["metrics"].setdefault(field,0)
            if route["source"] in OBSERVED_POSTING_SOURCES:
                route["metrics"].setdefault("native_id", 0)
                route["metrics"].setdefault("specific_url", 0)
        route_messages = [m for m in run.messages.values() if m["route"] == route["route"]]
        dispatched = [m for m in route_messages if m.get("outcome") not in {"started","marker_hit"}]
        for key,field in (("identifiable_cards","cards"),("rejected_cards","rejections")):
            route[key] = (sum(m[field] for m in dispatched) if dispatched and
                          all(m.get(field) is not None for m in dispatched) else None)
        if not route_messages and route["coverage"] != "measured":
            for field in ("examined_distinct", "confirmed_job", "confirmed_non_job",
                          "unclassified", "traceable", "untraceable", "linkage_unknown",
                          "parser_positive", "handed_to_persistence"):
                route[field] = None
        if route["coverage"] == "stage_not_reached":
            route["groups"] = dict.fromkeys(route["groups"])
            for rate in route["rates"].values():
                rate.update(numerator=None, denominator=None, known_denominator=None,
                            unknown_denominator=None, unknown_outcome=None, confirmed_negative=None,
                            excluded=None, coverage="stage_not_reached", fraction=None,
                            evaluated_subset=None)
        route["discrepancies"] = []
        metrics = route["metrics"]
        if metrics.get("zero_output"):
            route["discrepancies"].append("zero_parser_output")
        if metrics.get("parser_exceptions"):
            route["discrepancies"].append("parser_exception")
        if metrics.get("handed_off",0)>metrics.get("both",0):
            route["discrepancies"].append("company_or_title_missing")
        if metrics.get("mime_failures"):
            route["discrepancies"].append("mime_normalization_failure")
        if metrics.get("write_failed") or metrics.get("marker_failures"):
            route["discrepancies"].append("persistence_failure")
        if route["identifiable_cards"] is not None and route["identifiable_cards"]>metrics.get("handed_off",0):
            route["discrepancies"].append("partial_extraction")
        if route["coverage"] == "stage_not_reached":
            route["discrepancies"].append("route_unavailable")
        route["unavailable"] = ["delivered_messages", "independent_card_count_for_list_parsers",
                                 "intermediary_only", "preliminary_identification"]
        if not metrics.get("delivery_known"):
            route["unavailable"].append("imap_internaldate")
        route["unavailable"].extend(field for field in ("native_id", "specific_url") if field not in metrics)
    enabled_routes = [route for route in run.routes.values() if route["outcome"] != "disabled"]
    ingestion_incomplete = any(
        event["event"] == "stage_finished" and event["stage"] == "ingestion"
        and event["outcome"] in {"failed", "interrupted", "partial"}
        for event in run.stages
    )
    all_measured = (run.health == "available" and bool(enabled_routes) and not ingestion_incomplete
                    and all(route["coverage"] == "measured" for route in enabled_routes))
    run.projection["union"] = summarize(set(run.messages), all_measured)
    run.projection["union"]["excluded_disabled_routes"] = len(run.routes) - len(enabled_routes)
    # A failed loop may never emit route records for the remaining configuration.
    run.projection["union"]["unmeasured_enabled_routes"] = None if ingestion_incomplete else sum(
        route["coverage"] != "measured" for route in enabled_routes
    )


def _route_coverage(health, outcome):
    if health != "available" or outcome in {"partial", "failed", "started", "mime_failed"}:
        return "partial"
    if outcome in {"disabled", "parser_unavailable", "missing_credentials", "connect_failed",
                   "auth_failed", "folder_failed", "search_failed"}:
        return "stage_not_reached"
    return "measured"


def _conversion(cohort, scope, members, unknown_members, reached, uncertain, supported, scope_complete):
    successes = members & reached if supported else set()
    unknown_outcomes = (members & uncertain) - successes if supported else members
    evaluated = members - unknown_outcomes
    numerator = len(successes) if supported else None
    denominator = len(members) if members or (scope_complete and not unknown_members) else None
    fraction = None
    if denominator == 0:
        coverage = "not_applicable"
    elif not evaluated or unknown_members or not scope_complete:
        coverage = "unknown"
    else:
        coverage = "lower_bound" if unknown_outcomes else "complete"
        fraction = len(successes) / len(members)
    if evaluated and not unknown_members and not scope_complete and not unknown_outcomes:
        coverage = "observed_subset"
        fraction = len(successes) / len(evaluated)
    return dict(
        cohort=cohort, numerator=numerator, denominator=denominator, known_denominator=len(members),
        unknown_denominator=len(unknown_members) if scope_complete else None,
        observed_unknown_membership=len(unknown_members), unknown_outcome=len(unknown_outcomes),
        confirmed_negative=len(evaluated-successes), excluded=len(scope-members-unknown_members),
        coverage=coverage, fraction=fraction,
        evaluated_subset=(dict(numerator=len(successes), denominator=len(evaluated),
                               fraction=len(successes)/len(evaluated)) if evaluated else None),
    )
