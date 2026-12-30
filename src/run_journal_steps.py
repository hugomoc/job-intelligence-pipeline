"""Plain-words lines for each step of a run, from what the code already records (J-07).

Called where the work happens; every function here is reporting only and never raises: a problem is
noted in the run's log problems and the run goes on with the same decisions.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src import run_journal as rj

step = rj.in_step

COMPANY, ATS, SEARCH, ALERT, COPIES = "04-company-site", "05-ats", "06-web-search", "07-alert-link", "08-other-copies"
SUCCESS = {"enriched", "FOUND_VERIFIED", "MATCHED_UNVERIFIED", "accepted", "found"}
SKIP_WORDS = ("skipped", "withheld", "waiting", "policy_skipped", "rate_limit_deferred", "not_improved",
              "alert_not_requested", "OFFICIAL_SEARCH_DEFERRED", "SEARCH_DEFERRED")
STATUS_WORDS = {
    "FOUND_VERIFIED": "verified posting found", "MATCHED_UNVERIFIED": "matching posting found (not verified)",
    "AMBIGUOUS": "several postings matched equally well", "OFFICIAL_AMBIGUOUS": "several postings matched equally well",
    "NOT_FOUND": "no matching posting", "OFFICIAL_NOT_FOUND": "no matching posting",
    "INSUFFICIENT_IDENTITY": "a posting was found but it could not be shown to be this job",
    "OFFICIAL_INSUFFICIENT_IDENTITY": "a posting was found but it could not be shown to be this job",
    "SEARCH_DEFERRED": "postponed", "OFFICIAL_SEARCH_DEFERRED": "postponed",
    "BLOCKED": "blocked", "OFFICIAL_BLOCKED": "blocked", "ERROR": "error", "OFFICIAL_ERROR": "error",
    "enriched": "description read", "blocked": "the site blocked the page", "no_description": "no description on the page",
    "fetch_error": "the page could not be read", "invalid_url": "the link is not valid", "not_improved":
    "read, but no better than the saved description", "policy_skipped": "not opened: protected link",
    "rate_limit_deferred": "not requested: the site limited us", "resolution_rejected":
    "read, but it is not this job", "alert_not_requested": "not requested yet", "inconclusive": "no result",
    "none": "none found", "skipped_unproven_link": "not read: the saved link may open a different job",
    "withheld_public_search_not_completed": "not read yet: it waits until the search is done",
    "waiting for the search limit": "waiting for the search limit",
}


def _words(status) -> str:
    text = str(status or "inconclusive")
    if text.startswith("copy_"):
        return f"description read from a copy on {text[5:].replace('_', ' ').title()}"
    return STATUS_WORDS.get(text, text.replace("_", " "))


def _outcome(status) -> str:
    text = str(status or "")
    if text in SUCCESS or text.startswith("copy_"):
        return rj.SUCCEEDED
    if any(word.casefold() in text.casefold() for word in SKIP_WORDS):
        return rj.SKIPPED
    return rj.FAILED


def step_for_url(url) -> str:
    try:
        from src.enrichment.official_job_resolver import ats_type_for_url
        return ATS if url and ats_type_for_url(str(url)) else COMPANY
    except Exception:
        return COMPANY


def link(url) -> str:
    return rj.safe_link(url) if url else "(no link)"


# --- Real-time lines -----------------------------------------------------------------------------

def page(entry: dict) -> None:
    """One request for a page (retrieval_diagnostics.record): address, answer and identity check."""
    def write():
        method = entry.get("method")
        url, final = entry.get("candidate_url"), entry.get("final_url")
        if method == "policy":
            rj.note(f"Not opened {link(url)}: a protected or tracking link is never opened.")
            return
        if method == "cooldown_skip":
            rj.note(f"Not requested {link(url)}: the site limited us earlier and its pause is still on.")
            return
        if method == "none":
            rj.note(f"Not read {link(url)}: {entry.get('note') or entry.get('fetch_status') or 'skipped'}.")
            return
        answer = [f"HTTP {entry['http_status']}" if entry.get("http_status") else "no answer",
                  _words(entry.get("fetch_status"))]
        if entry.get("word_count"):
            answer.append(f"{entry['word_count']} words")
        if entry.get("description_quality") not in (None, "", "not evaluated"):
            answer.append(f"description {entry['description_quality']}")
        if entry.get("identity") not in (None, "not evaluated"):
            answer.append(f"identity {entry['identity']}")
        if entry.get("failure") not in (None, "", "none"):
            answer.append(f"failure: {entry['failure']}")
        moved = f" (it led to {link(final)})" if final and final != url else ""
        rj.note(f"Opened {link(url)}{moved}: " + "; ".join(str(part) for part in answer) + ".")
    rj.guarded(write)


def listing(entry: dict) -> None:
    rj.guarded(lambda: rj.note(
        f"Asked the job list {link(entry.get('candidate_url'))}: "
        f"{'HTTP ' + str(entry['http_status']) if entry.get('http_status') else 'no answer'}, "
        f"{str(entry.get('outcome') or '').replace('_', ' ')}, {entry.get('candidates_found', 0)} postings found."))


def search(job, *, provider, query, decisions, result_count, cache_hit, error_category) -> None:
    """One search and what became of each result."""
    def write():
        with step(SEARCH):
            if error_category:
                rj.note(f"Searched {provider} for \"{query}\": it failed ({str(error_category).replace('_', ' ')}).")
            else:
                rj.note(f"Searched {provider} for \"{query}\": {result_count} results"
                        + (", the saved answer of this run was used (no new request)" if cache_hit else "") + ".")
            for decision in decisions:
                url = str(decision.get("url") or "").replace("[:]//", "://")
                if decision.get("selected_for_verification"):
                    rj.note(f"Result {link(url)}: used, it is checked next.")
                else:
                    rj.note(f"Result {link(url)}: not used ({str(decision.get('reason') or '').replace('_', ' ')}).")
    rj.guarded(write)


def employer_trace(event: dict) -> None:
    def write():
        reason = str(event.get("reason") or "").replace("_", " ")
        detail = str(event.get("detail") or "").replace("_", " ")
        status = f"HTTP {event['http_status']}" if event.get("http_status") else ""
        found = f"{event['candidates_found']} postings found" if event.get("candidates_found") is not None else ""
        words = "; ".join(part for part in (status, reason, detail, found) if part)
        verb = "Opened" if event.get("http_status") or event.get("method") else "Checked"
        where = {ATS: "Job site", SEARCH: "Search lead"}.get(rj.current_step(COMPANY), "Company site")
        rj.note(f"{where}: {verb} {link(event.get('url'))}" + (f": {words}." if words else "."))
    rj.guarded(write)


def diagnostic(job, detail: dict) -> None:
    """A line from the recorder's own diagnostics (workflow_diagnostics.emit), in plain words."""
    def write():
        kind = detail.get("kind")
        if kind == "Candidate":
            if detail.get("match_to_original") == "unavailable":
                return                       # not compared: the "Opened" line of the same page says why
            checks = ", ".join(f"{name} {detail[key]}" for name, key in (
                ("title", "title_check"), ("company", "company_check"), ("place", "location_check"),
                ("occupation", "occupation_check")) if detail.get(key) not in (None, "unavailable"))
            verdict = {"passed": "it is this job", "failed": "it is not shown to be this job"}.get(
                detail.get("match_to_original"), "not compared")
            rj.note(f"Checked {link(detail.get('final_url') or detail.get('url'))}: {verdict}"
                    + (f" ({checks})" if checks else "") + (f"; {detail['reason']}" if detail.get("reason") else "")
                    + ".", job=job)
        elif kind == "Ownership":
            rj.note(f"Employer ownership {detail.get('outcome') or 'not checked'}: {detail.get('reason') or ''}"
                    + (f" (via {link(detail.get('url'))})" if detail.get("url") else "") + ".", job=job)
        elif kind == "Selection":
            rj.note(f"Choice among the postings found: {_words(detail.get('outcome'))}; {detail.get('reason') or ''}.",
                    job=job)
        elif kind == "Ranking":
            rj.note(f"Ranked {detail.get('rank')}: {link(detail.get('url'))} (confidence "
                    f"{detail.get('confidence')}{', can be verified' if detail.get('official_eligible') else ''}).",
                    job=job)
    if job and job.get("record_key"):
        rj.guarded(write)


def pause(host, *, guard, basis) -> None:
    """A site answered "too many requests": it is paused. Everything is read here, inside ``guarded``."""
    def write():
        if guard is None:
            name, until, reason = "LinkedIn", "the end of the LinkedIn pause", basis
        else:
            from src.enrichment.official_job_resolver import ats_type_for_url
            name = ats_type_for_url(f"https://{host}/") or "website"
            until, reason = guard.paused_until(host), guard._basis.get(host, basis)
        rj.note(f"Pause: {host} ({name}) limited us (HTTP 429); no request to it until {until} ({reason}). "
                "Other sites go on.")
    rj.guarded(write)


# --- Stage results ---------------------------------------------------------------------------------

STAGE_STEPS = {"second_search": SEARCH, "known_ats_posting": ATS, "original_alert": ALERT, "public_search": SEARCH,
               "company_page": COMPANY, "readable_copy": COPIES, "guessed_boards_skipped": ATS}
STAGE_WORDS = {"second_search": "One more search", "known_ats_posting": "The alert's own posting on the job site",
               "original_alert": "The alert's own page", "public_search": "Web search",
               "company_page": "The company's own page (text only)", "readable_copy": "A readable copy"}


def trace(job, stage: str, outcome) -> None:
    """``trace_stage`` of enrich_jobs: each stage's result, in its own step's file."""
    def write():
        if stage == "guessed_boards_skipped":
            rj.note(f"Guessed job site(s) not checked because they limited us: {outcome}. Recovery went on without "
                    "them; this is never the main reason.", step=ATS, job=job)
            return
        if stage == "paused_hosts":
            rj.note(f"Waiting for site(s) that limited us: {outcome}. The job is put off, not failed.", job=job)
            return
        if stage == "known_verified_posting":
            code = step_for_url(job.get("official_job_url"))
            rj.result(f"The saved verified posting, read again: {_words(outcome)}.", _outcome(outcome), step=code,
                      job=job)
            return
        code = STAGE_STEPS.get(stage)
        if code is None:          # employer_careers_and_ats: the company site and job sites write their own
            return
        rj.result(f"{STAGE_WORDS.get(stage, stage)}: {_words(outcome)}.", _outcome(outcome), step=code, job=job)
    rj.guarded(write)


def tier_result(job, code: str, result, *, looked: bool, what: str) -> None:
    """The result of the company site (04) or the job sites (05) for this job."""
    def write():
        if not looked:
            rj.result(f"{what}: nothing to read, no posting address was found.", rj.FAILED, step=code, job=job)
            return
        status = getattr(result, "status", None)
        reason = getattr(result, "official_url_validation_reason", None)
        text = f"{what}: {_words(status) if status else 'no matching posting'}"
        if reason and status not in ("FOUND_VERIFIED",):
            text += f" ({reason})"
        rj.result(text + ".", _outcome(status) if status else rj.FAILED, step=code, job=job)
    rj.guarded(write)


FOUND_BY = {"search": SEARCH, "source_redirect": ALERT, "employer": COMPANY}


def description_found(job, candidate, resolution=None) -> None:
    """A description was kept for saving. Its step: the one that found it (the posting's finder, when a
    posting found earlier gives the text), else the step working now."""
    def write():
        from src.description_quality import assess_description_quality
        journal = rj.current()
        if journal is None:
            return
        complete = assess_description_quality(getattr(candidate, "description", "")).full_jd
        source = getattr(resolution, "official_url_source", None)
        code = (FOUND_BY.get(source) or step_for_url(getattr(resolution, "official_job_url", None)
                                                     or getattr(candidate, "final_url", None))
                if resolution is not None else rj._STEP.get() or step_for_url(getattr(candidate, "final_url", None)))
        journal.description_step[str(job.get("record_key"))] = code
        rj.note(f"Description found here: {getattr(candidate, 'word_count', 0)} words, "
                f"{'complete' if complete else 'partial'}; it is saved when this job's work ends.", step=code, job=job)
    rj.guarded(write)


# --- The end of one job's enrichment ---------------------------------------------------------------

def _group(job) -> str:
    return str(job.get("job_group") or job.get("application_status_group") or job.get("exact_posting_key")
               or job.get("record_key"))


def _host(url) -> str:
    from urllib.parse import urlsplit
    try:
        return urlsplit(str(url or "")).hostname or ""
    except ValueError:
        return ""


def _identity_reason(text: str, objective: str) -> rj.Reason | None:
    lowered = text.casefold()
    if "ownership" in lowered:
        return rj.Reason(rj.OWNERSHIP, text, objective)
    if "supported specific posting" in lowered or "unsupported" in lowered or "identity/provenance" in lowered:
        return rj.Reason(rj.UNSUPPORTED, text, objective)
    if any(word in lowered for word in ("title mismatch", "company mismatch", "location", "geograph", "not this job",
                                        "different job", "occupation")):
        return rj.Reason(rj.MISMATCH, text, objective)
    return None


def _status_reason(status, why, objective="any") -> rj.Reason | None:
    status = str(status or "").replace("OFFICIAL_", "")
    why = str(why or "")
    if why.startswith("guessed job board not checked"):
        if status == "SEARCH_DEFERRED":
            return rj.Reason(rj.GUESSED_SKIPPED, why.split(":", 1)[-1].strip(), objective)
        why = ""                                   # a contributing reason of its own, never this one's detail
    if status == "NOT_FOUND":
        return _identity_reason(why, objective) or rj.Reason(rj.SEARCH_NO_MATCH, why, objective)
    if status == "AMBIGUOUS":
        return rj.Reason(rj.AMBIGUOUS, "", objective)
    if status == "INSUFFICIENT_IDENTITY":
        return _identity_reason(why, objective) or rj.Reason(rj.MISMATCH, why, objective)
    if status == "SEARCH_DEFERRED":
        from src.enrichment.official_job_resolver import paid_search_budget_deferral
        if paid_search_budget_deferral("OFFICIAL_SEARCH_DEFERRED", why):
            return rj.Reason(rj.SEARCH_LIMIT, "", objective)
        return rj.Reason(rj.SEARCH_PROVIDER, why, objective)
    if status in ("BLOCKED", "ERROR"):
        return rj.Reason(rj.SEARCH_PROVIDER, why, objective)
    return None


def _alert_reason(job, result) -> rj.Reason | None:
    if result is None:
        return None
    status, http = getattr(result, "status", None), getattr(result, "http_status", None)
    host = _host(getattr(result, "final_url", None) or job.get("apply_url"))
    if status == "policy_skipped":
        return rj.Reason(rj.PROTECTED_LINK, host, "description")
    if status == "blocked":
        return rj.Reason(rj.PAGE_BLOCKED, f"{host}, HTTP {http}" if http else host, "description")
    if status == "rate_limit_deferred":
        return rj.Reason(rj.SITE_RATE_LIMITED, host, "description")
    if status == "fetch_error" and http in (404, 410):
        return rj.Reason(rj.CLOSED, f"the alert page is gone, HTTP {http}", "description")
    if status in ("no_description", "fetch_error", "invalid_url"):
        return rj.Reason(rj.UNREADABLE, f"{host}" + (f", HTTP {http}" if http else ""), "description")
    if status == "resolution_rejected":
        return rj.Reason(rj.MISMATCH, "the alert page shows another job or company", "description")
    return None


def enrichment_done(job, processed, saved, stored_status, *, persistence_error=None, deferred_by_budget=False,
                    host_paused=False, source_cooldown=False, search_interrupted=False) -> None:
    """The four results of one job after its enrichment, its reasons, the counters and the save line."""
    def write():
        from src.description_quality import assess_description_quality
        from src.enrichment.closed_notice import CLOSED as CLOSED_STATE
        from src.enrichment.retrieval_policy import unsafe_alert_link
        journal = rj.current()
        if journal is None:
            return
        key = str(job.get("record_key"))
        official = getattr(processed, "official_resolution", None)
        official_status = getattr(official, "status", None)
        why = str(getattr(official, "official_url_validation_reason", None) or "")
        result = getattr(processed, "result", None)
        pending = getattr(processed, "pending_description", None)
        updated = bool(saved and saved.description_updated)
        reasons = []

        # Description.
        if updated and pending is not None:
            complete = assess_description_quality(pending.description).full_jd
            description = "complete" if complete else "partial"
        else:
            description = {"FULL_JD": "complete", "PARTIAL_JD": "partial"}.get(job.get("description_state"), "missing")
        deferred = (deferred_by_budget or host_paused or source_cooldown or search_interrupted
                    or stored_status == "alert_not_requested")
        if description != "complete" and deferred:
            description = "deferred"
        source_step = journal.description_step.pop(key, None)
        if updated and source_step is None:
            source_step = step_for_url(getattr(getattr(processed, "official_resolution", None), "official_job_url",
                                               None) or getattr(pending, "final_url", None))
        # Application link.
        previous = str(job.get("official_url_status") or "")
        if (saved and saved.newly_verified) or (previous == "FOUND_VERIFIED" and official_status in (None, "FOUND_VERIFIED")):
            link_result = "verified"
        elif (saved and saved.newly_matched) or previous == "MATCHED_UNVERIFIED" or (
                saved and official_status == "MATCHED_UNVERIFIED"):
            link_result = "matched but not verified"
        elif not job.get("apply_url"):
            link_result = "unavailable"
        elif unsafe_alert_link(job):
            link_result = "protected"
        else:
            link_result = "permitted original alert"
        # Posting.
        pages = [page for _, page in job.get("opened_job_pages") or ()]
        own = [page for page in (result, getattr(official, "description_result", None)) if page is not None]
        if any(getattr(page, "page_state", None) == CLOSED_STATE for page in (*pages, *own)):
            posting = "closed"
            reasons.append(rj.Reason(rj.CLOSED, "the posting's own page says so", "any"))
        elif any(getattr(page, "status", None) == "enriched" for page in own):
            posting = "open"
        else:
            posting = rj.NOT_CHECKED
        # Reasons.
        if deferred_by_budget:
            reasons.append(rj.Reason(rj.SEARCH_LIMIT, "the paid search waits for the next run", "any"))
        if host_paused:
            reasons.append(rj.Reason(rj.SITE_RATE_LIMITED, ", ".join(job.get("paused_hosts") or ()), "any"))
        if source_cooldown:
            reasons.append(rj.Reason(rj.SITE_RATE_LIMITED, "LinkedIn pause", "description"))
        if search_interrupted:
            reasons.append(rj.Reason(rj.SEARCH_PROVIDER, str(job.get("public_search_interruption") or ""), "any"))
        if job.get("skipped_guesses"):
            reasons.append(rj.Reason(rj.GUESSED_SKIPPED, ", ".join(job["skipped_guesses"]), "any"))
        if "guessed job board not checked" in why:
            reasons.append(rj.Reason(rj.GUESSED_SKIPPED, why.split(":", 1)[-1].strip(), "any"))
        stages = dict(job.get("recovery_trace") or ())
        if (alert := _alert_reason(job, result)) is not None:
            if "original_alert" not in stages and "known_ats_posting" not in stages:
                alert.detail += ("; " if alert.detail else "") + "earlier answer, not asked again"
            reasons.append(alert)
        if stages.get("original_alert") == "skipped_unproven_link":
            reasons.append(rj.Reason(rj.UNSUPPORTED, "the saved alert link may open a different job", "description"))
        for name in ("employer_careers_and_ats", "employer_ats", "public_search", "second_search"):
            if name in stages and (found := _status_reason(stages[name], why if name == "public_search" else "")):
                reasons.append(found)
        if official_status and (found := _status_reason(official_status, why)):
            reasons.append(found)
        searched = "public_search" in stages or "second_search" in stages
        if not searched and link_result not in ("verified", "matched but not verified") and not deferred:
            resolved_at = job.get("official_url_resolved_at")
            moment = _as_time(resolved_at)
            if previous and moment is not None:
                from src.enrich_jobs import OFFICIAL_RETRY_COOLDOWN_DAYS
                reasons.append(rj.Reason(rj.SEARCH_REUSED, f"search of {moment.astimezone():%Y-%m-%d}: "
                                                            f"{_words(previous)}", "any"))
                if not job.get("needs_official_resolution"):
                    reasons.append(rj.Reason(rj.RETRY_WAIT, f"next search after "
                                             f"{(moment + timedelta(days=OFFICIAL_RETRY_COOLDOWN_DAYS)).astimezone():%Y-%m-%d}",
                                             "any"))
        if persistence_error is not None:
            reasons.append(rj.Reason(rj.SAVE_REFUSED, f"{type(persistence_error).__name__}: {persistence_error}", "any"))
        journal.set_results(job, description=description, link=link_result, posting=posting,
                            description_from=rj.BY_CODE[source_step].title if updated and source_step in rj.BY_CODE
                            else None, reasons=reasons)
        # The save, in the file of the step the description came from.
        code = source_step or journal.last_step.get(key, ALERT)
        if persistence_error is not None:
            journal.error(code, persistence_error, job=job, what="saving this job's result (prior state kept)")
        elif updated:
            before = {"FULL_JD": "a complete", "PARTIAL_JD": "a partial"}.get(job.get("description_state"))
            rj.note(f"Description saved: {description}, {getattr(pending, 'word_count', 0)} words"
                    + (f"; it replaced {before} description." if before else "."), step=code, job=job)
        # Counters (copies of one job count once where the definition says so).
        journal.count("descriptions_updated", int(updated))
        journal.count("made_complete", int(bool(saved and saved.newly_recovered_complete)))
        group = _group(job)
        if saved and saved.newly_recovered_complete:
            journal.count("newly_recovered_complete", unit=group)
        if saved and saved.newly_verified:
            journal.count("newly_verified", unit=group)
        if saved and saved.newly_matched:
            journal.count("newly_matched", unit=group)
    rj.guarded(write)


def _as_time(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        moment = datetime.fromisoformat(str(value))
        return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def enrichment_counters_measured() -> None:
    for name in ("descriptions_updated", "made_complete", "newly_recovered_complete", "newly_verified",
                 "newly_matched"):
        rj.count(name, 0)


def turn(job, index: int, total: int) -> None:
    """Its turn in this run's queue (03-selection); a job taken without the planner is noted as taken."""
    def write():
        journal = rj.current()
        if journal is None:
            return
        kind = str(job.get("daily_queue_kind") or "").replace("_", " ")
        text = f"Turn {index} of {total}: work on this job starts" + (f" ({kind})" if kind else "") + "."
        if str(job.get("record_key")) in journal.steps["03-selection"].results:
            rj.note(text, step="03-selection", job=job)
        else:
            rj.result(text, rj.SUCCEEDED, step="03-selection", job=job)
    rj.guarded(write)


def processing_failed(job, error) -> None:
    def write():
        journal = rj.current()
        if journal is not None:
            code = journal.last_step.get(str(job.get("record_key")), "03-selection")
            journal.error(code, error, job=job, what="processing this job (its prior state is kept)")
    rj.guarded(write)


def company_page_unused(job, page) -> None:
    rj.guarded(lambda: rj.result(
        "The company's own page (text only): " + ("nothing usable was found." if page is None else
                                                    f"{_words(getattr(page, 'status', None))}, not used."),
        rj.FAILED, step=COMPANY, job=job))


class Watched(list):
    """A job's run-local record list that also writes each new entry to the run's step files at once.

    It behaves as a plain list for every reader; adding an entry only adds a log line (J-07)."""

    def __init__(self, writer, job):
        super().__init__()
        self._writer, self._job = writer, job

    def append(self, item) -> None:
        super().append(item)
        writer, job = self._writer, self._job
        rj.guarded(lambda: writer(job, item))

    def extend(self, items) -> None:
        for item in items:
            self.append(item)

    def __deepcopy__(self, memo):
        from copy import deepcopy
        return [deepcopy(item, memo) for item in self]

    def __reduce__(self):
        return (list, (list(self),))


def _page_entry(job, entry) -> None:
    if not isinstance(entry, dict):
        return
    if entry.get("method") == "ats_listing_api":
        listing(entry)
    else:
        page(entry)


def _search_event(job, event) -> None:
    if isinstance(event, dict):
        search(job, provider=event.get("provider"), query=event.get("query"), decisions=event.get("returned_urls") or (),
               result_count=event.get("search_results", 0), cache_hit=event.get("cache_hit"),
               error_category=event.get("error_category"))


def _employer_event(job, event) -> None:
    if isinstance(event, dict):
        employer_trace(event)


def watch(job) -> None:
    """Give a job's record lists the run-log writers (only while a run is recorded)."""
    if rj.current() is None:
        return
    job["retrieval_diagnostics"] = Watched(_page_entry, job)
    job["public_search_diagnostics"] = Watched(_search_event, job)
    job["employer_discovery_trace"] = Watched(_employer_event, job)


# --- 02-duplicates, 03-selection and the end of enrichment -----------------------------------------

MATCH_WORDS = {"url": "the same posting address", "title": "the same company, title and place",
               "card": "the same job card"}


def duplicates() -> None:
    """Copies joined since the run started, read once from the stored groups (one query, not one per job)."""
    def write():
        journal = rj.current()
        if journal is None:
            return
        from src import database
        with database.get_connection() as connection:
            if not database.table_exists(connection, "job_groups"):
                rj.step_note("Copies of one job are not grouped in this database yet.", step="02-duplicates")
                return
            rows = connection.execute(
                """SELECT g.record_key, r.title, r.company_name, r.source, g.match_reason, g.similarity,
                          g.matched_record_key, m.title, m.company_name, g.detail
                   FROM job_groups g JOIN raw_jobs r ON r.record_key = g.record_key
                   LEFT JOIN raw_jobs m ON m.record_key = g.matched_record_key
                   WHERE g.match_reason IS NOT NULL AND g.matched_at >= ?
                   ORDER BY g.matched_at, g.record_key""", [journal.started]).fetchall()
        rj.count("duplicate_records_grouped", 0)
        new = [row for row in rows if row[0] not in journal.joined]
        for key, title, company, source, reason, similarity, other, other_title, other_company, detail in new:
            journal.joined.add(key)
            job = dict(record_key=key, title=title, company_name=company, source=source)
            why = MATCH_WORDS.get(str(reason), str(reason or "").replace("_", " "))
            text = (f"Joined with {other_title or 'another copy'} | {other_company or ''} (record {str(other or '')[:12]}): "
                    f"{why}" + (f", similarity {similarity:.2f}" if isinstance(similarity, (int, float)) else "")
                    + (f"; {detail}" if detail else "") + ".")
            journal.result("02-duplicates", job, rj.SUCCEEDED, text)
            journal.count("duplicate_records_grouped", 1, unit=key)
        rj.step_note(f"Copies joined since the run started: {len(new)} new, {len(journal.joined)} in all.",
                     step="02-duplicates")
    rj.guarded(write)


def selection(decisions, stats, *, limit, search_limit) -> None:
    def write():
        journal = rj.current()
        if journal is None:
            return
        chosen = sum(1 for _, picked, _ in decisions if picked)
        rj.step_note(f"Jobs in the queue: {stats.get('inventory', 0)}; chosen for this run: {chosen}; left out: "
                     f"{len(decisions) - chosen}. Batch limit: {limit if limit is not None else 'none'}; "
                     f"search limit: {search_limit}.", step="03-selection")
        reasons = {}
        for job, picked, reason in decisions:
            journal.result("03-selection", job, rj.SUCCEEDED if picked else rj.SKIPPED,
                           ("Chosen: " if picked else "Left out: ") + reason + ".")
            if not picked:
                head = reason.split(":")[0].split(";")[0]
                reasons[head] = reasons.get(head, 0) + 1
        for reason, total in sorted(reasons.items(), key=lambda item: -item[1]):
            rj.step_note(f"Left out, {reason}: {total}.", step="03-selection")
    rj.guarded(write)


def enrichment_finished(batch, client, budget, sent, accounting) -> None:
    """Totals of the per-job work (04-08), the pauses and the searches not made, in 14-finish and 06."""
    def write():
        journal = rj.current()
        if journal is None:
            return
        not_sent = int(accounting.get("paid_search_deferred", 0) or 0)
        if not_sent:
            rj.step_note(f"Searches not made because the search limit of {budget.maximum} was used up: {not_sent} "
                         "job(s) wait for the next run (not failed).", step=SEARCH)
            journal.provider("search limit", "search", not_sent=not_sent)
        rj.step_note(f"Requests to pages and sites in the description steps: {len(sent)}; paid searches "
                     f"{budget.attempted} of {budget.maximum}.", step="14-finish")
        guard = getattr(batch, "rate_limit_guard", None) or getattr(client, "_rate_limit_guard", None)
        for line in (batch.log_lines or ()):
            if line.startswith(("Rate-limited host", "LinkedIn rate-limit cooldown", "Source recovery outcomes",
                                "Stopping enrichment", "Automatic handled-posting skips")):
                rj.step_note(line, step="14-finish")
        del guard
    rj.guarded(write)


def google_listings_finished(report) -> None:
    def write():
        if report is None:
            rj.step_note("Google job listings (JSearch) were not asked: no key is set.", step="09-google-listings")
            return
        rejected = "; ".join(f"{why}: {count}" for why, count in report["rejected"].items()) or "none"
        rj.step_note(f"Asked {report['asked']}, accepted {report['accepted']}, rejected ({rejected}), still waiting "
                     f"{report['waiting']}; requests this month {report['month_used']} of {report['month_limit']}."
                     + (f" {report['stopped']}" if report["stopped"] else ""), step="09-google-listings")
        stopped = 1 if report.get("stopped", "").startswith("The monthly limit") else 0
        rj.provider("JSearch", "listings", sent=report["asked"], not_sent=stopped)
    rj.guarded(write)


def google_listing(job, decision, reused=False) -> None:
    """One job asked from JSearch (or its saved answer of an earlier run used again), and the answer."""
    def write():
        journal = rj.current()
        if journal is None:
            return
        if reused:
            journal.provider("JSearch", "listings", reused=1)
        if decision.result is not None:
            journal.result("09-google-listings", job, rj.SUCCEEDED,
                           ("The saved answer of an earlier request, checked again: d" if reused else "D")
                           + f"escription accepted from Google job listings ({decision.words} words"
                           + (f", via {decision.publisher}" if decision.publisher else "") + ").")
            journal.set_results(job, description="complete", description_from="Google job listings")
            journal.count("descriptions_updated", 1)
            journal.count("made_complete", 1)
            journal.count("newly_recovered_complete", unit=_group(job))
        else:
            journal.result("09-google-listings", job, rj.FAILED, f"No description accepted: {decision.reason}.")
            journal.set_results(job, reasons=[rj.Reason(rj.SEARCH_NO_MATCH, f"Google job listings: {decision.reason}",
                                                        "description")])
    rj.guarded(write)


def job_board_finished(report) -> None:
    def write():
        for line in getattr(report, "lines", ()) or ():
            rj.step_note(line, step="10-job-board-search")
        data = report.data() if getattr(report, "status", None) == "done" else {}
        for key, row in (data.get("sites") or {}).items():
            removed = ", ".join(f"{name.replace('_', ' ')} {count}" for name, count in row["removed"].items()) or "none"
            rj.step_note(f"{key}: searched {row['searched'] or 'not searched today'}"
                         + (" (not all searches succeeded)" if row["search_failed"] else "")
                         + f"; found {row['found']}; removed ({removed}); still to read {row['waiting']}; already in "
                           f"the app {row['already']}; updated {row['updated']}; new {row['new']}.",
                         step="10-job-board-search")
        for name, count in (data.get("credits") or {}).items():
            rj.step_note(f"Search credits counted by the app for {name}: {count}.", step="10-job-board-search")
    rj.guarded(write)


def scoring_finished(summary, limit_lines, *, remaining, far, eligible, cap, remaining_keys) -> None:
    def write():
        journal = rj.current()
        if journal is None:
            return
        for line in limit_lines:
            rj.step_note(line, step="11-ai-scoring")
        rj.step_note(f"Scored: {summary.scores_saved}; could not be scored: {summary.jobs_failed}; skipped: "
                     f"{getattr(summary, 'jobs_skipped', 0)}; still waiting to be scored: "
                     f"{'unknown' if remaining is None else remaining}"
                     + (f"; not scored because they are far from home: {far}" if far else "") + ".",
                     step="11-ai-scoring")
        waiting = set(remaining_keys or ())
        if waiting:
            reason = (rj.Reason("the scoring limit of this run was reached", f"at most {cap} jobs", "assessment")
                      if cap else rj.Reason("the scoring limit of this run was reached", "", "assessment"))
            for outcome in journal.jobs.values():
                if outcome.assessment in (rj.NOT_CHECKED,) and (outcome.posting_key in waiting):
                    outcome.assessment = "deferred"
                    outcome.add_reason(reason)
        if summary.dbt_was_run:
            rj.step_note("dbt refresh: run, because new scores were saved.", step="14-finish")
        else:
            rj.step_note("dbt refresh: not needed, no new score was saved.", step="14-finish")
    rj.guarded(write)


def final_counts() -> None:
    """At the end of the run: copies joined late, and the unique postings among the jobs read from emails."""
    def write():
        journal = rj.current()
        if journal is None:
            return
        if "02-duplicates" in rj.COMMAND_STEPS.get(journal.kind, ()):
            duplicates()
        if not journal.observed:
            return
        from src import database
        with database.get_connection() as connection:
            if database.table_exists(connection, "job_groups"):
                (count,) = connection.execute(
                    "SELECT count(DISTINCT coalesce(g.job_group, k)) FROM unnest(?::VARCHAR[]) AS t(k) "
                    "LEFT JOIN job_groups g ON g.record_key = t.k", [sorted(journal.observed)]).fetchone()
            else:
                count = len(journal.observed)
        journal.count("unique_postings", int(count))
    rj.guarded(write)



# --- AI calls (11, 12): each call with its job, model, purpose, tokens and result -------------------

PURPOSE_BY_STEP = {"11-ai-scoring": "AI scoring", "12-missing-requirements": "missing requirements"}


def _usage(response) -> tuple:
    """(input, output, reasoning) tokens as the provider reported them; None where it did not."""
    meta = getattr(response, "usage_metadata", None)
    if meta is not None:                                          # Gemini
        return (getattr(meta, "prompt_token_count", None), getattr(meta, "candidates_token_count", None),
                getattr(meta, "thoughts_token_count", None))
    usage = getattr(response, "usage", None)
    if usage is not None:                                         # OpenAI
        details = getattr(usage, "completion_tokens_details", None)
        return (getattr(usage, "prompt_tokens", None), getattr(usage, "completion_tokens", None),
                getattr(details, "reasoning_tokens", None) if details is not None else None)
    return (None, None, None)


def _number(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def watch_ai(client, provider: str):
    """Log every call of this client; the call itself, its answer and its errors are unchanged."""
    journal = rj.current()
    if journal is None:
        return client
    made_in = rj.current_step("11-ai-scoring")
    made_for = rj.current_purpose()

    def logged(original):
        def call(*args, **kwargs):
            started = __import__("time").monotonic()
            model = kwargs.get("model") or "unknown model"
            name = f"{provider} {model}"
            purpose = rj.current_purpose() or made_for or PURPOSE_BY_STEP.get(rj.current_step(made_in), "AI")
            code = rj._STEP.get() or made_in
            job = rj.current_job()
            try:
                response = original(*args, **kwargs)
            except Exception as error:
                def failed():
                    from src.scoring_diagnostics import scoring_error_message
                    journal.provider(name, "ai", sent=1, failed=1)
                    journal.error(code, f"{type(error).__name__}: {scoring_error_message(error)}", job=job or None,
                                  what=f"AI call to {name} for {purpose}")
                rj.guarded(failed)
                raise

            def answered():
                tokens = [_number(value) for value in _usage(response)]
                journal.provider(name, "ai", sent=1, input_tokens=tokens[0], output_tokens=tokens[1],
                                 reasoning_tokens=tokens[2])
                shown = ("tokens not reported" if tokens[0] is None and tokens[1] is None else
                         f"tokens: input {tokens[0] or 0}, output {tokens[1] or 0}, reasoning "
                         f"{'not reported' if tokens[2] is None else tokens[2]}")
                journal.line(code, f"AI call to {name} for {purpose}: answered in "
                                   f"{__import__('time').monotonic() - started:.1f} s; {shown}.", job=job or None)
            rj.guarded(answered)
            return response
        return call

    def install():
        if provider == "Gemini":
            models = client.models
            models.generate_content = logged(models.generate_content)
        else:
            completions = client.chat.completions
            completions.create = logged(completions.create)
    rj.guarded(install)
    return client


def scoring_turn(job, index, total, purpose="AI scoring") -> None:
    rj.guarded(lambda: rj.note(f"{purpose.capitalize()} {index} of {total} starts.", step="11-ai-scoring", job=job))


def scored(job, match, provider) -> None:
    def write():
        journal = rj.current()
        if journal is None:
            return
        journal.result("11-ai-scoring", job, rj.SUCCEEDED,
                       f"Score saved ({provider}): {match.overall_score}% {str(match.recommendation).upper()} "
                       f"({match.analysis.confidence} confidence).")
        journal.set_results(job, assessment="scored")
    rj.guarded(write)


def not_scored(job, reason: str, *, result=rj.SKIPPED, assessment="deferred") -> None:
    def write():
        journal = rj.current()
        if journal is None:
            return
        journal.result("11-ai-scoring", job, result, f"Not scored: {reason}.")
        journal.set_results(job, assessment=assessment,
                            reasons=[rj.Reason(reason, "", "assessment")])
    rj.guarded(write)


def screened(job, decision) -> None:
    def write():
        journal = rj.current()
        if journal is None:
            return
        verdict = str(decision.analysis.decision)
        journal.line("11-ai-scoring", f"Eligibility screening: {verdict.replace('_', ' ').upper()} "
                                      f"({decision.analysis.confidence} confidence).", job=job)
        if verdict == "excluded":
            journal.set_results(job, assessment="excluded",
                                reasons=[rj.Reason("the eligibility screening excluded it", "", "assessment")])
    rj.guarded(write)


SKIP_WORDS_SCORING = {
    "screening_failed_this_execution": "its eligibility screening failed in this run",
    "candidate_already_completed": "it was already scored",
    "claimed_by_another_run": "another scoring run is working on it",
    "candidate_already_completed_or_claimed": "it was already scored or another run is working on it",
    "not_attempted_provider_stop": "the AI provider stopped (quota or errors) before its turn",
}


def scoring_skip(job, reason) -> None:
    words = SKIP_WORDS_SCORING.get(str(reason), str(reason).replace("_", " "))
    already = str(reason) in ("candidate_already_completed",)
    not_scored(job, words, assessment="already scored" if already else "deferred")



def posting_check(job, state, text, url=None) -> None:
    """One check of a posting (13-closed-jobs): open, closed or not checked."""
    def write():
        journal = rj.current()
        if journal is None:
            return
        if state is None:
            journal.result("13-closed-jobs", job, rj.SKIPPED, text[:1].upper() + text[1:] + ".")
            return
        posting = {"CLOSED": "closed", "POSSIBLY_CLOSED": rj.NOT_CHECKED, "OPEN": "open", "ACTIVE": "open"}.get(
            str(state), "open" if str(state) not in ("UNKNOWN", "") else rj.NOT_CHECKED)
        journal.result("13-closed-jobs", job, rj.SUCCEEDED,
                       f"Checked: {text}. Posting: {posting}" + (" (it may be closed)" if state == "POSSIBLY_CLOSED"
                                                                  else "") + ".")
        journal.set_results(job, posting=posting, worked=True,
                            reasons=[rj.Reason(rj.CLOSED, "found by the posting check", "any")] if posting == "closed"
                            else ())
    rj.guarded(write)
