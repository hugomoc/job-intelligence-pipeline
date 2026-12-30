"""Select first attempts and transient retries using the shared target-role rules."""
from datetime import datetime, time, timezone
from zoneinfo import ZoneInfo

from src.enrichment.capacity import select_with_lensa_cap
from src.enrichment.official_job_resolver import guessed_board_owed, paid_search_due, paid_search_pending
from src.job_title_filter import classify_job_title
from src.posting_association import association_scope
from src.repositories.recommendation_repository import description_state, job_age_days

# Deferred employer-lookup retries for postings first discovered this recently
# are ordered ahead of older retries (newest first). Eligibility is unchanged.
RECENT_RETRY_DAYS = 14
# "Newly ingested": first discovered within this window and never attempted.
NEW_POSTING_HOURS = 48


def relevant_missing_jd(job):
    return (
        str(job.get('application_status') or 'new').lower() == 'new'
        and classify_job_title(job.get('title')).category in {'STRONG_MATCH', 'POSSIBLE_MATCH'}
        and classify_job_title(job.get('title')).matched_pattern is not None
        and not job.get('critical_skill_gaps')
        and description_state(job) != 'FULL_JD'
        and not job.get('has_current_complete_ai_assessment')
        and job.get('ai_score') is None
    )


def first_attempt(job):
    return (relevant_missing_jd(job) and int(job.get('attempt_count') or 0) == 0
            and not job.get('previous_status'))


def targeted_retry(job, *, include_employer=False, now=None):
    from src.enrich_jobs import needs_official_resolution, OFFICIAL_RETRY_STATUSES
    transient = job.get('official_url_status') in {'SEARCH_DEFERRED', 'INSUFFICIENT_IDENTITY'} or (
        job.get('official_url_status') in {'ERROR', 'BLOCKED'}
        and job.get('official_url_source') == 'search') or paid_search_pending(job)
    # Daily employer-only work can have a complete JD or saved assessment.
    # Negative and ambiguous results are revisited only after the SAME cooldown.
    relevant = relevant_missing_jd(job) or include_employer
    permitted = transient or (include_employer and job.get('official_url_status') in OFFICIAL_RETRY_STATUSES)
    return relevant and permitted and needs_official_resolution(job, now=now)


def select_targeted_retries(jobs):
    # Exact keys are the only duplicate grouping here; fingerprints are hints.
    selected = {}
    for job in sorted((j for j in jobs if targeted_retry(j)), key=lambda j: (
        classify_job_title(j.get('title')).category == 'STRONG_MATCH',
        -(job_age_days(j) if job_age_days(j) is not None else 100000),
        not bool(j.get('official_job_url')),
        int(j.get('rule_score') or 0), int(j.get('title_match_score') or 0),
        bool(j.get('needs_review')),
        j.get('official_url_status') == 'SEARCH_DEFERRED',
    ), reverse=True):
        key = job.get('job_group') or job.get('application_status_group') or job.get('exact_posting_key') or job['record_key']
        selected.setdefault(key, job)
    return list(selected.values())


def processing_groups(jobs):
    """Exact aliases first, then only unambiguous trusted identity merging."""
    exact_groups = {}
    groups = {}
    for original in jobs:
        # Copies of one job are one unit of work (src/job_groups.py).
        if group := original.get('job_group') or original.get('application_status_group'):
            groups.setdefault(group, []).append(original)
        else:
            # Keep the pure selector's existing in-memory caller contract.
            key = original.get('exact_posting_key') or original['record_key']
            exact_groups.setdefault(key, []).append(original)
    for exact_key, members in exact_groups.items():
        keys = {association_scope(j) for j in members} - {''}
        # Exact aliases stay together even when only ONE email occurrence has
        # verified metadata. Cross-source merging requires one trusted key.
        key = 'verified:' + next(iter(keys)) if len(keys) == 1 else exact_key
        groups.setdefault(key, []).extend(members)
    return groups


def _unhandled_members(members):
    new = [job for job in members if str(job.get("application_status") or "new").lower() == "new"]
    if len(new) == len(members) or any(job.get("application_status_conflict") for job in members):
        return new
    return []


def _representative(members):
    """Keep a usable JD and authoritative identity when an exact posting has
    several email occurrences. Only scheduling state is shared otherwise."""
    from src.actionability import trusted_key
    from src.enrich_jobs import as_utc_datetime
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    return max(members, key=lambda j: (
        bool(trusted_key(j)), description_state(j) == 'FULL_JD', bool(j.get('has_current_complete_ai_assessment')),
        as_utc_datetime(j.get('description_updated_at')) or oldest,
        as_utc_datetime(j.get('previous_attempted_at')) or oldest,
        str(j.get('record_key') or '')))


def _relevant_posting(job, members):
    """Target-role relevance shared by the queue and fresh-coverage reporting."""
    classification = classify_job_title(job.get('title'))
    conflicting_identity = (not job.get('application_status_group')
                            and len({association_scope(j) for j in members} - {''}) > 1)
    return (not conflicting_identity
            and classification.category in {'STRONG_MATCH', 'POSSIBLE_MATCH'}
            and classification.matched_pattern is not None
            and not job.get('critical_skill_gaps')
            and not job.get('far_from_home'))


FRESH_TIMEZONE = ZoneInfo("America/Los_Angeles")


def fresh_cohort(jobs, *, now=None):
    """Today's (Pacific Time) new relevant postings: {posting key: member record keys}.

    One entry per exact posting (the queue's own identity grouping), fresh by the
    earliest discovery of any member, with the queue's effective application
    status and relevance rules. Unknown discovery dates are never fresh.
    """
    from src.enrich_jobs import as_utc_datetime
    reference = as_utc_datetime(now) or datetime.now(timezone.utc)
    day_start = datetime.combine(reference.astimezone(FRESH_TIMEZONE).date(), time.min, tzinfo=FRESH_TIMEZONE)
    cohort = {}
    for key, members in processing_groups(jobs).items():
        discovered = [as_utc_datetime(j.get('discovered_at')) for j in members]
        if any(d is None for d in discovered) or min(discovered) < day_start:
            continue
        unhandled = _unhandled_members(members)
        if unhandled and _relevant_posting(_representative(unhandled), members):
            cohort[str(key)] = tuple(sorted(str(j['record_key']) for j in members))
    return cohort


def plan_daily_enrichment(jobs, limit=None, *, retry_failed=True, minimum_words=80, now=None,
                          actionability_only=False, lensa_cap=None, residency=None, home=None, candidate=None,
                          resume_order=(), coverage=None, prioritize=True, decisions=None):
    """One exact-identity queue for execution and diagnostics; no I/O.

    Employer verification is independent of description retrieval. Historical
    negative/ambiguous searches use the existing seven-day official retry policy.
    Oldest attempts sort first so a completed unsuccessful lookup rotates behind
    the untouched backlog. Fingerprints never merge postings.

    ``decisions``: optional ``(job, chosen, reason)`` callback for the run log (J-07); it never changes
    what is selected.
    """
    from collections import Counter
    from datetime import datetime, timedelta, timezone
    from src.actionability import trusted_key, is_fit_recommended
    from src.enrichment import readable_copies
    from src.enrichment.staffing_agencies import is_staffing_agency
    from src.enrich_jobs import (prior_public_search_concluded, ALERT_NOT_REQUESTED, needs_description_enrichment, needs_official_resolution, policy_skip_cooling,
                                confirmed_expired,
                                RETRYABLE_DESCRIPTION_STATUSES, official_retry_cutoff, as_utc_datetime)

    from src.enrichment.daily_queue import interleave, location_group, token
    from src.residency_eligibility import Residency
    from src.work_location import Candidate
    # The resume's own country and state decide when known; the residency rules are the default.
    candidate = candidate or Candidate.of(residency or Residency(), home)
    home = candidate.home
    if limit is not None and limit < 0:
        raise ValueError('Batch limit cannot be negative')
    now = now or datetime.now(timezone.utc)
    groups = processing_groups(jobs)
    stats = dict(inventory=len(groups), fresh_description=0, eligible_deferred_retries=0,
                 employer_verification_pending=0, full_jd_employer_pending=0,
                 fit_recommended_employer_pending=0, cooldown=0, excluded=0, expired=0,
                 retry_disabled=0, paid_search_deferred=0, runnable=0, selected=0)
    # Left out below like any other job the user cannot take, and counted: what this run would
    # have searched if these jobs were not far from home.
    far = [dict(job, far_from_home=False) for members in groups.values()
           if any(job.get('far_from_home') for job in members) for job in members]
    far_plan = plan_daily_enrichment(
        far, retry_failed=retry_failed, minimum_words=minimum_words, now=now, actionability_only=actionability_only,
        candidate=candidate, prioritize=False) if far else ([], {'runnable': 0})
    stats['far_from_home'] = far_plan[1]['runnable']
    if decisions is not None:
        for job in far_plan[0]:                 # the same count, listed for the run log (J-07 addition)
            _left_out(decisions, [job], None, chosen=None)
    pending_sources = Counter({str(j.get('source') or 'unknown'): 0 for j in jobs})
    all_new_pending_sources = pending_sources.copy()
    candidates, once_more = [], []
    oldest = datetime.min.replace(tzinfo=timezone.utc)
    for key, members in groups.items():
        unhandled = _unhandled_members(members)
        if not unhandled:
            stats['excluded'] += 1
            _left_out(decisions, members, "applied or removed by you" if not any(
                job.get("application_status_conflict") for job in members) else "its copies have conflicting statuses")
            continue
        job = dict(_representative(unhandled))
        if not trusted_key(job) and not paid_search_pending(job):
            # P16: resume the record that actually owes the paid search; its own
            # stored stages are the only ones reused (no cross-record reuse).
            owing = [m for m in unhandled if paid_search_pending(m)]
            if owing:
                job = dict(max(owing, key=lambda m: (
                    as_utc_datetime(m.get('pending_paid_search_last_deferred_at')) or oldest, str(m['record_key']))))
        latest = max(members, key=lambda j: (
            as_utc_datetime(j.get('previous_attempted_at')) or oldest,
            as_utc_datetime(j.get('official_url_resolved_at')) or oldest, str(j['record_key'])))
        # R-01: likewise resume the record whose finished employer work left only
        # its original alert owed.
        if (latest.get('previous_status') == ALERT_NOT_REQUESTED and not trusted_key(job)
                and not paid_search_pending(job) and description_state(job) != 'FULL_JD'
                and any(m is latest for m in unhandled)):
            job = dict(latest)
        # Likewise the record whose finished search left only a guessed job board to check.
        if (guessed_board_owed(latest) and not trusted_key(job) and not paid_search_pending(job)
                and any(m is latest for m in unhandled)):
            job = dict(latest)
        # First discovery is the earliest alias, so a new alert never makes an
        # old posting look recent. Any unknown alias date means unknown.
        discovered = [as_utc_datetime(j.get('discovered_at')) for j in members]
        first_discovered = None if any(d is None for d in discovered) else min(discovered)
        # A 404/closed signal on the source URL or verified posting ends automatic retry.
        if any(confirmed_expired(member) for member in members):
            stats['expired'] += 1
            _left_out(decisions, [job], "closed or expired posting")
            continue
        schedule = {k: v for k, v in job.items() if not k.startswith('pending_')}
        if not trusted_key(job):
            for field in ('official_url_status', 'official_url_source',
                          'official_url_resolved_at', 'previous_attempted_at'):
                schedule[field] = latest.get(field)
        classification = classify_job_title(job.get('title'))
        if not trusted_key(job):
            all_new_pending_sources[str(job.get('source') or 'unknown')] += 1
        relevant = (_relevant_posting(job, members)
                    and (not job.get('has_current_complete_ai_assessment') or is_fit_recommended(job)))
        if not relevant:
            stats['excluded'] += 1
            _left_out(decisions, [job], lambda: _irrelevant_reason(job, members))
            continue
        pending = not trusted_key(job)
        full = description_state(job) == 'FULL_JD'
        recommended = is_fit_recommended(job)
        if pending:
            stats['employer_verification_pending'] += 1
            pending_sources[str(job.get('source') or 'unknown')] += 1
            stats['full_jd_employer_pending'] += full
            stats['fit_recommended_employer_pending'] += recommended
        schedule['requires_trusted_posting_key'] = pending
        # P16: the selected record's own pending search (or a legacy marker on
        # the group's latest lookup) is unfinished work: due without a cooldown
        # of its own, but never inside a newer outcome's active cooldown.
        from src.enrich_jobs import OFFICIAL_RETRY_COOLDOWN_DAYS
        budget_deferred = pending and (
            paid_search_due(job, now=now, cooldown_days=OFFICIAL_RETRY_COOLDOWN_DAYS)
            or paid_search_due(schedule, now=now, cooldown_days=OFFICIAL_RETRY_COOLDOWN_DAYS))
        official_due = pending and (budget_deferred or needs_official_resolution(schedule, now=now))
        cooling = pending and not official_due
        stats['cooldown'] += cooling
        attempted = any(int(j.get('attempt_count') or 0) > 0 or j.get('previous_status') for j in members)
        status = schedule.get('official_url_status')
        # No prior official status means an employer FIRST lookup, even if the
        # source JD has previously been fetched. Otherwise only permitted retry
        # statuses qualify; unknown historical statuses are not broad retries.
        employer_first = official_due and (not status or status == 'FOUND_VERIFIED')
        # P16: a lookup stopped only by the paid-search budget is unfinished
        # work, not a failed attempt: it continues like a first lookup, whether
        # or not deferred retries are included.
        stats['paid_search_deferred'] += budget_deferred
        # A guessed board that was paused is unfinished work too: once the ordinary
        # cooldown has passed (official_due), it is asked again with the job's search.
        guess_owed = (official_due and guessed_board_owed(job)
                      and str(job['record_key']) == str(latest['record_key']))
        employer_first = employer_first or budget_deferred or guess_owed
        historical = (official_due and not budget_deferred and not guess_owed
                      and targeted_retry(schedule, include_employer=pending, now=now))
        # The planner applies the policy-skip cooldown once, so it is also reported.
        description_wanted = (relevant_missing_jd(job) and needs_description_enrichment(
            job, minimum_words, True, now=now, apply_policy_cooldown=False))
        description_due = description_wanted and not policy_skip_cooling(latest, now)
        last_attempt = as_utc_datetime(latest.get('previous_attempted_at'))
        description_retry = (description_due and attempted and bool(trusted_key(job))
                             and latest.get('previous_status') in RETRYABLE_DESCRIPTION_STATUSES
                             and (last_attempt is None or last_attempt <= official_retry_cutoff(now)))
        if (description_wanted and attempted and trusted_key(job)
                and latest.get('previous_status') in RETRYABLE_DESCRIPTION_STATUSES
                and last_attempt is not None and last_attempt > official_retry_cutoff(now)
                and not cooling):
            stats['cooldown'] += 1
        historical = historical or description_retry
        # R-01: a description page that was never requested, or an owed search on
        # a posting whose link is already verified, is unfinished work: not a
        # failed attempt, so neither a cooldown nor the retry toggle applies.
        unfinished = description_due and (
            job.get('previous_status') == ALERT_NOT_REQUESTED
            or (bool(trusted_key(job)) and paid_search_due(
                job, now=now, cooldown_days=OFFICIAL_RETRY_COOLDOWN_DAYS)))
        fresh_description = description_due and (not attempted or (unfinished and not budget_deferred))
        stats['fresh_description'] += fresh_description
        stats['eligible_deferred_retries'] += historical
        if historical and not retry_failed:
            stats['retry_disabled'] += 1
        allowed_official = employer_first or (pending and historical and retry_failed)
        # Fresh source retrieval can run in a search cooldown, but cannot start
        # another employer lookup. Source-only historical retries retain the
        # existing transient selector, rather than indiscriminately retrying.
        runnable = fresh_description or allowed_official or (description_retry and retry_failed)
        if actionability_only:
            runnable = allowed_official and recommended
        # One more search for a recent job whose search ended before copies were read
        # (user decision, December 24, 2026). It ignores the cooldown once.
        second_search = bool(
            pending and retry_failed and not actionability_only and relevant_missing_jd(job)
            and (cooling or guess_owed) and prior_public_search_concluded(latest)
            and not any(member.get('copies_searched') for member in members)
            and not is_staffing_agency(job.get('company_name'))
            and (alerted := readable_copies.latest_alert(members)) is not None
            and alerted >= as_utc_datetime(now) - timedelta(days=readable_copies.SECOND_SEARCH_ALERT_DAYS))
        if not runnable and not second_search:
            _left_out(decisions, [job], lambda: _not_due_reason(
                job, latest, now, full=full, pending=pending, cooling=cooling, historical=historical,
                retry_failed=retry_failed, description_wanted=description_wanted, description_due=description_due,
                actionability_only=actionability_only, recommended=recommended))
            continue
        # A resumed paid search refreshes its own stale source stage under the
        # existing description rules, without the ordinary retry toggle (fresh
        # completed stages are reused instead; see reusable_paid_search_stages).
        job.update(needs_description_enrichment=bool(description_due and not full and not actionability_only
                                                    and (not attempted or retry_failed or budget_deferred or unfinished)),
                   needs_official_resolution=bool(allowed_official),
                   requires_trusted_posting_key=pending,
                   daily_queue_kind=('fresh_description' if fresh_description else
                                     'deferred_retry' if historical else
                                     'paid_search_deferred' if budget_deferred else 'employer_first'),
                   daily_queue_last_attempt=latest.get('previous_attempted_at'),
                   daily_queue_attempted=attempted,
                   daily_queue_first_discovered_at=first_discovered,
                   exact_posting_key=job.get('exact_posting_key') or job['record_key'])
        if prioritize:
            job.update(geographic_priority=location_group(members, candidate), queue_token=token(key, home))
            scores = [m['ai_score'] for m in members if m.get('ai_score') is not None]
            job['daily_queue_ai_score'] = max(scores) if scores else None      # the best of its copies
            if budget_deferred:
                # P16 preserves first deferral across retries. Legacy markers
                # predate the pending table and use their recorded lookup time.
                job["daily_paid_search_since"] = (
                    as_utc_datetime(job.get("pending_paid_search_since"))
                    or as_utc_datetime(schedule.get("official_url_resolved_at"))
                    or last_attempt or oldest)
        if second_search:
            once_more.append((alerted, job['record_key'], cooling, dict(job) if runnable else None, dict(
                job, second_search=True, second_search_only=not runnable,
                ordinary_work={k: job[k] for k in ('needs_description_enrichment', 'needs_official_resolution')},
                needs_official_resolution=True,
                needs_description_enrichment=True, daily_queue_kind='deferred_retry')))
        else:
            candidates.append(job)
    # The newest of them first, and only so many in one run; the others wait or do their ordinary work.
    once_more.sort(key=lambda item: item[:2], reverse=True)
    second_searches = [item[4] for item in once_more[:readable_copies.SECOND_SEARCHES_PER_RUN]]
    stats['cooldown'] -= sum(item[2] for item in once_more[:readable_copies.SECOND_SEARCHES_PER_RUN])
    candidates += second_searches
    candidates += [item[3] for item in once_more[readable_copies.SECOND_SEARCHES_PER_RUN:] if item[3] is not None]
    stats['second_search'] = len(second_searches)
    # Preserve the existing within-lane tie breakers.
    def priority(j):
        return (as_utc_datetime(j.get('daily_queue_last_attempt')) or oldest,
                not is_fit_recommended(j),
                classify_job_title(j.get('title')).category != 'STRONG_MATCH',
                -int(j.get('rule_score') or 0), str(j['record_key']))
    reference = as_utc_datetime(now) or now
    recent_cutoff = reference - timedelta(days=RECENT_RETRY_DAYS)

    def retry_priority(j):
        # Recent tier first (newest discovery first); everything else, including
        # unknown discovery dates, keeps the existing oldest-attempt order.
        first = j.get('daily_queue_first_discovered_at')
        if first is not None and recent_cutoff <= first <= reference:
            return (0, -first.timestamp(), *priority(j))
        return (1, 0.0, *priority(j))
    new_cutoff = reference - timedelta(hours=NEW_POSTING_HOURS)

    def tier(j):
        first = j.get('daily_queue_first_discovered_at')
        if first is None or not recent_cutoff <= first <= reference:
            return 4  # historical backlog, including unknown discovery dates
        if not j.get('daily_queue_attempted') and first >= new_cutoff:
            return 1  # newly ingested, never attempted
        return 3 if j['daily_queue_kind'] == 'deferred_retry' else 2

    def tier_order(j):
        t = tier(j)
        if t in (2, 3):  # recent tiers: newest discovery first
            return (t, -j['daily_queue_first_discovered_at'].timestamp(), *priority(j))
        return (t, 0.0, *priority(j))
    # Complete matched postings are the final lane in each geography.
    from src.enrich_jobs import is_complete_matched_job
    backfill = sorted((j for j in candidates if is_complete_matched_job(j)), key=retry_priority)
    ordered = sorted((j for j in candidates if not is_complete_matched_job(j)), key=tier_order)
    for j in ordered:
        j['daily_queue_tier'] = tier(j)
    ordered.extend(backfill)
    if prioritize:
        ordered = list(interleave(ordered))
        # Preserve only unfinished turns, always rechecking current eligibility.
        prior = {key: n for n, key in enumerate(resume_order)}
        if prior:
            ordered.sort(key=lambda j: prior.get(j["queue_token"], len(resume_order)))
        stats["resumed"] = sum(j["queue_token"] in prior for j in ordered)
    # Location and score decide which turns these searches get; the newest alert takes the first one.
    turns = [index for index, j in enumerate(ordered) if j.get('second_search')]
    for index, j in zip(turns, second_searches):
        ordered[index] = j
    selected = select_with_lensa_cap(ordered, limit, lensa_cap)
    if decisions is not None:
        _report_selection(decisions, ordered, selected, limit, lensa_cap)
    if coverage is not None:
        coverage.plan(groups, ordered, selected, candidate, _unhandled_members, _representative)
    if prioritize:
        stats["selected_by_geography"] = dict(Counter(j["geographic_priority"] for j in selected))
        stats["local_preference"] = home.basis if home is not None else "none"   # never the place itself
        stats["eligible_by_geography"] = dict(Counter(j["geographic_priority"] for j in ordered))
        stats["manual_deferrals"] = len(ordered) - len(selected)
    stats.update(runnable=len(candidates), selected=len(selected),
                 pending_employer_by_source=dict(sorted(pending_sources.items())),
                 pending_employer_all_new_by_source=dict(sorted(all_new_pending_sources.items())),
                 selected_by_source=dict(sorted(Counter(j['source'] for j in selected).items())),
                 selected_by_tier=dict(sorted(Counter(j.get('daily_queue_tier', 'backfill') for j in selected).items(),
                                              key=lambda item: str(item[0]))))
    return selected, stats


def plan_recent_hidden_recovery(jobs, visible_jobs, limit, *, days=5, now=None,
                                retry_failed=True, minimum_words=80, lensa_cap=None):
    """Pure scoped recovery plan. No historical visibility is inferred.

    Hidden means absent from the unrestricted All view now, not merely absent
    from Recommended or a user-filtered page. First discovery across aliases
    must fall within the rolling window; unknown dates are withheld.
    """
    from collections import Counter
    from datetime import datetime, timedelta, timezone
    from src.repositories.recommendation_repository import normalize_datetime
    from src.actionability import trusted_key, activity_check_due
    if days < 1 or limit < 0:
        raise ValueError('Positive recovery days and nonnegative limit required')
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    visible_records = {j['record_key'] for j in visible_jobs}
    groups = processing_groups(jobs)
    hidden = {}
    discovery = {}
    source_counts = {str(j.get('source') or 'unknown'): dict(hidden=0, relevant=0,
                     employer_verification=0, description_enrichment=0,
                     activity_checks_due=0, cooldown=0, runnable=0, selected=0) for j in jobs}
    excluded_older = excluded_unknown_date = preserved_history = 0
    for key, members in groups.items():
        dates = [normalize_datetime(j.get('discovered_at')) for j in members]
        if any(d is None for d in dates):
            excluded_unknown_date += 1
            continue
        first = min(dates)
        if first < cutoff or max(dates) > now:
            excluded_older += 1
            continue
        unhandled = _unhandled_members(members)
        if not unhandled:
            preserved_history += 1
            continue
        if any(j['record_key'] in visible_records for j in unhandled):
            continue
        hidden[key] = members
        discovery[key] = first
    inventory = [j for members in hidden.values() for j in members]
    runnable, stats = plan_daily_enrichment(inventory, len(inventory),
        retry_failed=retry_failed, minimum_words=minimum_words, now=now, lensa_cap=None, prioritize=False)
    # A group attribution is for accounting only, not a source quota or filter.
    record_group = {j['record_key']: key for key, members in hidden.items() for j in members}
    pending_records = []
    for key, members in hidden.items():
        _, item_stats = plan_daily_enrichment(members, len(members),
            retry_failed=retry_failed, minimum_words=minimum_words, now=now, prioritize=False)
        representative = max(_unhandled_members(members), key=lambda j: (bool(trusted_key(j)),
            description_state(j) == 'FULL_JD', str(j['record_key'])))
        counts = source_counts[str(representative.get('source') or 'unknown')]
        relevant = item_stats['inventory'] - item_stats['excluded'] > 0
        if relevant and not trusted_key(representative):
            pending_records.append(representative['record_key'])
        counts['hidden'] += 1
        counts['relevant'] += relevant
        counts['employer_verification'] += relevant and not trusted_key(representative)
        counts['description_enrichment'] += relevant and description_state(representative) != 'FULL_JD'
        counts['activity_checks_due'] += relevant and activity_check_due(representative, now=now)
        counts['cooldown'] += item_stats['cooldown'] > 0
    runnable.sort(key=lambda j: (-discovery[record_group[j['record_key']]].timestamp(), str(j['record_key'])))
    selected = select_with_lensa_cap(runnable, limit, lensa_cap)
    selected_groups = {record_group[j['record_key']] for j in selected}
    scope = tuple(sorted(j['record_key'] for key in selected_groups for j in _unhandled_members(hidden[key])))
    for row in runnable:
        source_counts[str(row.get('source') or 'unknown')]['runnable'] += 1
    for row in selected:
        source_counts[str(row.get('source') or 'unknown')]['selected'] += 1
    stats.update(recovery_mode='recent_hidden', recovery_days=days,
                 recovery_as_of=now.isoformat(), recovery_cutoff=cutoff.isoformat(),
                 recovery_hidden=len(hidden), recovery_relevant=sum(v['relevant'] for v in source_counts.values()),
                 recovery_by_source=source_counts, recovery_record_keys=scope,
                 recovery_pending_record_keys=tuple(sorted(pending_records)),
                 older_groups_excluded=excluded_older, unknown_discovery_excluded=excluded_unknown_date,
                 recent_personal_history_preserved=preserved_history, selected=len(selected),
                 selected_by_source=dict(Counter(j['source'] for j in selected)))
    return selected, stats


# --- Reasons for the run log (J-07). Reporting only: they never change what is selected. ---------------

def _left_out(decisions, members, reason, chosen=False) -> None:
    if decisions is None:
        return
    try:
        decisions(members[0], chosen, reason() if callable(reason) else (reason or ""))
    except Exception:
        pass


def _irrelevant_reason(job, members) -> str:
    from src.posting_association import association_scope
    from src.work_location import outside_accepted
    classification = classify_job_title(job.get('title'))
    if job.get('far_from_home'):
        outside = outside_accepted().removeprefix(", ")
        return "far from home" + (f" ({outside})" if outside else "")
    if not job.get('application_status_group') and len({association_scope(j) for j in members} - {''}) > 1:
        return "its copies point to different postings"
    if classification.category not in {'STRONG_MATCH', 'POSSIBLE_MATCH'} or classification.matched_pattern is None:
        return "the title is not a target role" + (f" ({classification.reason})" if classification.reason else "")
    if job.get('critical_skill_gaps'):
        from src.score_labels import TITLE_GAP
        return f"{TITLE_GAP}: {', '.join(job['critical_skill_gaps'])}"
    return "already scored and not recommended"


def _not_due_reason(job, latest, now, *, full, pending, cooling, historical, retry_failed, description_wanted,
                    description_due, actionability_only, recommended) -> str:
    from src.actionability import trusted_key
    from src.enrich_jobs import OFFICIAL_RETRY_COOLDOWN_DAYS, as_utc_datetime
    from datetime import timedelta
    if actionability_only and not recommended:
        return "the posting check only looks up recommended jobs"
    if not pending and (full or not description_wanted):
        return "nothing to do: its link is verified and its description is complete" if full else (
            "nothing to do: its link is verified")
    if historical and not retry_failed:
        return "retries are turned off for this run"
    if description_wanted and not description_due:
        return "waiting time after a protected link was skipped"
    if cooling:
        last = as_utc_datetime(latest.get('official_url_resolved_at')) or as_utc_datetime(
            latest.get('previous_attempted_at'))
        when = f" after {(last + timedelta(days=OFFICIAL_RETRY_COOLDOWN_DAYS)).astimezone():%Y-%m-%d}" if last else ""
        return f"waiting time: the next lookup is due{when}"
    if pending and not trusted_key(job):
        return "waiting time: the lookup is not due yet"
    return "not due: no open objective can be worked on now"


def _report_selection(decisions, ordered, selected, limit, lensa_cap) -> None:
    chosen = {id(job) for job in selected}
    try:
        for rank, job in enumerate(selected, 1):
            decisions(job, True, f"turn {rank} of {len(selected)} ({str(job.get('daily_queue_kind') or '').replace('_', ' ')})")
        for job in ordered:
            if id(job) not in chosen:
                reason = (f"the batch limit of {limit} jobs was reached" if limit is not None and len(selected) >= limit
                          else "the Lensa limit for one run was reached" if lensa_cap is not None
                          else "not chosen in this run")
                decisions(job, False, reason + "; it keeps its turn for the next run")
    except Exception:
        pass
