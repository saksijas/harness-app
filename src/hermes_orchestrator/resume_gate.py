"""The PreToolUse ``SendMessage`` resume gate (correction d1dc74cc).

The Merger's packet (P1, Critical): ``hook_install.py`` installed
PreToolUse admission only for ``Agent`` even though the committed
native fixture (``tests/fixtures/native_subagent_hooks/hooks.jsonl``)
proves a Claude Code RESUME is ``SendMessage(to=agent_id)``, not a
second ``Agent`` call -- so a project already at its configured cap
accepted a resume unchecked and ``active_workers`` rose past the limit
the instant the resumed child's own ``SubagentStart``/execution row
landed. ``docs/infra-359-active-workers.md`` section 7.1 ("Resume") is
the durable design this module implements; see also section 7.3
("Worker count (exact)").

:func:`decide_resume` is the ONE authoritative transaction: it proves
the resume belongs to the exact still-active cell and session, resolves
one configured limit, and commits at most one exact launch reservation
-- a ``lead_children`` row in state ``reserved``, bound to the
SendMessage call's own ``tool_use_id``, exactly mirroring the shape a
``subagent_packets`` reservation has for an ``Agent`` launch. A stale or
deactivated session identity and a full cap both produce typed refusals
with zero writes; a replayed identical payload is a structural no-op
(the partial unique indexes migration 0113 added -- at most one
``reserved`` row per child, at most one row per ``tool_use_id`` in a
session -- make replay detection exact rather than heuristic).

This module never enforces resumes retroactively from ``SubagentStart``:
the gate is the ONLY place a resume is ever refused, and it must run
BEFORE the runtime restarts the child, not after.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.execution_occupancy import active_workers
from hermes_orchestrator.lead_children import _bound_cell, has_managed_history


@dataclass(frozen=True, slots=True)
class ResumeDecision:
    """The outcome of one :func:`decide_resume` call.

    ``allowed`` is what the CLI hook turns into an exit code (0 allows
    the SendMessage tool call, 2 blocks it). ``reserved`` is True only
    when this call itself committed a new ``reserved`` execution row;
    every other outcome -- including every ``allowed`` one that is not
    a fresh reservation -- leaves it False. ``child_id``/``execution``
    name the row a reservation or a replay/child_running outcome refers
    to, and are ``None`` when nothing durable was ever identified (an
    unmanaged session or an unmanaged target).
    """

    allowed: bool
    reason: str
    reserved: bool
    child_id: str | None
    execution: int | None


def decide_resume(
    database: Database,
    *,
    session_id: str,
    tool_use_id: str,
    target: str,
    limit_for: Callable[[str], int],
    now: datetime,
) -> ResumeDecision:
    """Rule on one SendMessage resume, in ONE ``BEGIN IMMEDIATE`` transaction.

    ``session_id`` is already the canonical seat session id (the caller
    resolves ``/clear`` translation before calling this); ``target`` is
    the SendMessage ``tool_input.to`` value, unresolved; ``tool_use_id``
    is the SendMessage PreToolUse invocation id; ``limit_for`` resolves
    the project's configured cap and is called AT MOST once, only once
    every earlier no-write case has been ruled out; ``now`` is the
    caller's clock, stamped on a fresh reservation's ``started_at``.

    Order of checks (docs/infra-359-active-workers.md section 8.2,
    correction 138928fb, closing Merger packet P2):

    1. No ACTIVE cell bound to ``session_id``. Three session shapes:

       * NO managed history at all for the session (no ``project_cells``
         row and no ``lead_children`` row names it, in ANY state) ->
         ``allowed=True``, ``"unmanaged_session"``, zero writes -- the
         hook must be inert for an ordinary human session exactly like
         ``child_started`` is.
       * A FORMERLY managed session (a ``project_cells`` row in a
         non-active state, or any ``lead_children`` row, names this
         session while no active cell does -- the cell was deactivated
         or replaced) -> ``allowed=False``, typed
         ``"stale_managed_session"``, zero writes. ``_bound_cell``
         returning no row is never, by itself, proof the session was
         never managed -- a stale identity is a typed refusal, not
         silent pass-through, or a resume could ride through as
         ``allowed=True`` against no project at all, past whatever cap
         check the (nonexistent) project would otherwise have run.

       Both shapes are decided from this exact ``BEGIN IMMEDIATE``
       transaction's own read, so a cell that deactivates or is
       replaced concurrently is observed fresh, never stale.
    2. ``target`` names no ``lead_children`` row at all in this session
       -> ``allowed=True``, ``"not_a_managed_child"``, zero writes --
       ``main``, a teammate, or a cross-session name are all allowed
       through untouched.
    3. Exact replay, in order:

       * A ``reserved`` execution exists for this child: bound to this
         EXACT ``tool_use_id`` -> ``allowed=True``, ``"replay"``, zero
         writes (the structural no-op migration 0113's partial unique
         index guarantees). Bound to a DIFFERENT ``tool_use_id`` ->
         ``allowed=False``, typed ``"reservation_held_by_other_invocation"``,
         zero writes -- a different invocation is never replay, and the
         gate must never treat "some reservation exists" as license for
         an unrelated SendMessage call to ride along on it.
       * No ``reserved`` execution, but ANY execution of this child
         (``started`` or ``completed``) is already bound to this exact
         ``tool_use_id`` -> ``allowed=True``, ``"replay"``, zero writes.
    4. The child has an open ``started`` execution (not bound to this
       ``tool_use_id`` -- case 3 already matched that) -> the message
       reaches a running child; no reservation is written, one
       ``lead_child.resume_unreserved`` event is appended so the
       decision is durably visible, and ``allowed=True``.
    5. Otherwise: resolve ``limit = limit_for(project_key)`` once, read
       ``active_workers`` once. At the cap -> ``allowed=False``, reason
       ``"active child limit reached (N)"`` (same phrasing
       ``subagent_packets._reserve_in`` uses), zero writes. Under the
       cap -> insert the child's next execution (``MAX(execution) + 1``)
       in state ``reserved``, bound to ``tool_use_id``, ``started_at``
       stamped from ``now``, ``stop_observed = 1`` (nothing to absorb
       yet); append one ``lead_child.resume_reserved`` event (payload
       ``session_id``, ``child_id``, ``execution``, ``tool_use_id``,
       ``limit``, ``active``); return ``allowed=True, reserved=True``.
       The following ``SubagentStart`` for this child moves the row to
       ``started`` (a separate slice's concern -- not written here).
    """

    events = EventStore(database)
    stamp = now.isoformat()
    with database.transaction() as connection:
        cell = _bound_cell(connection, session_id)
        if cell is None:
            if not has_managed_history(connection, session_id):
                return ResumeDecision(
                    allowed=True,
                    reason="unmanaged_session",
                    reserved=False,
                    child_id=None,
                    execution=None,
                )
            return ResumeDecision(
                allowed=False,
                reason="stale_managed_session",
                reserved=False,
                child_id=None,
                execution=None,
            )
        child = target.strip()
        rows = connection.execute(
            "SELECT execution, state, tool_use_id FROM lead_children "
            "WHERE session_id = ? AND child_id = ? ORDER BY execution",
            (session_id, child),
        ).fetchall()
        if not rows:
            return ResumeDecision(
                allowed=True,
                reason="not_a_managed_child",
                reserved=False,
                child_id=None,
                execution=None,
            )
        reserved_row = next(
            (row for row in rows if str(row["state"]) == "reserved"), None
        )
        if reserved_row is not None:
            reserved_tool_use_id = (
                str(reserved_row["tool_use_id"])
                if reserved_row["tool_use_id"] is not None
                else None
            )
            if reserved_tool_use_id == tool_use_id:
                return ResumeDecision(
                    allowed=True,
                    reason="replay",
                    reserved=False,
                    child_id=child,
                    execution=int(reserved_row["execution"]),
                )
            return ResumeDecision(
                allowed=False,
                reason="reservation_held_by_other_invocation",
                reserved=False,
                child_id=child,
                execution=int(reserved_row["execution"]),
            )
        bound_row = next(
            (
                row
                for row in rows
                if row["tool_use_id"] is not None
                and str(row["tool_use_id"]) == tool_use_id
            ),
            None,
        )
        if bound_row is not None:
            return ResumeDecision(
                allowed=True,
                reason="replay",
                reserved=False,
                child_id=child,
                execution=int(bound_row["execution"]),
            )
        started = next(
            (row for row in rows if str(row["state"]) == "started"), None
        )
        if started is not None:
            execution = int(started["execution"])
            events.append(
                connection,
                EventInput(
                    event_type="lead_child.resume_unreserved",
                    aggregate_type="lead_child",
                    aggregate_id=f"{session_id}:{child}",
                    payload={
                        "session_id": session_id,
                        "child_id": child,
                        "execution": execution,
                        "tool_use_id": tool_use_id,
                    },
                ),
            )
            return ResumeDecision(
                allowed=True,
                reason="child_running",
                reserved=False,
                child_id=child,
                execution=execution,
            )
        project_key = str(cell["project_key"])
        limit = int(limit_for(project_key))
        active = active_workers(connection, project_key=project_key).count
        if active >= limit:
            return ResumeDecision(
                allowed=False,
                reason=f"active child limit reached ({limit})",
                reserved=False,
                child_id=child,
                execution=None,
            )
        execution = int(rows[-1]["execution"]) + 1
        connection.execute(
            "INSERT INTO lead_children("
            "session_id, child_id, execution, state, started_at, "
            "completed_at, tool_use_id, stop_observed) "
            "VALUES (?, ?, ?, 'reserved', ?, NULL, ?, 1)",
            (session_id, child, execution, stamp, tool_use_id),
        )
        events.append(
            connection,
            EventInput(
                event_type="lead_child.resume_reserved",
                aggregate_type="lead_child",
                aggregate_id=f"{session_id}:{child}",
                payload={
                    "session_id": session_id,
                    "child_id": child,
                    "execution": execution,
                    "tool_use_id": tool_use_id,
                    "limit": limit,
                    "active": active,
                },
            ),
        )
        return ResumeDecision(
            allowed=True,
            reason="reserved",
            reserved=True,
            child_id=child,
            execution=execution,
        )
