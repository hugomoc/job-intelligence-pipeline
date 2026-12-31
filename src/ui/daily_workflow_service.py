"""Service layer behind the Streamlit daily-operations buttons.

The UI calls these functions for ingest, enrichment, rule matching, and backlog
scoring. Keeping this orchestration outside streamlit_app.py makes it easier to
test and keeps raw exception details out of the browser.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
from dataclasses import dataclass, field

from src.targeted_enrichment import plan_daily_enrichment, plan_recent_hidden_recovery
from src.enrichment.capacity import lensa_slot_cap
from src.enrichment.daily_queue import Continuation, checkpoint_path, search_age
from src.enrichment.guessed_boards import GuessedBoards
from src.enrichment.queue_coverage import Coverage
from src.run_summary import RunSummary
from src.drain_enrichment_backlog import RateLimitGuard
from src.enrichment.official_job_resolver import PublicSearchCircuit

from src import missing_requirements
from src.config_loader import load_searches, load_sources
from src.database import (
    database_kept_open,
    get_processed_email_count,
    get_raw_jobs,
    locked_message,
    waits_for_database,
)
from src.enrich_jobs import (
    create_http_client,
    load_jobs_to_enrich,
    process_enrichment_batch,
    annotate_known_official_candidates,
    load_verified_reuse_candidates,
)
from src.ingest_all import ingest_source
from src.matching.job_matcher import score_all_jobs
from src.score_jobs import (
    load_raw_jobs,
    refresh_job_matches,
)
from src.score_backlog import BacklogSummary, score_backlog
from src.score_backlog import load_latest_resume_hash
from src.job_screening import ScreeningBudget, ScreeningConfigurationError, screening_status_line
from src.scoring_run_repository import (
    finish_scoring_run,
    start_scoring_run,
)
from src.ai.resume_matcher import MATCHER_PROMPT_VERSION
from src.ai.resume_profiler import get_model_name
from src.repositories.recommendation_repository import (
    count_cached_canonical_scores,
    count_unscored_candidate_jobs,
    load_candidate_jobs,
)

# "All unscored" is resolved after ingestion/enrichment and never exceeds this
# many scoring attempts per run. Explicit numeric selections are not capped.
ALL_UNSCORED_MAX_ATTEMPTS_ENV = "ALL_UNSCORED_MAX_ATTEMPTS"
DEFAULT_ALL_UNSCORED_MAX_ATTEMPTS = 30
ALL_UNSCORED_CHOICE_PREFIX = "All unscored"


def all_unscored_max_attempts() -> int:
    """Configured cap for automatic all-unscored runs (invalid values: default)."""
    raw = os.environ.get(ALL_UNSCORED_MAX_ATTEMPTS_ENV, "").strip()
    try:
        value = int(raw) if raw else DEFAULT_ALL_UNSCORED_MAX_ATTEMPTS
    except ValueError:
        value = DEFAULT_ALL_UNSCORED_MAX_ATTEMPTS
    return value if value >= 1 else DEFAULT_ALL_UNSCORED_MAX_ATTEMPTS


def all_unscored_choice_label(cap: int | None = None) -> str:
    return f"{ALL_UNSCORED_CHOICE_PREFIX} (max {cap or all_unscored_max_attempts()})"


def requested_score_limit(choice: str) -> int | None:
    """Numeric choices stay explicit; None means resolve all-unscored later."""
    if str(choice).startswith(ALL_UNSCORED_CHOICE_PREFIX):
        return None
    return int(choice)


@dataclass(frozen=True)
class IngestionSummary:
    inserted_jobs: int
    duplicate_jobs: int
    skipped_emails: int
    rule_matches: int
    processed_emails: int
    total_jobs: int
    log_lines: tuple[str, ...]
    # P15: documented counters (src.ingest_all.INGESTION_COUNTERS), summed over folders.
    accounting: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class EnrichmentSummary:
    jobs_selected: int
    jobs_processed: int
    eligible_for_enrichment: int
    descriptions_updated: int
    enriched: int
    blocked: int
    no_description: int
    fetch_error: int
    invalid_url: int
    not_improved: int
    rule_matches_refreshed: int
    log_lines: tuple[str, ...]
    never_attempted: int = 0
    previously_attempted: int = 0
    needs_official_resolution: int = 0
    stopped_for_time_budget: bool = False
    elapsed_seconds: float = 0.0
    persistence_error: int = 0
    queue_statistics: dict | None = None
    search_requests: int = 0
    search_request_limit: int = 0
    search_circuit: dict | None = None
    recovery_record_keys: tuple[str, ...] | None = None
    source_outcomes: dict[str, dict[str, int]] = field(default_factory=dict)
    policy_skipped: int = 0
    # Fresh coverage: today's cohort (fixed at plan load) and this run's attempts.
    fresh_cohort: dict[str, tuple[str, ...]] | None = None
    processed_record_keys: tuple[str, ...] = ()
    # P16 accounting. search_requests counts actual provider requests charged
    # to the budget (failed ones included); cache hits are not requests.
    search_cache_hits: int = 0
    external_requests: int = 0
    paid_search_deferred: int = 0
    rate_limit_deferred: int = 0
    genuine_failures: int = 0
    unprocessed_eligible: int = 0
    queue_coverage: dict = field(default_factory=dict)
    queue_incomplete: int = 0
    rate_limit_guard: RateLimitGuard | None = None   # the run's paused hosts, for its later activity checks
    run_summary: RunSummary | None = None


@dataclass(frozen=True)
class UiBacklogSummary:
    resume_hash: str
    model_name: str
    candidates_selected: int
    already_scored: int
    scores_saved: int
    jobs_failed: int
    gemini_scores_saved: int
    openai_scores_saved: int
    quota_exhausted: bool
    dbt_was_run: bool
    log_lines: tuple[str, ...]
    enrichment_jobs_processed: int = 0
    jobs_skipped: int = 0
    screening_failures: int = 0
    recovery_record_keys: tuple[str, ...] | None = None
    limit_mode: str = "explicit"
    effective_limit: int | None = None
    eligible_before_scoring: int | None = None
    scoring_attempts: int = 0
    remaining_eligible: int | None = None
    selected_option: str | None = None
    screening_limit: int = 0
    screening_attempts: int = 0
    screening_decisions_saved: int = 0
    run_report: dict | None = None


@dataclass(frozen=True)
class ScoringBacklogStatus:
    resume_hash: str | None
    cached_scores: int
    unscored_candidates: int
    candidate_posting_keys: tuple[str, ...] | None = None
    far_from_home: int = 0              # would be scored if the user would move there
    far_jobs: tuple = ()                # those jobs, for the run log (J-07 addition)
    title_gap_jobs: tuple = ()          # (job, gaps): SKIP by title without an AI call (J-12)


class DailyWorkflowError(Exception):
    """Raised when the UI daily workflow cannot complete safely."""


def capture_stdout_lines(function, *args, **kwargs):
    """Run a CLI-style function and return its printed lines for the UI log."""
    buffer = io.StringIO()

    with contextlib.redirect_stdout(buffer):
        result = function(*args, **kwargs)

    log_lines = tuple(
        line.strip()
        for line in buffer.getvalue().splitlines()
        if line.strip()
    )

    return result, log_lines


from src.enrichment.queue_coverage import status_text
from src.workflow_observability import CURRENT, save_run_log, stage, stage_counts
from src import run_journal, run_journal_steps     # readable run logs (J-07), reporting only


@waits_for_database(DailyWorkflowError)
@stage("ingestion")
def run_email_ingestion() -> IngestionSummary:
    """Read configured folders, parse emails, store jobs, and refresh rules."""
    with run_journal.in_step("01-emails"):
        run_journal.count("job_observations", 0)
        try:
            return _run_email_ingestion()
        except DailyWorkflowError as error:
            run_journal.error(error.__cause__ or error, what="email ingestion stopped")
            raise


def _run_email_ingestion() -> IngestionSummary:
    try:
        sources = load_sources()
        from src.workflow_observability import configured_ingestion_sources
        configured_ingestion_sources(sources)

        inserted_jobs = 0
        duplicate_jobs = 0
        skipped_emails = 0
        log_lines: list[str] = []
        from src.ingest_all import ingestion_accounting_line, new_ingestion_counters
        counters = new_ingestion_counters()
        attempted_keys: set = set()      # one attempt per canonical email per execution

        for source in sources:
            (
                (
                    inserted,
                    duplicates,
                    emails_skipped,
                ),
                source_log_lines,
            ) = capture_stdout_lines(
                ingest_source,
                source,
                counters=counters,
                attempted_keys=attempted_keys,
            )

            log_lines.extend(source_log_lines)
            inserted_jobs += inserted
            duplicate_jobs += duplicates
            skipped_emails += emails_skipped

        defaults, searches = load_searches()
        jobs_for_matching = load_raw_jobs()
        match_results = []

        if inserted_jobs > 0 and searches and jobs_for_matching:
            match_results = score_all_jobs(
                jobs=jobs_for_matching,
                searches=searches,
                defaults=defaults,
            )
            refresh_job_matches(match_results)
        elif inserted_jobs == 0:
            log_lines.append(
                "No new jobs inserted; skipped rule-match refresh."
            )

        stored_jobs = get_raw_jobs()
        log_lines.append(ingestion_accounting_line(counters))
        if counters["folders_failed"] or counters["folders_incomplete"] or counters["folders_retrieval_incomplete"]:
            log_lines.append("Mailbox coverage: INCOMPLETE (a folder failed or an email could not be retrieved).")
        if counters["outstanding_unfinished"]:
            log_lines.append(f"Outstanding unfinished emails: {counters['outstanding_unfinished']} "
                             "(they stay eligible)")
        save_run_log("ingestion", log_lines)

        return IngestionSummary(
            inserted_jobs=inserted_jobs,
            duplicate_jobs=duplicate_jobs,
            skipped_emails=skipped_emails,
            rule_matches=len(match_results),
            processed_emails=get_processed_email_count(),
            total_jobs=len(stored_jobs),
            log_lines=tuple(log_lines),
            accounting=dict(counters),
        )

    except Exception as error:
        print(
            "Email ingestion failed: "
            f"{type(error).__name__}: {error}"
        )
        raise DailyWorkflowError(
            "Email ingestion could not be completed. Please try again later."
        ) from error


def refresh_rule_matches() -> int:
    defaults, searches = load_searches()
    jobs_for_matching = load_raw_jobs()

    if not searches or not jobs_for_matching:
        return 0

    match_results = score_all_jobs(
        jobs=jobs_for_matching,
        searches=searches,
        defaults=defaults,
    )
    refresh_job_matches(match_results)

    return len(match_results)


@database_kept_open()
def load_daily_enrichment_plan(*, limit=None, minimum_words=80, source=None,
                               retry_failed=True, resume_hash=None,
                               actionability_only=False, recent_hidden_days=None,
                               include_fresh_cohort=False, coverage=None, decisions=None, loaded=None):
    """Full stored inventory, then the SAME pure selector for UI and execution.

    No generic 10,000-row truncation, no authoritative-reuse writes. Production
    initializers remain normal; read-only replay suppresses migrations explicitly.
    """
    resume_hash = resume_hash or load_latest_resume_hash(get_model_name())
    inventory = load_jobs_to_enrich(
        limit=limit, minimum_words=minimum_words, source=source,
        retry_failed=retry_failed, force=False, resume_hash=resume_hash,
        deduplicate=False, inventory_only=True,
        **({} if loaded is None else {"loaded": loaded}),       # for the run log only
    )
    # Read on the job board itself by the job board search: no paid search is spent on them again.
    from src.ats_search.boards import SITES
    inventory = [job for job in inventory if job.get("source") not in SITES]
    scoped = recent_hidden_days is not None or actionability_only
    if scoped and limit is None:
        from src.enrich_jobs import DEFAULT_ENRICHMENT_LIMIT
        limit = DEFAULT_ENRICHMENT_LIMIT
    # Keep route caps for explicitly scoped work. A configured diagnostic cap
    # can be used with a manual limit, never for an all-eligible daily run.
    lensa_cap = None
    if not source and (scoped or (limit is not None and "ENRICHMENT_LENSA_DAILY_CAP" in os.environ)):
        lensa_cap = lensa_slot_cap("DAILY")
    if recent_hidden_days is not None:
        from src.repositories.recommendation_repository import load_all_jobs, prepare_job_display
        snapshot = load_all_jobs(resume_hash=resume_hash, for_session_snapshot=True)
        # Recovery targets jobs awaiting employer verification: "hidden" means
        # absent from the trusted-source set (every relevant job is now visible).
        from src.ui.job_visibility import passes_source_trust_gate
        visible = [job for job in prepare_job_display(snapshot) if passes_source_trust_gate(job)]
        selected, stats = plan_recent_hidden_recovery(inventory, visible, limit,
            days=recent_hidden_days, retry_failed=retry_failed, minimum_words=minimum_words,
            lensa_cap=lensa_cap)
    else:
        continuation = None
        if limit is None and not source and not scoped:
            continuation = Continuation(checkpoint_path())
        if coverage is not None:
            coverage.continuation = continuation
        # P17B: the home area and country are read from the active resume at every plan load,
        # so a changed resume location changes priority without any setting.
        from src.candidate_location import candidate_for_resume
        selected, stats = plan_daily_enrichment(
            inventory, limit, retry_failed=retry_failed, minimum_words=minimum_words,
            actionability_only=actionability_only, lensa_cap=lensa_cap, prioritize=not scoped,
            candidate=candidate_for_resume(resume_hash),
            resume_order=continuation.remaining() if continuation else (),
            coverage=coverage if not scoped else None, decisions=decisions)
        if continuation and continuation.warning:
            stats["continuation_warning"] = True
    if include_fresh_cohort:
        # Fixed once, from the full inventory, when the run's plan loads: the
        # fresh-coverage denominator cannot move during the run.
        from src.targeted_enrichment import fresh_cohort
        stats['fresh_cohort'] = fresh_cohort(inventory)
    for configured in load_sources():
        stats['pending_employer_by_source'].setdefault(configured['source_id'], 0)
        stats['pending_employer_all_new_by_source'].setdefault(configured['source_id'], 0)
        if 'recovery_by_source' in stats:
            stats['recovery_by_source'].setdefault(configured['source_id'], dict(hidden=0, relevant=0,
                employer_verification=0, description_enrichment=0, activity_checks_due=0, cooldown=0, runnable=0, selected=0))
    return selected, stats


@waits_for_database(DailyWorkflowError)
@stage("enrichment")
def run_description_enrichment(
    limit: int | None = None,
    minimum_words: int = 80,
    source: str | None = None,
    retry_failed: bool = True,
    resume_hash: str | None = None,
    max_seconds: float | None = None,
    search_request_limit: int = 25,
    actionability_only: bool = False,
    recent_hidden_days: int | None = None,
) -> EnrichmentSummary:
    """Fetch richer descriptions for stored jobs without changing source rows."""
    try:
        resume_hash = resume_hash or load_latest_resume_hash(get_model_name())
        if (limit is not None and limit < 1) or search_request_limit < 0:
            raise ValueError("Positive batch size and nonnegative search budget required")
        run_journal_steps.enrichment_settings(limit=limit, search_limit=search_request_limit, max_seconds=max_seconds,
                                              retry_failed=retry_failed)
        ledger = Coverage()
        decisions = []                           # (job, chosen, reason), for 03-selection (J-07)
        loaded = {}                              # the rows behind them: a copy has no decision of its own
        with run_journal.in_step("03-selection"):
            jobs, queue_summary = load_daily_enrichment_plan(
                limit=limit, minimum_words=minimum_words, source=source,
                retry_failed=retry_failed, resume_hash=resume_hash,
                actionability_only=actionability_only, recent_hidden_days=recent_hidden_days,
                include_fresh_cohort=True, coverage=ledger,
                decisions=(lambda job, chosen, reason: decisions.append((job, chosen, reason)))
                if run_journal.current() is not None else None,
                **({"loaded": loaded} if run_journal.current() is not None else {}),
            )
        run_journal_steps.duplicates()
        run_journal_steps.selection(decisions, queue_summary, limit=limit, search_limit=search_request_limit,
                                    loaded=loaded)
        fresh = queue_summary.pop("fresh_cohort", None)
        log_lines: list[str] = [
            f"Jobs selected for enrichment/employer verification: {len(jobs)}",
            "Runnable queue: " + str(queue_summary),
        ]
        # Hints are discovery inputs only. Inventory inspection never copies
        # descriptions or writes attempts. The existing resolver verifies hints.
        if jobs:
            candidates = load_verified_reuse_candidates(minimum_words=minimum_words)
            # P1c-1: stored verifications are not employer-ownership evidence and
            # no longer seed the careers cache (only in-process attested chains do).
            annotate_known_official_candidates(
                jobs, candidates)
        from src.enrichment.public_search import SearchRequestBudget
        budget = SearchRequestBudget(search_request_limit)
        # An interrupted pass can have unvisited turns ahead of the oldest
        # debt. Keep their dispatch order without letting them spend its slot.
        due = min((j for j in jobs if "daily_paid_search_since" in j), key=search_age, default=None)
        if search_request_limit and due is not None and due is not jobs[0]:
            budget.held_for = due["record_key"]
        circuit = PublicSearchCircuit()
        guard = RateLimitGuard()
        sent = []
        report = {}
        if ledger.continuation:
            ledger.continuation.start(jobs)
        reason = "interruption"
        run = CURRENT.get()
        run_summary = RunSummary(
            run_id=getattr(run, "id", None), selected=len(jobs), search_limit=budget.maximum, guard=guard,
            kind="posting_check" if actionability_only else "recent_hidden" if recent_hidden_days is not None else "daily")
        run_summary.add_far_from_home("searches", queue_summary.get("far_from_home", 0))
        client = None
        try:
            with create_http_client() as client:
                client.search_request_budget = budget
                guard.install(client)
                client.guessed_boards = GuessedBoards()
                # Appended after the protective request hooks, so a request they
                # refuse (cooldown, protected destination) is never counted.
                client.event_hooks.setdefault("request", []).append(lambda request: sent.append(1))
                batch_summary = process_enrichment_batch(
                    jobs=jobs,
                    client=client,
                    delay_seconds=0.5,
                    max_seconds=max_seconds,
                    search_circuit=circuit,
                    rate_limit_guard=guard, coverage=ledger if ledger.planned else None,
                    route="recent-hidden enrichment" if recent_hidden_days is not None else "daily enrichment",
                )

            reason = ("global_rate_limit" if guard.stopped else
                      "time_limit" if batch_summary.stopped_for_time_budget else None)
        finally:
            if ledger.planned:
                report = ledger.finish(budget, reason)
                # Record aggregate counts even on a catchable interruption.
                stage_counts("enrichment", **{
                    f"queue_{unit}_{name}": value for unit in ("postings", "records")
                    for name, value in report[unit].items()
                }, queue_interrupted=int(bool(reason)), queue_search_requests=budget.attempted,
                    queue_duration_ms=report["duration_ms"])
            run_summary.finish(reason=reason, coverage=report, budget=budget, client=client, error=sys.exc_info()[1])

        from src.enrichment.public_search import provider_metrics
        counts = provider_metrics(client)
        tavily_calls = int(counts.get("tavily", {}).get("search_requests", 0))
        serper_calls = int(counts.get("serper", {}).get("search_requests", 0))
        cache_hits = sum(int(provider.get("cache_hits", 0)) for provider in counts.values())
        accounting = dict(getattr(batch_summary, "accounting", {}) or {})
        stage_counts("enrichment", search_tavily=tavily_calls, search_serper=serper_calls,
                     search_duckduckgo=int(counts.get("duckduckgo", {}).get("search_requests", 0)))
        from src.workflow_observability import observe
        def report_fresh():
            from src.run_report import fresh_coverage
            coverage = fresh_coverage(fresh, getattr(batch_summary, "processed_record_keys", ()), ())
            if coverage is not None:
                stage_counts("enrichment", fresh_relevant=coverage.new_relevant, fresh_attempted=coverage.attempted)
        if CURRENT.get() is not None:
            observe(report_fresh)
        circuit_statistics = circuit.summary()
        # Historical circuit.calls counts logical invocations (including cache
        # hits), while the dispatch budget counts actual provider requests.
        circuit_statistics['provider_invocations'] = circuit_statistics.pop('calls_attempted')
        circuit_statistics['budget_deferrals'] = circuit.budget_deferred
        circuit_statistics['provider_unavailable_deferrals'] = circuit.deferred - circuit.budget_deferred
        log_lines.extend(batch_summary.log_lines)
        log_lines.append(
            f"Public search API calls: Tavily={tavily_calls}; "
            f"Serper={serper_calls}; total={budget.attempted}/{budget.maximum}; "
            f"enrichment jobs processed={batch_summary.jobs_processed}"
        )
        unprocessed = max(int(queue_summary["runnable"]) - int(batch_summary.jobs_processed), 0)
        log_lines.append(
            "Budget accounting: "
            f"selected={len(jobs)}; attempted={batch_summary.jobs_processed}; "
            f"external requests={len(sent)}; paid search requests={budget.attempted}/{budget.maximum}; "
            f"search cache hits={cache_hits}; descriptions updated={batch_summary.descriptions_updated}; "
            f"deferred by search budget={accounting.get('paid_search_deferred', 0)}; "
            f"deferred by rate limit={accounting.get('rate_limit_deferred', 0)}; "
            f"genuine failures={report['postings']['unsuccessful'] if report else accounting.get('genuine_failures', 0)}; "
            f"eligible not processed this run={unprocessed}"
        )

        descriptions_updated = batch_summary.descriptions_updated
        run_journal_steps.enrichment_finished(batch_summary, client, budget, sent, accounting)
        if run_summary.data["kind"] == "daily":
            from src.enrichment import jsearch_copies
            with run_journal.in_step("09-google-listings"):
                listings = jsearch_copies.run(resume_hash=resume_hash)
            run_journal_steps.google_listings_finished(listings)
            if listings:
                run_summary.add_google_listings(listings)
                run_summary.add_far_from_home("google_listings", listings.get("far_from_home", 0))
                log_lines.append(jsearch_copies.line(listings))
                descriptions_updated += listings["accepted"]

        rule_matches_refreshed = 0

        if descriptions_updated:
            rule_matches_refreshed = refresh_rule_matches()

        if report:
            # The end-of-run eligible subset can differ from outstanding
            # dispositions (e.g. an unsuccessful lookup is now cooling).
            try:
                remaining = ledger.remaining_eligible(
                    load_jobs_to_enrich(limit=None, minimum_words=minimum_words, source=source,
                                        retry_failed=retry_failed, force=False, resume_hash=resume_hash,
                                        deduplicate=False, inventory_only=True),
                    minimum_words=minimum_words, retry_failed=retry_failed)
            except Exception:
                remaining = None
                if report["status"] == "complete":
                    report["status"] = "incomplete"
            report["remaining_eligible"] = remaining
            if remaining is not None:
                stage_counts("enrichment", queue_due_records=remaining["records"],
                             queue_due_postings=remaining["postings"])
            log_lines.append("Daily queue coverage "
                             + json.dumps({**report, "status": status_text(report)}, sort_keys=True))
        save_run_log("enrichment", log_lines)
        return EnrichmentSummary(
            jobs_selected=len(jobs),
            jobs_processed=batch_summary.jobs_processed,
            eligible_for_enrichment=(
                queue_summary["runnable"]
            ),
            descriptions_updated=descriptions_updated,
            enriched=batch_summary.totals["enriched"],
            blocked=batch_summary.totals["blocked"],
            no_description=batch_summary.totals["no_description"],
            fetch_error=batch_summary.totals["fetch_error"],
            persistence_error=batch_summary.totals.get("persistence_error", 0),
            invalid_url=batch_summary.totals["invalid_url"],
            not_improved=batch_summary.totals["not_improved"],
            policy_skipped=batch_summary.totals.get("policy_skipped", 0),
            fresh_cohort=fresh,
            processed_record_keys=tuple(getattr(batch_summary, "processed_record_keys", ())),
            rule_matches_refreshed=rule_matches_refreshed,
            log_lines=tuple(log_lines),
            never_attempted=queue_summary["fresh_description"],
            previously_attempted=queue_summary["eligible_deferred_retries"],
            needs_official_resolution=(
                queue_summary["employer_verification_pending"]
            ),
            stopped_for_time_budget=(
                batch_summary.stopped_for_time_budget
            ),
            elapsed_seconds=batch_summary.elapsed_seconds,
            queue_statistics=queue_summary,
            search_requests=budget.attempted,
            search_request_limit=budget.maximum,
            search_circuit=circuit_statistics,
            recovery_record_keys=queue_summary.get("recovery_record_keys"),
            source_outcomes=batch_summary.source_outcomes,
            search_cache_hits=cache_hits,
            external_requests=len(sent),
            paid_search_deferred=accounting.get("paid_search_deferred", 0),
            rate_limit_deferred=accounting.get("rate_limit_deferred", 0),
            genuine_failures=(report["postings"]["unsuccessful"] if report else
                              accounting.get("genuine_failures", 0)),
            unprocessed_eligible=unprocessed,
            queue_coverage=report,
            queue_incomplete=int(bool(report and report["status"] != "complete")),
            rate_limit_guard=guard,
            run_summary=run_summary,
        )

    except Exception as error:
        run_journal.error(error, step="03-selection", what="description enrichment stopped", job={})
        print(
            "Description enrichment failed: "
            f"{type(error).__name__}: {error}"
        )
        raise DailyWorkflowError(
            "Job descriptions could not be enriched. Please try again later."
        ) from error


def _scoring_limit_lines(mode, requested, effective, eligible, cap):
    if mode == "all_unscored":
        return (f"Scoring limit: {all_unscored_choice_label(cap)}; eligible unscored after "
                f"ingestion/enrichment: {eligible}; effective limit: {effective}",)
    return (f"Scoring limit: {requested} (explicit selection); effective limit: {effective}",)


def check_missing_after_scoring(record_keys, resume_hash) -> str:
    """The daily run's last step. It reports a problem and never stops the run."""
    try:
        return missing_requirements.check_new_scores(record_keys, resume_hash).line()
    except Exception as error:
        return f"Missing requirements: not checked ({type(error).__name__})."


@waits_for_database(DailyWorkflowError)
def run_missing_requirements_check(jobs, resume_hash) -> missing_requirements.CheckSummary:
    """The Operations button: at most 250 open jobs that were not checked yet."""
    try:
        return missing_requirements.check(jobs, resume_hash)
    except Exception as error:
        if locked_message(error):
            raise
        print(f"Missing requirements check failed: {type(error).__name__}")
        raise DailyWorkflowError("Missing requirements could not be checked. Please try again later.") from error


@waits_for_database(DailyWorkflowError)
def run_job_board_search(resume_hash=None, *, again=False, enabled=None, enrichment_summary=None, tell=lambda text: None):
    """The job board search (src/ats_search), after enrichment and before scoring, or alone with ``again``.

    Pauses and the run summary of this run's enrichment are continued.
    """
    from src.ats_search import run as board_search
    from src.ats_search import settings as board_settings
    run_journal.setting("job board search", bool(again or (board_settings.load().enabled if enabled is None
                                                            else enabled)))
    try:
        with run_journal.in_step("10-job-board-search"):
            report = board_search.run(resume_hash=resume_hash or load_latest_resume_hash(get_model_name()), again=again,
                                      enabled=enabled, guard=getattr(enrichment_summary, "rate_limit_guard", None),
                                      tell=tell)
            run_journal_steps.job_board_finished(report)
        run_journal_steps.duplicates()
    except Exception as error:
        run_journal.error(error, step="10-job-board-search", what="the job board search stopped", job={})
        if locked_message(error):
            raise
        print(f"Job board search failed ({type(error).__name__}).")
        raise DailyWorkflowError(f"The job board search stopped with an error ({type(error).__name__}).") from error
    summary = getattr(enrichment_summary, "run_summary", None)
    if summary is None and report.status == "done":
        summary = RunSummary(kind="job_boards")
    if summary is not None:
        summary.add_job_boards(report.data())
    return report


@waits_for_database(DailyWorkflowError)
@stage("backlog")
def run_unscored_job_backlog(
    resume_hash: str | None,
    limit: int | None,
    minimum_rule_score: int,
    workflow: str = "score_unscored",
    enrichment_summary: EnrichmentSummary | None = None,
    enrichment_limit: int | None = None,
    retry_failed: bool = True,
    recent_hidden_days: int | None = None,
    all_unscored_cap: int | None = None,
) -> UiBacklogSummary:
    """Score a batch. ``limit=None`` means "All unscored (max N)": the eligible
    backlog is counted when scoring starts (after ingestion/enrichment in the
    daily run), capped at N attempts, and a zero queue makes no screening or
    scoring provider requests.

    P16: scoring never starts description enrichment, public search or page
    retrieval. The daily run passes its own enrichment summary; scoring alone
    assesses jobs whose descriptions are already available. ``enrichment_limit``
    and ``retry_failed`` only reproduce the recent-recovery scope when scoring
    runs alone (planning reads only; nothing is fetched or written).
    """
    limit_mode = "all_unscored" if limit is None else "explicit"
    cap = (all_unscored_cap or all_unscored_max_attempts()) if limit is None else None
    selected_option = all_unscored_choice_label(cap) if limit is None else str(limit)
    # One screening budget for the whole workflow, independent of the scoring
    # limit; an invalid setting stops before any enrichment or provider work.
    try:
        screening_budget = ScreeningBudget.from_config()
    except ScreeningConfigurationError as error:
        print(f"Scoring did not start: {error}")
        raise DailyWorkflowError(str(error)) from error
    selected_resume_hash = (
        resume_hash
        or load_latest_resume_hash(
            get_model_name()
        )
    )
    run_id = (
        start_scoring_run(
            resume_hash=selected_resume_hash,
            workflow=workflow,
        )
        if selected_resume_hash
        else None
    )

    observer = CURRENT.get()
    if observer is not None and run_id:
        observer.event("stage_id", stage="scoring", ledger_id=run_id)
    try:
        if enrichment_summary is not None:
            scope = enrichment_summary.recovery_record_keys
        elif recent_hidden_days is not None:
            # The same planner the enrichment stage uses, for its scope only.
            from src.enrich_jobs import DEFAULT_ENRICHMENT_LIMIT
            _, plan_stats = load_daily_enrichment_plan(
                limit=enrichment_limit or DEFAULT_ENRICHMENT_LIMIT, minimum_words=80, retry_failed=retry_failed,
                resume_hash=resume_hash, recent_hidden_days=recent_hidden_days)
            scope = plan_stats.get("recovery_record_keys")
        else:
            scope = None
        if recent_hidden_days is not None and scope is None:
            raise ValueError("Recent recovery requires an explicit record scope")
        eligible_before = None
        if limit is None:
            # Count with the scoring loader itself, after ingestion/enrichment,
            # rather than the stale pre-run session count.
            status = load_scoring_backlog_status(resume_hash, minimum_rule_score, record_keys=scope)
            if status.resume_hash is None:
                raise ValueError("No cached resume profile was found for scoring.")
            eligible_before = status.unscored_candidates
            effective_limit = min(eligible_before, cap)
        else:
            effective_limit = limit
        limit_lines = _scoring_limit_lines(limit_mode, limit, effective_limit, eligible_before, cap)
        run_journal_steps.scoring_settings(limit=effective_limit, cap=cap, screening_limit=screening_budget.limit)
        if effective_limit <= 0:
            summary = BacklogSummary(
                resume_hash=(status.resume_hash if limit is None else selected_resume_hash) or "",
                model_name=get_model_name(), candidates_selected=0,
                already_scored=0, scores_saved=0, jobs_failed=0, gemini_scores_saved=0,
                openai_scores_saved=0, quota_exhausted=False, dbt_was_run=False,
                screening_limit=screening_budget.limit)
            log_lines = ("No eligible unscored jobs; no screening or scoring provider requests were made.",)
        else:
            with run_journal.in_step("11-ai-scoring"):
                summary, log_lines = capture_stdout_lines(
                    score_backlog,
                    resume_hash=resume_hash,
                    limit=effective_limit,
                    minimum_rule_score=minimum_rule_score,
                    **({"record_keys": scope} if scope is not None else {}),
                    screening_budget=screening_budget,
                )
        scoring_attempts = summary.scores_saved + summary.jobs_failed
        try:
            backlog = load_scoring_backlog_status(resume_hash, minimum_rule_score, record_keys=scope)
            remaining, far = backlog.unscored_candidates, backlog.far_from_home
            remaining_keys = backlog.candidate_posting_keys
            far_jobs, title_gap_jobs = backlog.far_jobs, backlog.title_gap_jobs
        except Exception as error:  # Reporting only; never fails a completed run.
            remaining, far, remaining_keys = None, None, None
            far_jobs = title_gap_jobs = ()
            print(f"Remaining backlog count unavailable: {type(error).__name__}")
        screening_attempts = getattr(summary, "screening_attempts", 0)
        screening_saved = getattr(summary, "screening_decisions_saved", 0)
        outcome_lines = (
            screening_status_line(screening_budget.limit, screening_attempts, screening_saved),
            f"Jobs selected for full scoring: {summary.candidates_selected}",
            f"Scoring attempts: {scoring_attempts} (saved {summary.scores_saved}, failed "
            f"{summary.jobs_failed}, skipped {getattr(summary, 'jobs_skipped', 0)}); "
            f"remaining eligible unscored: {'unknown' if remaining is None else remaining}",
        )
        run_journal_steps.scoring_finished(summary, limit_lines, remaining=remaining, far=far, eligible=eligible_before,
                                           cap=cap if limit_mode == "all_unscored" else None,
                                           remaining_keys=remaining_keys, far_jobs=far_jobs,
                                           title_gap_jobs=title_gap_jobs)
        try:
            if run_journal.current() is not None:
                from src.repositories import recommendation_repository
                run_journal_steps.residency_closed(recommendation_repository.load_residency_closed_jobs())
        except Exception as error:  # Reporting only (J-32).
            print(f"Residency list unavailable: {type(error).__name__}")
        if far is not None:
            outcome_lines += (f"Not scored because they are far from home: {far}",)
            if (summary_file := getattr(enrichment_summary, "run_summary", None)) is not None:
                summary_file.add_far_from_home("scoring", far)
        if limit_mode == "all_unscored" and remaining:
            outcome_lines += (f"Stopped at the all-unscored cap of {cap}; {remaining} eligible "
                              "jobs remain for a later run. The backlog is not fully drained.",)
        log_lines = limit_lines + tuple(log_lines) + outcome_lines
        from src.run_report import build_run_report
        # Scoring alone attempted no enrichment; the report says so (zero attempts).
        run_report = build_run_report(enrichment_summary, newly_scored=summary.scores_saved,
                                      scored_record_keys=getattr(summary, "saved_record_keys", ()))
        def report_scored_cohort():
            keys = set(getattr(summary, "saved_record_keys", ()))
            if len(keys) == summary.scores_saved:
                observer.scored_keys = keys
            fresh = run_report.fresh
            stage_counts("backlog", **({"remaining_eligible": remaining} if remaining is not None else {}),
                         **({"fresh_relevant": fresh.new_relevant, "fresh_attempted": fresh.attempted,
                             "fresh_scored": fresh.scored} if fresh is not None else {}))
        if observer is not None and observer.health == "available":
            from src.workflow_observability import observe
            observe(report_scored_cohort)
        enrichment_log_lines = () if enrichment_summary is None else (
            (
                "Description enrichment",
                f"Jobs selected: {enrichment_summary.jobs_selected}",
                f"Jobs processed: {enrichment_summary.jobs_processed}",
                (
                    "Eligible for enrichment: "
                    f"{enrichment_summary.eligible_for_enrichment}"
                ),
                f"Never attempted: {enrichment_summary.never_attempted}",
                (
                    "Needs official lookup: "
                    f"{enrichment_summary.needs_official_resolution}"
                ),
                f"Descriptions updated: {enrichment_summary.descriptions_updated}",
                f"Pages blocked: {enrichment_summary.blocked}",
                f"No description found: {enrichment_summary.no_description}",
                f"Fetch errors: {enrichment_summary.fetch_error}",
                f"Persistence errors: {enrichment_summary.persistence_error}",
                f"Not improved: {enrichment_summary.not_improved}",
                "",
            )
            + enrichment_summary.log_lines
            + ("",)
        )
        if workflow == "ingest_enrich_score":
            with run_journal.in_step("12-missing-requirements"):
                missing_line = check_missing_after_scoring(
                    getattr(summary, "saved_record_keys", ()), summary.resume_hash)
                run_journal.step_note(missing_line)
            log_lines += (missing_line,)
        combined_log_lines = (
            enrichment_log_lines
            + ("AI scoring",)
            + log_lines
            + ("",)
            + run_report.lines()
        )
        save_run_log("scoring", combined_log_lines)

        result = UiBacklogSummary(
            resume_hash=summary.resume_hash,
            model_name=summary.model_name,
            candidates_selected=summary.candidates_selected,
            already_scored=summary.already_scored,
            scores_saved=summary.scores_saved,
            jobs_failed=summary.jobs_failed,
            gemini_scores_saved=summary.gemini_scores_saved,
            openai_scores_saved=summary.openai_scores_saved,
            quota_exhausted=summary.quota_exhausted,
            dbt_was_run=summary.dbt_was_run,
            log_lines=combined_log_lines,
            enrichment_jobs_processed=(enrichment_summary.jobs_processed
                                       if enrichment_summary is not None else 0),
            jobs_skipped=getattr(summary, "jobs_skipped", 0),
            screening_failures=getattr(summary, "screening_failures", 0),
            recovery_record_keys=scope,
            limit_mode=limit_mode,
            effective_limit=effective_limit,
            eligible_before_scoring=eligible_before,
            scoring_attempts=scoring_attempts,
            remaining_eligible=remaining,
            selected_option=selected_option,
            screening_limit=screening_budget.limit,
            screening_attempts=screening_attempts,
            screening_decisions_saved=screening_saved,
            run_report=run_report.as_dict(),
        )

        if run_id:
            finish_scoring_run(
                run_id,
                status="completed",
                model_name=summary.model_name,
                candidates_selected=summary.candidates_selected,
                already_scored=summary.already_scored,
                scores_saved=summary.scores_saved,
                jobs_failed=summary.jobs_failed,
                gemini_scores_saved=summary.gemini_scores_saved,
                openai_scores_saved=summary.openai_scores_saved,
                quota_exhausted=summary.quota_exhausted,
                log_lines=combined_log_lines,
            )

        return result

    except Exception as error:
        run_journal.error(error, step="11-ai-scoring", what="scoring stopped", job={})
        if run_id:
            finish_scoring_run(
                run_id,
                status="failed",
                model_name=get_model_name(),
                candidates_selected=0,
                already_scored=0,
                scores_saved=0,
                jobs_failed=0,
                gemini_scores_saved=0,
                openai_scores_saved=0,
                quota_exhausted=False,
                log_lines=(
                    "Scoring workflow failed before completion.",
                ),
            )

        print(
            "Backlog scoring failed: "
            f"{type(error).__name__}: {error}"
        )
        raise DailyWorkflowError(
            "Unscored jobs could not be scored. Please try again later."
        ) from error


@database_kept_open()
def load_scoring_backlog_status(
    resume_hash: str | None,
    minimum_rule_score: int,
    record_keys: tuple[str, ...] | None = None,
) -> ScoringBacklogStatus:
    model_name = get_model_name()
    selected_resume_hash = resume_hash or load_latest_resume_hash(
        model_name=model_name,
    )

    from src.candidate_assessments import latest_candidate_resume
    from src import database
    if selected_resume_hash:
        with database.get_connection() as connection:
            selected_resume_hash = latest_candidate_resume(connection, selected_resume_hash)

    if selected_resume_hash is None:
        return ScoringBacklogStatus(
            resume_hash=None,
            cached_scores=0,
            unscored_candidates=0,
        )

    # The existing count helper ultimately counts this exact list. Keep its
    # scope membership so NEW→Applied/Removed can update the session count
    # without rebuilding candidates on every status interaction.
    skipped = {}
    candidates = load_candidate_jobs(
        skipped=skipped, resume_hash=selected_resume_hash, model_name=model_name, limit=100000,
        minimum_rule_score=minimum_rule_score, prompt_version=MATCHER_PROMPT_VERSION,
        reuse_any_model=True,
        **({"record_keys": record_keys} if record_keys is not None else {}),
    )
    return ScoringBacklogStatus(
        resume_hash=selected_resume_hash,
        cached_scores=count_cached_canonical_scores(
            resume_hash=selected_resume_hash,
            model_name=model_name,
            prompt_version=MATCHER_PROMPT_VERSION,
            reuse_any_model=True,
        ),
        unscored_candidates=len(candidates),
        candidate_posting_keys=tuple(job['exact_posting_key'] for job in candidates),
        far_from_home=skipped.get("far_from_home", 0),
        far_jobs=tuple(skipped.get("far_from_home_jobs", ())),
        title_gap_jobs=tuple(skipped.get("title_gap_jobs", ())),
    )
