"""Frozen daily cohort. Outcomes partition eligible groups and their New records."""
from collections import Counter, defaultdict
import time


OUTCOMES = (
    "completed", "unsuccessful", "pending_paid_search", "provider_deferred", "host_cooldown", "rate_limit",
    "manual_limit", "dispatch_policy", "persistence_error", "unfinished",
)
OUTSTANDING = ("pending_paid_search", "provider_deferred", "host_cooldown", "rate_limit", "manual_limit",
               "persistence_error", "unfinished")
FIELDS = ("inventory", "policy_excluded", "eligible", "selected", "attempted",
          "recovered", "remaining", *OUTCOMES)

WAITS_FOR = (("a search", ("pending_paid_search",)), ("the search provider", ("provider_deferred",)),
             ("a limited site", ("host_cooldown",)), ("a later run", ("rate_limit", "manual_limit", "unfinished")))
STOPPED = {"time_limit": "the time limit was reached", "interruption": "the run was interrupted",
           "global_rate_limit": "several sites limited us, so the run stopped early"}


def waiting_text(postings) -> str:
    """For example "26 jobs wait for a search, 16 for a limited site". Empty when none waits."""
    parts = []
    for what, names in WAITS_FOR:
        if count := sum(postings.get(name, 0) for name in names):
            verb = "" if parts else " job waits" if count == 1 else " jobs wait"
            parts.append(f"{count}{verb} for {what}")
    if count := postings.get("persistence_error", 0):
        parts.append(f"{count}{'' if parts else ' job' if count == 1 else ' jobs'} could not be saved")
    return ", ".join(parts)


def status_text(report) -> str:
    """The queue's status in plain words."""
    if report["status"] == "complete":
        return "complete"
    parts = [STOPPED.get(report["stop_reason"]), waiting_text(report["postings"])]
    return ", ".join(filter(None, parts)) or "the jobs still waiting could not be counted"


def something_failed(report) -> bool:
    """Jobs that wait for a later run are not a failure, and neither is a time limit."""
    return report["status"] != "complete" and bool(
        report["postings"]["persistence_error"] or report["stop_reason"] in ("global_rate_limit", "interruption")
        or not (report["stop_reason"] or report["postings"]["remaining"]))


class Coverage:
    """Raw counts measure represented records, never the number of writes."""
    def __init__(self, continuation=None):
        self.continuation = continuation
        self.total = self._row()
        self.sources = defaultdict(self._row)
        self.places = defaultdict(self._row)
        self.members = {}
        self.cohort = {}
        self.pending = {}
        self.started = time.monotonic()
        self.active = None
        self.planned = False

    @staticmethod
    def _row():
        return dict(search_requests=0, processing_ms=0,
                    postings=Counter(dict.fromkeys(FIELDS, 0)), records=Counter(dict.fromkeys(FIELDS, 0)))

    def _add(self, key, **counts):
        for unit, source, place, n in self.members[key]:
            for row in (self.total, self.sources[source], self.places[place]):
                for name, count in counts.items():
                    row[unit][name] += count * n

    def plan(self, groups, ordered, selected, candidate, unhandled, representative):
        from src.enrichment.daily_queue import location_group
        self.planned = True
        selected_keys = {j["record_key"] for j in selected}
        candidates = {job["record_key"]: job for job in ordered}
        for members in groups.values():
            available = unhandled(members)
            job = next((candidates[m["record_key"]] for m in available
                        if m["record_key"] in candidates), None)
            rep = job or representative(available or members)
            key = rep["record_key"]
            labels = {m["record_key"]: (str(m.get("source") or "unknown"),
                                        location_group([m], candidate)) for m in members}
            # Posting totals: the representative's source and the location group of the whole
            # job. Each raw observation keeps its own source and location group.
            place = job.get("geographic_priority") if job else None
            self.members[key] = [("postings", labels[key][0], place or location_group(members, candidate), 1)]
            raw = Counter(labels.values())
            self.members[key].extend(("records", *pair, n) for pair, n in raw.items())
            self._add(key, inventory=1)
            if job is None:
                self._add(key, policy_excluded=1)
                del self.members[key]
                continue
            # Handled aliases in a disputed group cannot inherit a New dispatch.
            eligible = Counter(labels[m["record_key"]] for m in available)
            self.cohort.update((m["record_key"], key) for m in available)
            for pair, n in (raw - eligible).items():
                for row in (self.total, self.sources[pair[0]], self.places[pair[1]]):
                    row["records"]["policy_excluded"] += n
            self.members[key][1:] = [("records", *pair, n) for pair, n in eligible.items()]
            selected_here = key in selected_keys
            self._add(key, eligible=1, selected=int(selected_here))
            if selected_here:
                self.pending[key] = None
            else:
                self._add(key, manual_limit=1, remaining=1)

    def begin(self, job, budget):
        self.active = job["record_key"], budget.attempted, time.monotonic()
        self._add(job["record_key"], attempted=1)

    def record(self, job, outcome, budget, recovered=False):
        key = job["record_key"]
        self.pending.pop(key)
        self._add(key, **{outcome: 1}, remaining=int(outcome in OUTSTANDING), recovered=int(recovered))
        self._end_turn(budget)
        if self.continuation:
            self.continuation.advance()

    def _end_turn(self, budget):
        if self.active:
            key, before, start = self.active
            _, source, place, _ = self.members[key][0]
            elapsed = int((time.monotonic() - start) * 1000)
            for row in (self.total, self.sources[source], self.places[place]):
                row["search_requests"] += budget.attempted - before
                row["processing_ms"] += elapsed
            self.active = None

    def remaining_eligible(self, inventory, **options):
        """Use current group evidence, then project onto the frozen cohort."""
        from src.targeted_enrichment import plan_daily_enrichment, processing_groups, _unhandled_members
        rows = list(inventory)
        runnable, _ = plan_daily_enrichment(rows, prioritize=False, **options)
        keys = {j["record_key"] for j in runnable}
        remaining = [m["record_key"] for group in processing_groups(rows).values()
                     if any(m["record_key"] in keys for m in group)
                     for m in _unhandled_members(group) if m["record_key"] in self.cohort]
        return dict(records=len(remaining), postings=len({self.cohort[k] for k in remaining}))

    def finish(self, budget, reason=None):
        if self.continuation:
            self.continuation.close()
        self._end_turn(budget)
        for key in self.pending:
            category = "rate_limit" if reason == "global_rate_limit" else "unfinished"
            self._add(key, **{category: 1}, remaining=1)
        self.pending.clear()
        for row in (self.total, *self.sources.values(), *self.places.values()):
            for unit in ("postings", "records"):
                counts = row[unit]
                if (counts["eligible"] != sum(counts[k] for k in OUTCOMES)
                        or counts["inventory"] != counts["eligible"] + counts["policy_excluded"]):
                    raise RuntimeError("Unreconciled enrichment cohort")
        status = ("interrupted" if reason else "incomplete" if self.total["postings"]["remaining"]
                  else "complete")
        return dict(status=status, stop_reason=reason, **self.total,
                    by_source=dict(self.sources), by_geography=dict(self.places),
                    duration_ms=int((time.monotonic()-self.started)*1000),
                    continuation_warning=bool(self.continuation and self.continuation.warning))
