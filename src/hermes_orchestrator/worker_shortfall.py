"""INFRA-606 outcome 3: a lead running fewer workers than its target
while bindable work waits is nudged once, at its Stop.

Checked at every lead Stop (``cli._intake_poll_decision``), from the
authorities that already exist -- nothing here counts or selects on its
own:

* active -- ``execution_occupancy.active_workers(project).count``, the
  one number every capacity gate compares;
* target -- the configured slot limit (default six), the same integer the
  refill and graph use;
* waiting -- ``lead_wakes.slot_refill_selection``: the graph's own
  bindable targets for THIS seat's cell.

A shortfall is ``active < target`` with at least one waiting target and
no host memory-pressure hold (a held host offers no slot, so naming one
would contradict the refill).

Dedupe -- (session, short / not short): one ``lead_seat.worker_shortfall``
event is journaled on the session only when that state flips, and only
the flip INTO a shortfall returns the nudge line. A count change while
still short says nothing new. The refill wake itself is untouched.

The operator-facing status line and the scheduler's own shortfall type
belong to INFRA-601 (``scheduler.WorkerShortfall``); this module is only
the Stop-time nudge.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

EVENT = "lead_seat.worker_shortfall"
AGGREGATE_TYPE = "lead_session"
_TARGETS_SHOWN = 5


@dataclass(frozen=True, slots=True)
class Shortfall:
    project_key: str
    active: int
    target: int
    waiting: tuple[str, ...]

    def line(self) -> str:
        shown = ", ".join(self.waiting[:_TARGETS_SHOWN])
        more = len(self.waiting) - _TARGETS_SHOWN
        return (
            f"HARNESS worker shortfall: {self.active}/{self.target} workers "
            f"active in {self.project_key} while {len(self.waiting)} bindable "
            f"target(s) wait ({shown}{f', +{more} more' if more > 0 else ''}); "
            "launch them (see work-context)."
        )


def measure(
    database: Database,
    session_id: str,
    *,
    slot_limit: Callable[[str], int],
    host_policy: object | None = None,
    now: datetime | None = None,
) -> tuple[str, str, Shortfall | None] | None:
    """``(cell_id, project_key, shortfall-or-None)`` for the session's
    active cell, or ``None`` when the session has no active cell."""

    # TODO(INFRA-601): once INFRA-601 lands, replace this computation with
    # ``scheduler.project_worker_shortfall`` so the nudge and the status
    # line read one shortfall authority.
    from hermes_orchestrator.execution_occupancy import active_workers
    from hermes_orchestrator.lead_wakes import slot_refill_selection
    from hermes_orchestrator.resources import host_pressure_hold

    row = database.execute(
        "SELECT cell_id, project_key FROM project_cells "
        "WHERE session_id = ? AND state = 'active' "
        "ORDER BY updated_at DESC, rowid DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    if row is None:
        return None
    cell_id, project_key = str(row["cell_id"]), str(row["project_key"])
    moment = now or datetime.now(UTC)
    target = int(slot_limit(project_key))
    active = active_workers(database, project_key=project_key).count
    if active >= target:
        return cell_id, project_key, None
    if host_pressure_hold(database, now=moment, policy=host_policy) is not None:  # type: ignore[arg-type]
        return cell_id, project_key, None
    targets, _fingerprint = slot_refill_selection(
        database,
        project_key=project_key,
        cell_id=cell_id,
        session_id=session_id,
        now=moment,
        slot_limit=target,
    )
    if not targets:
        return cell_id, project_key, None
    waiting = tuple(item.packet_id or item.issue_id for item in targets)
    return (
        cell_id,
        project_key,
        Shortfall(
            project_key=project_key, active=active, target=target, waiting=waiting
        ),
    )


def _latest_short(reader: object, session_id: str) -> bool | None:
    row = reader.execute(  # type: ignore[attr-defined]
        "SELECT payload_json FROM events WHERE event_type = ? "
        "AND aggregate_type = ? AND aggregate_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (EVENT, AGGREGATE_TYPE, session_id),
    ).fetchone()
    if row is None:
        return None
    return bool(json.loads(row["payload_json"]).get("shortfall"))


def check_at_stop(
    database: Database,
    session_id: str,
    *,
    slot_limit: Callable[[str], int],
    host_policy: object | None = None,
    now: datetime | None = None,
) -> str | None:
    """Record a flip of the session's short / not-short state; the nudge
    line on a flip into a shortfall, else ``None``."""

    measured = measure(
        database, session_id, slot_limit=slot_limit, host_policy=host_policy, now=now
    )
    if measured is None:
        return None
    cell_id, project_key, shortfall = measured
    short = shortfall is not None
    events = EventStore(database)
    with database.transaction() as connection:
        latest = _latest_short(connection, session_id)
        # A first "not short" is the default state: nothing to journal.
        if latest == short or (latest is None and not short):
            return None
        events.append(
            connection,
            EventInput(
                event_type="lead_seat.worker_shortfall",
                aggregate_type=AGGREGATE_TYPE,
                aggregate_id=session_id,
                actor="stop-callback",
                payload={
                    "shortfall": short,
                    "project_key": project_key,
                    "cell_id": cell_id,
                    "active": None if shortfall is None else shortfall.active,
                    "target": None if shortfall is None else shortfall.target,
                    "waiting": [] if shortfall is None else list(shortfall.waiting),
                },
            ),
        )
    return None if shortfall is None else shortfall.line()
