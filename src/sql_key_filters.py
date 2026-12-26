"""Connection-local snapshots for stateful SQL membership filters.

DuckDB Python UDFs are registered in the shared database catalog, not
per connection. A temporary table and macro keep each loader's snapshot
private to its own connection and preserve the original predicates.
"""
from __future__ import annotations


_FILTERS = {
    "candidate_has_completed": False,
    "automatic_status_is_new": True,
    "description_attachment_active": False,
    "found_by_board_search": False,
}


def register_key_filter(connection, name: str, keys) -> None:
    """Register a known, connection-local membership (or nonmembership) filter."""
    negate = _FILTERS[name]
    table = f"_ji_{name}_keys"
    connection.execute(
        f"CREATE OR REPLACE TEMP TABLE {table} AS "
        "SELECT unnest(?::VARCHAR[]) AS record_key",
        [list(keys)],
    )
    member = (f"COALESCE(key_arg IN (SELECT local_keys.record_key "
              f"FROM temp.main.{table} AS local_keys), FALSE)")
    expression = f"NOT ({member})" if negate else member
    connection.execute(
        f"CREATE OR REPLACE TEMP MACRO {name}(key_arg) AS ({expression})"
    )
