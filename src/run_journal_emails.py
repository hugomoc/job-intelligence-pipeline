"""01-emails lines (J-07): each folder, each email and each job read from it. Reporting only.

Only the subject of an email is written, never its body or its sender's address.
"""
from __future__ import annotations

from src import run_journal as rj

STEP = "01-emails"
NOT_A_JOB_ALERT, NO_JOBS_READ, NOT_READ, UNCLEAR = ("not a job alert", "job alert, but no jobs read",
                                                    "could not be read", "unclear")


def _subject(message) -> str:
    return str((message or {}).get("subject") or "(no subject)")


def folder_note(text: str) -> None:
    rj.step_note(text, step=STEP)


def folder_failed(folder, source_name, error) -> None:
    rj.error(error, step=STEP, what=f"reading folder {folder} ({source_name}); its emails stay for the next run",
             job={})


def not_retrieved(source, message) -> None:
    def write():
        reason = str((message or {}).get("retrieval_reason") or "the email could not be downloaded")
        rj.note(f"Email not read ({reason}); it stays for the next run: \"{_subject(message)}\".", step=STEP, job={})
        journal = rj.current()
        if journal is not None:
            journal.email(source=source, subject=_subject(message), group=NOT_READ, reason=reason)
    rj.guarded(write)


def already_read(source, message) -> None:
    rj.guarded(lambda: rj.note(f"Email skipped, already read in an earlier run: \"{_subject(message)}\".",
                               step=STEP, job={}))


def parse_failed(source, message, error) -> None:
    def write():
        rj.error(error, step=STEP, job={}, what=f"reading the jobs of the {source} email \"{_subject(message)}\"; "
                                                "it is not marked as read and is tried again next run")
        journal = rj.current()
        if journal is not None:
            journal.email(source=source, subject=_subject(message), group=NOT_READ, reason=str(error))
    rj.guarded(write)


def no_jobs(source, message, classification) -> None:
    """An email that gave no job, grouped by the evidence the parser already gives (never guessed)."""
    def write():
        group = {"confirmed_non_job": NOT_A_JOB_ALERT, "confirmed_job": NO_JOBS_READ}.get(classification, UNCLEAR)
        rj.note(f"Email read, no job in it ({group}); it is not marked as read: \"{_subject(message)}\".",
                step=STEP, job={})
        journal = rj.current()
        if journal is not None:
            journal.email(source=source, subject=_subject(message), group=group)
    rj.guarded(write)


def read(source, message, jobs) -> None:
    def write():
        rj.count("job_observations", len(jobs))
        rj.note(f"Email read: {len(jobs)} job(s) in \"{_subject(message)}\".", step=STEP, job={})
    rj.guarded(write)


def saved(source, message, inserted, duplicates) -> None:
    rj.guarded(lambda: rj.note(f"Email marked as read: {inserted} job(s) added, {duplicates} already stored.",
                               step=STEP, job={}))


def stored(job, record_key, classification) -> None:
    """One job read from an email: added, already stored, or added but filtered out (with the reason)."""
    def write():
        journal = rj.current()
        if journal is None:
            return
        row = dict(job, record_key=record_key)
        journal.observed.add(record_key)
        if classification is None:
            journal.result(STEP, row, rj.SKIPPED, "Already stored: this exact job from this email was read before.")
            return
        if classification.category == "FILTERED_OUT":
            journal.result(STEP, row, rj.SKIPPED,
                           f"Added, but filtered out: {classification.reason or 'its title is not a target role'}.")
        else:
            journal.result(STEP, row, rj.SUCCEEDED, f"Added (title: {str(classification.category).lower()}).")
        from src.description_quality import assess_description_quality
        text = str(job.get("description") or "")
        description = ("complete" if text and assess_description_quality(text).full_jd else
                       "partial" if text.strip() else "missing")
        journal.set_results(row, description=description, description_from="the email" if text.strip() else None,
                            worked=False)            # reading an email is not work on the job
    rj.guarded(write)


def store_failed(job, record_key, error) -> None:
    def write():
        rj.error(error, step=STEP, job=dict(job, record_key=record_key),
                 what="saving this job (the email is not marked as read)")
        journal = rj.current()
        if journal is not None:
            journal.left_out[str(record_key)] = ("it could not be saved", "")
    rj.guarded(write)
