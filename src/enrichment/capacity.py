"""Per-route Lensa caps applied after eligibility and before the slot limit."""

import os


DEFAULT_LENSA_CAP = 3


def lensa_slot_cap(route):
    try:
        return max(0, int(os.getenv(f"ENRICHMENT_LENSA_{route}_CAP", DEFAULT_LENSA_CAP)))
    except ValueError:
        return DEFAULT_LENSA_CAP


def is_lensa(job):
    return str(job.get("source") or "").strip().casefold() == "lensa"


def select_with_lensa_cap(jobs, limit, cap, *, used_lensa=()):
    """Keep order and fill available slots. Previously used keys share the same slot."""
    selected = []
    used = set(used_lensa)
    for job in jobs:
        if limit is not None and len(selected) >= limit:
            break
        if cap is not None and is_lensa(job):
            key = job["record_key"]
            if key not in used and len(used) >= cap:
                continue
            used.add(key)
        selected.append(job)
    return selected
