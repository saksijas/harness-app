"""Per-task port blocks (roadmap 018 W2).

A task that builds gets one block of `Settings.port_block` consecutive ports,
the lowest free one in `Settings.port_range`; its commands see the first as
`SB_PORT_BASE` (core/workspace_env.py). The lease lives in `port_leases`
(`base` is UNIQUE, so two tasks never share a block even under a race) and is
freed when the task closes or the startup sweep finds it closed.
"""

import sqlite3
from typing import Any


def _in_tx(conn: sqlite3.Connection, who: str) -> None:
    if not conn.in_transaction:
        raise AssertionError(f"{who} needs core.tx()")


def leased_base(conn: sqlite3.Connection, task_id: str) -> int | None:
    row = conn.execute(
        "SELECT base FROM port_leases WHERE task_id = ?", (task_id,)
    ).fetchone()
    return int(row["base"]) if row else None


def block_count(settings: Any) -> int:
    lo, hi = settings.port_range
    return max((hi - lo + 1) // settings.port_block, 0)


def leased_count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM port_leases").fetchone()[0])


def lease_ports_tx(conn: sqlite3.Connection, task_id: str, settings: Any) -> int | None:
    """The task's block base: its existing lease, else the lowest free one;
    None when every block of the range is leased."""
    _in_tx(conn, "lease_ports_tx")
    if (have := leased_base(conn, task_id)) is not None:
        return have
    lo, hi = settings.port_range
    taken = {r["base"] for r in conn.execute("SELECT base FROM port_leases")}
    for base in range(lo, hi - settings.port_block + 2, settings.port_block):
        if base not in taken:
            conn.execute(
                "INSERT INTO port_leases (task_id, base, leased_at)"
                " VALUES (?, ?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))",
                (task_id, base),
            )
            return base
    return None


def free_ports_tx(conn: sqlite3.Connection, task_id: str) -> bool:
    """Release the task's block; whether it had one."""
    _in_tx(conn, "free_ports_tx")
    cur = conn.execute("DELETE FROM port_leases WHERE task_id = ?", (task_id,))
    return cur.rowcount > 0
