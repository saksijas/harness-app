"""INFRA-402: shared helpers for the pending-operator-decision gate tests.

Every work gate (activation, development targeting, harness follow-up,
the runnable ranking) is exercised through its real entry point with a
pending decision of the informational ``response_watchdog_uncertain``
category (the operation proceeds and writes exactly what it writes with
no decision at all) and with a pending decision of another category
(the operation refuses exactly as before, with zero writes).
"""

from __future__ import annotations

from hermes_orchestrator.db import Database

WATCHDOG_UNCERTAIN = "response_watchdog_uncertain"
#: Every category the runtime raises today that is NOT informational,
#: plus ``None`` (a row older than the category column).
GATING_CATEGORIES: tuple[str | None, ...] = (
    None,
    "authority",
    "coordinator_action",
    "response_watchdog_login_expired",
    "response_watchdog_destination_refused",
    "response_watchdog_identity_unverified",
)


def seed_decision(
    database: Database,
    *,
    issue_id: str,
    category: str | None,
    project_key: str = "demo",
    cell_id: str = "cell-demo",
    session_id: str = "session-1",
    status: str = "pending",
    decision_id: str | None = None,
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO operator_decisions("
            "decision_id, issue_id, project_key, cell_id, session_id, "
            "actor, choice, status, recorded_at, category) "
            "VALUES (?, ?, ?, ?, ?, 'operator', 'hold', ?, ?, ?)",
            (
                decision_id or f"decision-{issue_id}-{category}",
                issue_id,
                project_key,
                cell_id,
                session_id,
                status,
                "2026-08-01T00:00:00+00:00",
                category,
            ),
        )


def write_shape(database: Database) -> dict[str, object]:
    """Everything durable except the decision rows themselves: the row
    count of every table and the ordered (event_type, aggregate_type)
    journal. Two runs that wrote the same things compare equal; ids and
    timestamps never enter the comparison."""

    tables = [
        str(row[0])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' AND name != 'operator_decisions' "
            "ORDER BY name"
        ).fetchall()
    ]
    counts = {
        table: int(database.scalar(f'SELECT COUNT(*) FROM "{table}"') or 0)
        for table in tables
    }
    journal = [
        (str(row[0]), str(row[1]))
        for row in database.execute(
            "SELECT event_type, aggregate_type FROM events ORDER BY sequence ASC"
        ).fetchall()
    ]
    return {"counts": counts, "journal": journal}


def full_dump(database: Database) -> dict[str, list[tuple[object, ...]]]:
    """Every row of every table -- the zero-write proof for a refusal."""

    tables = [
        str(row[0])
        for row in database.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    return {
        table: [
            tuple(row)
            for row in database.execute(
                f'SELECT * FROM "{table}" ORDER BY rowid'
            ).fetchall()
        ]
        for table in tables
    }
