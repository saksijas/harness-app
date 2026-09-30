"""Durable Coordinator boundary-restart requests (INFRA-571).

The claude-code Coordinator runs inside a marked pane and may not drive
its own workspace lifecycle (``orchestrator_pane_marked``). At a
boundary it asks for a clean restart through the ``hermes-command``
intent ``request_coordinator_restart``, then rewrites its progress log
(``handoffs/coordinator.md``). The daemon's next maintenance tick
(``OrchestratorWorkspaceLifecycle._adopt``) respawns the proven pane
into a fresh session that resumes from that log, and only then settles
the request.

The request lives in the append-only ``events`` journal, one aggregate
(``coordinator_seat``/``coordinator``), so it needs no schema change:

* ``coordinator.restart_requested`` opens a request; ``request_id`` is
  its event id. At most one is pending: requesting again while one is
  pending returns the pending one (idempotent).
* ``coordinator.boundary_restarted`` settles it after a successful
  respawn; ``coordinator.restart_request_discarded`` settles it without
  a restart (a crash respawn or fresh create that already started a new
  session, a non-claude-code runtime, or an explicit cancel).

A request is pending while it is the newest ``restart_requested`` event
and no settling event names it. Settling is a compare-and-swap on the
exact ``request_id`` inside one immediate transaction, so a replayed
tick or a second consumer settles it at most once.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

AGGREGATE_TYPE = "coordinator_seat"
AGGREGATE_ID = "coordinator"
REQUESTED = "coordinator.restart_requested"
RESTARTED = "coordinator.boundary_restarted"
DISCARDED = "coordinator.restart_request_discarded"
_SETTLED = (RESTARTED, DISCARDED)


@dataclass(frozen=True, slots=True)
class RestartRequest:
    """One pending boundary-restart request."""

    request_id: str
    requested_at: str
    requested_by: str | None

    @property
    def requested_at_epoch(self) -> float:
        return datetime.fromisoformat(self.requested_at).timestamp()

    def as_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "requested_at": self.requested_at,
            "requested_by": self.requested_by,
        }


class CoordinatorRestartRequests:
    """Open, read and settle the Coordinator's restart requests."""

    def __init__(self, database: Database, events: EventStore | None = None) -> None:
        self._database = database
        self._events = events or EventStore(database)

    def pending(self) -> RestartRequest | None:
        return _pending(self._database)

    def request(self, *, requested_by: str | None = None) -> dict[str, Any]:
        """Open a request, or return the one already pending."""

        with self._database.transaction() as connection:
            existing = _pending(connection)
            if existing is not None:
                return {**existing.as_dict(), "state": "pending", "replayed": True}
            record = self._events.append(
                connection,
                EventInput(
                    event_type=REQUESTED,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=AGGREGATE_ID,
                    payload={"requested_by": requested_by},
                ),
            )
        return {
            "request_id": record.event_id,
            "requested_at": record.occurred_at,
            "requested_by": requested_by,
            "state": "pending",
            "replayed": False,
        }

    def cancel(self, *, requested_by: str | None = None) -> dict[str, Any]:
        """Discard the pending request, if any (the clearing command)."""

        pending = self.pending()
        if pending is None:
            return {"state": "none_pending"}
        settled = self.settle(
            pending.request_id,
            "discarded",
            reason="cancelled",
            detail={"cancelled_by": requested_by},
        )
        return {
            **pending.as_dict(),
            "state": "cancelled" if settled else "already_settled",
        }

    def settle(
        self,
        request_id: str,
        outcome: Literal["restarted", "discarded"],
        *,
        reason: str,
        detail: dict[str, Any] | None = None,
    ) -> bool:
        """Settle ``request_id`` exactly once; ``False`` when it is no
        longer the pending request (already settled or superseded)."""

        with self._database.transaction() as connection:
            current = _pending(connection)
            if current is None or current.request_id != request_id:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type=RESTARTED if outcome == "restarted" else DISCARDED,
                    aggregate_type=AGGREGATE_TYPE,
                    aggregate_id=AGGREGATE_ID,
                    correlation_id=request_id,
                    payload={
                        "request_id": request_id,
                        "reason": reason,
                        **(detail or {}),
                    },
                ),
            )
        return True


def _pending(connection: Any) -> RestartRequest | None:
    row = connection.execute(
        "SELECT event_id, occurred_at, payload_json FROM events "
        "WHERE aggregate_type = ? AND aggregate_id = ? AND event_type = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (AGGREGATE_TYPE, AGGREGATE_ID, REQUESTED),
    ).fetchone()
    if row is None:
        return None
    request_id = str(row["event_id"])
    settled = connection.execute(
        "SELECT 1 FROM events "
        "WHERE aggregate_type = ? AND aggregate_id = ? "
        "AND event_type IN (?, ?) AND correlation_id = ? LIMIT 1",
        (AGGREGATE_TYPE, AGGREGATE_ID, *_SETTLED, request_id),
    ).fetchone()
    if settled is not None:
        return None
    payload = json.loads(row["payload_json"])
    requested_by = payload.get("requested_by")
    return RestartRequest(
        request_id=request_id,
        requested_at=str(row["occurred_at"]),
        requested_by=None if requested_by is None else str(requested_by),
    )
