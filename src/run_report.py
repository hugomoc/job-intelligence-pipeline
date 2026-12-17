"""Per-run enrichment and scoring report, built from the run's own results."""

from __future__ import annotations

from dataclasses import asdict, dataclass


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


def fresh_coverage(cohort, processed_record_keys, scored_record_keys) -> FreshCoverage | None:
    """Fresh postings attempted and newly scored in this run.

    The cohort (Pacific Time day, exact postings) is fixed when the run's plan
    loads. A posting counts as attempted or scored when any of its records was
    processed, or had a score saved, by this run.
    """
    if cohort is None:
        return None
    processed, scored = set(processed_record_keys or ()), set(scored_record_keys or ())
    return FreshCoverage(
        new_relevant=len(cohort),
        attempted=sum(bool(processed.intersection(members)) for members in cohort.values()),
        scored=sum(bool(scored.intersection(members)) for members in cohort.values()),
    )


def build_run_report(enrichment_summary, newly_scored: int, scored_record_keys=()) -> RunReport:
    # None: a scoring-only run, which attempts no enrichment (P16).
    return RunReport(
        attempts=int(getattr(enrichment_summary, "jobs_processed", 0)),
        descriptions_recovered=int(getattr(enrichment_summary, "descriptions_updated", 0)),
        newly_scored=int(newly_scored),
        policy_skipped=int(getattr(enrichment_summary, "policy_skipped", 0)),
        fresh=fresh_coverage(getattr(enrichment_summary, "fresh_cohort", None),
                             getattr(enrichment_summary, "processed_record_keys", ()), scored_record_keys),
    )
