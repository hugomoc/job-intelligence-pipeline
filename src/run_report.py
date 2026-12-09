"""Per-run enrichment and scoring report (read-only; never fails a run)."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, time, timezone

from src.database import get_connection
from src.job_title_filter import classify_job_title

RELEVANT_TITLE_CATEGORIES = frozenset({"STRONG_MATCH", "POSSIBLE_MATCH"})


@dataclass(frozen=True)
class FreshCoverage:
    new_relevant: int
    attempted: int
    scored: int


@dataclass(frozen=True)
class RunReport:
    attempts: int
    descriptions_recovered: int
    newly_scored: int
    policy_skipped: int
    fresh: FreshCoverage | None

    @property
    def recovery_rate(self) -> float | None:
        return self.descriptions_recovered / self.attempts if self.attempts else None

    def as_dict(self) -> dict:
        return dict(asdict(self), recovery_rate=self.recovery_rate)

    def lines(self) -> tuple[str, ...]:
        rate = "n/a" if self.recovery_rate is None else f"{self.recovery_rate:.0%}"
        fresh = ("unavailable" if self.fresh is None else
                 f"{self.fresh.new_relevant} new relevant today; attempted {self.fresh.attempted}; "
                 f"scored {self.fresh.scored}")
        return (
            "Run report",
            f"Attempts: {self.attempts}",
            f"Descriptions recovered: {self.descriptions_recovered}",
            f"Recovery rate: {rate}",
            f"Newly scored jobs (any verdict): {self.newly_scored}",
            f"Fresh coverage: {fresh}",
            f"Policy-skipped: {self.policy_skipped}",
        )


def _local_day_start(now: datetime) -> datetime:
    local = now.astimezone() if now.tzinfo is None else now
    return datetime.combine(local.date(), time.min, tzinfo=local.tzinfo).astimezone(timezone.utc)


def _table_exists(connection, name: str) -> bool:
    return bool(connection.execute(
        "SELECT 1 FROM information_schema.tables WHERE table_name = ?", [name]).fetchone())


def fresh_coverage(now: datetime | None = None) -> FreshCoverage:
    """Relevant postings first discovered today (local day): attempted and scored.

    Relevant uses the queue's own rule: status New and a strong or possible
    title match. Scored means any saved AI score, whatever its verdict.
    """
    day_start = _local_day_start(now or datetime.now().astimezone())
    with get_connection() as connection:
        rows = connection.execute(
            "SELECT record_key, title FROM raw_jobs WHERE discovered_at >= ?", [day_start]).fetchall()
        keys = [key for key, title in rows
                if classify_job_title(title).category in RELEVANT_TITLE_CATEGORIES
                and classify_job_title(title).matched_pattern is not None]
        if keys and _table_exists(connection, "application_status"):
            handled = {key for key, status in connection.execute(
                "SELECT record_key, status FROM application_status WHERE record_key IN (SELECT unnest(?))",
                [keys]).fetchall() if str(status or "new").lower() != "new"}
            keys = [key for key in keys if key not in handled]
        attempted: set[str] = set()
        scored: set[str] = set()
        if keys and _table_exists(connection, "job_enrichment_attempts"):
            attempted = {key for (key,) in connection.execute(
                "SELECT record_key FROM job_enrichment_attempts WHERE last_attempted_at IS NOT NULL "
                "AND record_key IN (SELECT unnest(?))", [keys]).fetchall()}
        if keys:
            for table, condition in (("candidate_assessments", "completed_at IS NOT NULL"),
                                     ("resume_job_scores", "overall_score IS NOT NULL")):
                if _table_exists(connection, table):
                    scored |= {key for (key,) in connection.execute(
                        f"SELECT DISTINCT record_key FROM {table} WHERE {condition} "
                        "AND record_key IN (SELECT unnest(?))", [keys]).fetchall()}
    return FreshCoverage(new_relevant=len(keys), attempted=len(attempted), scored=len(scored))


def build_run_report(enrichment_summary, newly_scored: int, now: datetime | None = None) -> RunReport:
    try:
        fresh = fresh_coverage(now)
    except Exception as error:  # Reporting only; never fails a completed run.
        print(f"Fresh coverage unavailable: {type(error).__name__}")
        fresh = None
    return RunReport(
        attempts=int(enrichment_summary.jobs_processed),
        descriptions_recovered=int(enrichment_summary.descriptions_updated),
        newly_scored=int(newly_scored),
        policy_skipped=int(getattr(enrichment_summary, "policy_skipped", 0)),
        fresh=fresh,
    )
