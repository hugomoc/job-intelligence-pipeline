"""Explicit per-session ownership; no global or cross-user recommendation cache."""
from dataclasses import replace
from src import score_labels
from src.similar_role_history import HistoryIndex, HistorySummary, read_history_records, role_key
from src.repositories.recommendation_repository import (
    classify_job_review_bucket, calculate_enrichment_priority, reviewable_job_metrics,
    prepare_job_display,
)


def invalidate_data(state, reason):
    """A real pipeline mutation, resume switch, or explicit user refresh."""
    state['jobs_snapshot_dirty'] = True
    state['jobs_snapshot_version'] = state.get('jobs_snapshot_version', 0) + 1
    state['dataset_version'] = state.get('dataset_version', 0) + 1
    state['jobs_snapshot_invalidation_reason'] = reason
    state.pop('scoring_backlog_snapshot', None)
    state.pop('operations_snapshot', None)
    state.pop('similar_role_snapshot', None)


def jobs_snapshot(state, resume_hash, loader, dataset_token=None):
    if ('jobs_snapshot' not in state or state.get('jobs_snapshot_dirty')
            or state.get('jobs_snapshot_resume_hash') != resume_hash
            or state.get('jobs_candidate_token') != dataset_token
            or state.get('jobs_label_cutoffs') != score_labels.cutoffs()):
        jobs = loader(resume_hash=resume_hash)
        state.pop('similar_role_snapshot', None)
        state['jobs_candidate_token'] = dataset_token
        state['jobs_snapshot'] = jobs
        state['jobs_label_cutoffs'] = score_labels.cutoffs()
        state['jobs_snapshot_resume_hash'] = resume_hash
        state['jobs_snapshot_dirty'] = False
        state['jobs_snapshot_version'] = state.get('jobs_snapshot_version', 0) + 1
    return state['jobs_snapshot']


def scoring_snapshot(state, resume_hash, minimum_rule_score, loader):
    key = (resume_hash, minimum_rule_score, state.get('dataset_version', 0))
    cached = state.get('scoring_backlog_snapshot')
    if (cached is not None and cached['key'][0] is None and cached['key'][1:] == key[1:]
            and resume_hash is not None and cached['status'].resume_hash == resume_hash):
        cached['key'] = key         # counted before the page knew the resume, for this same resume
    if cached is None or cached['key'] != key:
        cached = {'key': key, 'status': loader(resume_hash=resume_hash,
            minimum_rule_score=minimum_rule_score)}
        state['scoring_backlog_snapshot'] = cached
    return cached['status']


def patch_status(state, record_key, status, writer):
    """Callback work: one persistence operation, then exact fresh overlays.

    Never load jobs, score, enrich, fetch actionability, or request a second rerun.
    """
    jobs = state.get('jobs_snapshot', [])
    change = writer(record_key=record_key, status=status, reviewable_jobs=jobs)
    return apply_status_change(state, change, status)


def apply_status_change(state, change, status):
    """Patch the session snapshot with a saved change's fresh overlays (single or bulk saves).

    ``status`` is what the change's records now hold. Never reload jobs or request a rerun.
    """
    jobs = state.get('jobs_snapshot', [])
    overlays = {row['record_key']: row for row in change.overlays}
    from src.actionability import settings, now_utc
    config, now = settings(), now_utc()
    for job in jobs:
        if job['record_key'] not in overlays: continue
        job.update(overlays[job['record_key']])
        job['job_review_bucket'] = classify_job_review_bucket(job, actionability_config=config, now=now)
        priority = calculate_enrichment_priority(job)
        job['enrichment_priority_score'] = priority.score
        job['enrichment_priority_tier'] = priority.tier
        job['enrichment_priority_reason'] = priority.reason
    if change.record_keys:
        for record_key in change.record_keys:
            _patch_history_action(state, record_key, status, overlays.get(record_key))
        state['jobs_snapshot_version'] = state.get('jobs_snapshot_version', 0) + 1
    if change.refresh_snapshot:
        # A dispute can make previously collapsed source records visible.
        # The normal render will reconstruct membership from the shared reader.
        state['jobs_snapshot_dirty'] = True
    cached = state.get('scoring_backlog_snapshot')
    if cached and change.record_keys:
        summary = cached['status']
        keys = summary.candidate_posting_keys
        if change.recheck_scoring_backlog:
            state.pop('scoring_backlog_snapshot', None)
        elif status in {'applied', 'removed'} and keys is not None:
            affected = set(change.affected_posting_keys or (change.exact_posting_key,))
            remaining = tuple(key for key in keys if key not in affected)
            cached['status'] = replace(summary, unscored_candidates=len(remaining),
                candidate_posting_keys=remaining)
        elif summary.resume_hash is not None:
            # Restoring NEW can add previously excluded candidates. Recount only
            # the sidebar on demand; never invalidate/reload the jobs snapshot.
            state.pop('scoring_backlog_snapshot', None)
    return change


def apply_closed_change(state, change):
    """Patch the session snapshot with a saved Closed / Not closed click, for every copy of the job."""
    from src.actionability import settings, now_utc
    config, now = settings(), now_utc()
    for job in state.get('jobs_snapshot', []):
        if job['record_key'] in change.overlays:
            job.update(change.overlays[job['record_key']])
            job['job_review_bucket'] = classify_job_review_bucket(job, actionability_config=config, now=now)
    state['jobs_snapshot_version'] = state.get('jobs_snapshot_version', 0) + 1
    state.pop('scoring_backlog_snapshot', None)     # the job left or joined the jobs to score
    return change


def actionability_saved(state):
    """refresh_daily already patched rows from persisted results: bump revision.

    Dataset/fit/status caches do not change. Never reload recommendations merely
    to read back the same actionability upserts. Dependent view metrics see the
    new revision and rederive their inexpensive dictionary counts.
    """
    from src.actionability import settings, now_utc
    config, now = settings(), now_utc()
    for job in state.get('jobs_snapshot', []):
        job['job_review_bucket'] = classify_job_review_bucket(job, actionability_config=config, now=now)
    state['jobs_snapshot_version'] = state.get('jobs_snapshot_version', 0) + 1


def operation_snapshot(state, resume_hash, minimum_rule_score, jobs, backlog, loader):
    key = (resume_hash, minimum_rule_score, state.get('dataset_version', 0))
    cached = state.get('operations_snapshot')
    if cached is None or cached['key'] != key:
        metrics = loader(resume_hash=resume_hash, minimum_rule_score=minimum_rule_score,
            reviewable_jobs=jobs, unscored_candidates=backlog.unscored_candidates)
        cached = {'key': key, 'metrics': metrics, 'jobs_version': None}
        state['operations_snapshot'] = cached
    if cached['jobs_version'] != state.get('jobs_snapshot_version', 0):
        derived = reviewable_job_metrics(jobs)
        # Operational SQL counts are stable on status/actionability-only changes.
        for field in ('raw_jobs', 'exact_postings', 'enrichment_attempts', 'ai_score_eligible'):
            derived.pop(field, None)
        cached['metrics'].update(derived)
        cached['jobs_version'] = state.get('jobs_snapshot_version', 0)
    cached['metrics']['ai_score_eligible'] = backlog.unscored_candidates
    return cached['metrics']


def display_snapshot(state):
    version = state.get('jobs_snapshot_version', 0)
    if state.get('jobs_display_version') != version:
        state['jobs_display_snapshot'] = prepare_job_display(state.get('jobs_snapshot', []))
        state['jobs_display_version'] = version
    return state.get('jobs_display_snapshot', [])


def _load_history_index():
    from src.database import get_connection

    with get_connection() as connection:
        records = read_history_records(connection)
    return HistoryIndex(records)


def load_similar_role_history(state):
    """One physical history index per session dataset."""
    cache = state.get('similar_role_snapshot')
    if cache is None:
        cache = {'index': _load_history_index(), 'summaries': {}}
        state['similar_role_snapshot'] = cache
    return cache


def _patch_history_action(state, key, status, overlay):
    cache = state.get('similar_role_snapshot')
    if cache is None:
        return
    if (overlay and overlay.get('application_status_record_key') == key
            and cache['index'].update_action(key, status, overlay['application_status_updated_at'],
                                             overlay['application_status_conflict'])):
        cache['summaries'].clear()
    else:
        state.pop('similar_role_snapshot', None)


def similar_role_summaries(state, jobs):
    """Compare the visible cards on demand."""
    candidates = [job['record_key'] for job in jobs
                  if job.get('application_status') == 'new' and job.get('application_status_group')
                  and not job.get('application_status_conflict') and not job.get('conflicting_posting_identity')
                  and role_key(job.get('company_name'), job.get('title'), job.get('location'))]
    if not candidates:
        return {}
    cache = load_similar_role_history(state)
    summaries = cache['summaries']
    for key in candidates:
        if key not in summaries:
            matches = cache['index'].find(key)
            summaries[key] = HistorySummary.from_matches(matches) if matches else None
    return {key: summaries[key] for key in candidates if summaries[key] is not None}
