"""Helper requests (migration 18): one row per `request_agent` call. Every
`*_tx` helper needs `core.tx()`; reads take the connection. Nothing here
starts a run."""

import sqlite3
from dataclasses import dataclass, fields
from datetime import datetime

from switchboard.core.store import iso, new_id

OPEN_STATES = ("requested", "waiting_capacity", "running")
# Waiting for the operator, not for a run; it ends in started or dismissed.
PROPOSED = "proposed"
TERMINAL_STATES = (
    "done", "failed", "timed_out", "refused", "dismissed", "started",
)  # fmt: skip

# The only moves a request makes. A proposal reaches `running` never: the
# operator's tap makes it `started`. Terminal states move nowhere.
ALLOWED: dict[str, frozenset[str]] = {
    "requested": frozenset({"waiting_capacity", "running", "proposed", "refused"}),
    "waiting_capacity": frozenset({"running", "refused", "timed_out"}),
    "running": frozenset({"done", "failed", "timed_out"}),
    "proposed": frozenset({"started", "dismissed"}),
} | {state: frozenset() for state in TERMINAL_STATES}


@dataclass(frozen=True)
class HelperRow:
    id: str
    parent_task_id: str
    parent_run_id: str
    kind: str
    brief: str
    state: str
    reason: str | None
    child_task_id: str | None
    seen_sha: str | None
    result: str | None
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "HelperRow":
        return cls(**{f.name: row[f.name] for f in fields(cls)})


def _in_tx(conn: sqlite3.Connection, who: str) -> None:
    if not conn.in_transaction:
        raise AssertionError(f"{who} needs core.tx()")


def get(conn: sqlite3.Connection, helper_id: str) -> HelperRow | None:
    row = conn.execute(
        "SELECT * FROM helper_requests WHERE id = ?", (helper_id,)
    ).fetchone()
    return HelperRow.from_row(row) if row else None


def for_parent(conn: sqlite3.Connection, task_id: str) -> list[HelperRow]:
    """Every request of a parent task, oldest first."""
    rows = conn.execute(
        "SELECT * FROM helper_requests WHERE parent_task_id = ?"
        " ORDER BY created_at, rowid",
        (task_id,),
    )
    return [HelperRow.from_row(r) for r in rows]


def open_count(conn: sqlite3.Connection, task_id: str) -> int:
    """Requests of a parent that are requested, waiting for capacity or
    running."""
    marks = ",".join("?" * len(OPEN_STATES))
    row = conn.execute(
        f"SELECT COUNT(*) FROM helper_requests"
        f" WHERE parent_task_id = ? AND state IN ({marks})",
        (task_id, *OPEN_STATES),
    ).fetchone()
    return int(row[0])


def total_count(conn: sqlite3.Connection, task_id: str) -> int:
    """Every request a parent ever made, whatever became of it."""
    row = conn.execute(
        "SELECT COUNT(*) FROM helper_requests WHERE parent_task_id = ?", (task_id,)
    ).fetchone()
    return int(row[0])


def new_request_tx(
    conn: sqlite3.Connection,
    *,
    parent_task_id: str,
    parent_run_id: str,
    kind: str,
    brief: str,
    now: datetime,
) -> HelperRow:
    _in_tx(conn, "new_request_tx")
    helper_id = new_id("h")
    at = iso(now)
    conn.execute(
        "INSERT INTO helper_requests(id, parent_task_id, parent_run_id, kind,"
        " brief, state, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, 'requested', ?, ?)",
        (helper_id, parent_task_id, parent_run_id, kind, brief, at, at),
    )
    row = get(conn, helper_id)
    assert row is not None
    return row


def set_state_tx(
    conn: sqlite3.Connection,
    helper_id: str,
    state: str,
    *,
    now: datetime,
    reason: str | None = None,
    child_task_id: str | None = None,
    seen_sha: str | None = None,
    result: str | None = None,
) -> bool:
    """Move a request along `ALLOWED`. False when it is missing or the move is
    not allowed (terminal states never change). Given fields overwrite; omitted
    ones stay, and a child task already attached stays (one child per
    request)."""
    _in_tx(conn, "set_state_tx")
    if state not in ALLOWED:
        raise ValueError(f"unknown helper state {state!r}")
    current = get(conn, helper_id)
    if current is None or state not in ALLOWED[current.state]:
        return False
    conn.execute(
        "UPDATE helper_requests SET state = ?, reason = COALESCE(?, reason),"
        " child_task_id = COALESCE(child_task_id, ?),"
        " seen_sha = COALESCE(?, seen_sha), result = COALESCE(?, result),"
        " updated_at = ? WHERE id = ?",
        (state, reason, child_task_id, seen_sha, result, iso(now), helper_id),
    )
    return True
