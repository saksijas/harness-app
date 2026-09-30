"""INFRA-330: durable system wind-down and explicit resume.

The user can deliberately turn Harness off and back on, preserving
unfinished work for later resumption. "Off" is a resumable operational
state, never cancellation or completion.

One durable record decides it: the single ``system_operating_state`` row
(migration 0100; no row means on). Its ``intent`` (``on``/``off``) is
persisted BEFORE anything stops, and every automatic start or restart
path reads it through :func:`execution_allowed` / :func:`system_hold`:
the scheduler plan, issue dispatch, the Stop-hook idle dispatcher, the
daemon's ``work_ready`` replenish wake, continuation admission (wakes,
child receipts and assignment packets alike), failed-launch reseat,
stalled-lead restart, rotation/takeover, channel restore and reconnect,
hook relaunch, the dead-lead respawn sweep, and the daemon's own startup.
launchd's KeepAlive and a runtime-activation kickstart therefore only
ever bring back an INSPECTION-ONLY daemon while the intent is off: the
durable record, not the process, is the authority, so automatic relaunch
can never undo an intentional off state.

Phases (:data:`PHASES`):

* ``on`` -- normal operation.
* ``winding_down`` -- intent ``off`` recorded; admissions are closed and
  active work is being brought to bounded safe checkpoints. Each
  :func:`advance_wind_down` pass recomputes the exact remaining work
  from the existing journals and custody records (children started,
  owned process leases, worktree leases without current checkpoint
  safety, unfinished reviews, in-flight
  settlements, pending non-projection effects, unresolved activations)
  and names every seat still owing a checkpoint.
* ``off`` -- SAFELY off: the remaining-work inventory is empty, so
  nothing managed is executing and nothing can automatically restart.
  Only an empty inventory earns this phase; a timeout or a missing
  receipt never does.
* ``blocked`` -- intent ``off``, but remaining work or an unconfirmed
  process stop prevents an honest "safely off". The receipt names every
  remaining item and every uncertain effect; the operator may keep
  advancing, wait, or take the separate explicit
  :func:`force_stop` path, whose receipt records ``kill_unconfirmed``
  stops as UNCERTAIN effects rather than success.
* ``resuming`` -- intent ``on`` recorded; :func:`complete_resume`
  reconciles actual processes (dead leases expired, orphans listed) and
  in-flight external effects before reopening admission, adopts the
  ownership that is still valid, and leaves issue pauses, cancellations
  and the current intent revision (INFRA-327) exactly as they are, so
  unfinished work continues under the latest user intent. Orphans or
  pending external effects keep the phase ``resuming`` with the
  unresolved evidence listed; nothing is reopened until they settle.

Every transition is a compare-and-set on the single row inside one
``BEGIN IMMEDIATE`` and is journaled (:data:`EVENTS`), so an interrupted
wind-down or resume is restartable and idempotent: repeating the request
advances the same state machine and machine loss mid-transition retains
the intended intent with the evidence still exposed.

Nothing here touches project pauses, admitted issues, assignments,
claims, leases, candidates or reviews: the inventory READS them so the
receipt can name exactly what is preserved for resumption.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore

Intent = Literal["on", "off"]
Phase = Literal["on", "winding_down", "off", "blocked", "resuming"]
PHASES: tuple[Phase, ...] = ("on", "winding_down", "off", "blocked", "resuming")

WIND_DOWN_REQUESTED_EVENT = "system.wind_down_requested"
WINDING_DOWN_EVENT = "system.winding_down"
SAFELY_OFF_EVENT = "system.safely_off"
BLOCKED_EVENT = "system.blocked"
FORCE_STOP_EVENT = "system.force_stop"
FORCE_STOP_SUPERSEDED_EVENT = "system.force_stop_superseded"
RESUME_REQUESTED_EVENT = "system.resume_requested"
RESUMED_EVENT = "system.resumed"
INSPECTION_ONLY_EVENT = "system.inspection_only"
EVENTS = (
    WIND_DOWN_REQUESTED_EVENT,
    WINDING_DOWN_EVENT,
    SAFELY_OFF_EVENT,
    BLOCKED_EVENT,
    FORCE_STOP_EVENT,
    FORCE_STOP_SUPERSEDED_EVENT,
    RESUME_REQUESTED_EVENT,
    RESUMED_EVENT,
    INSPECTION_ONLY_EVENT,
)

#: A force-stop claim fences out other force stops and resumes for as
#: long as the process that claimed it is still alive. Elapsed time is
#: never authority on its own (Sol correction 34d01be0 on INFRA-331
#: applies the same rule to every destructive claim): a hung owner may
#: still be issuing stops, so only a PROVEN dead owner (its recorded
#: pid no longer exists) releases the claim. A claim without a
#: recorded pid is treated as still owned -- honest uncertainty, fail
#: closed.
FORCE_STOP_CLAIM_OWNER_UNKNOWN = "owner process unknown"

#: ``project_cells`` states that mean a seat is (or may become) live --
#: mirrors ``cells._ACTIVE_CELL_STATES`` without importing ``cells``.
LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")
REVIEW_QUIESCENT_STATES = (
    "merged",
    "superseded",
    "qa_rejected",
    "stale",
    "corrections_required",
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _placeholders(values: tuple[str, ...]) -> str:
    return ", ".join("?" for _ in values)


@dataclass(frozen=True, slots=True)
class RemainingItem:
    """One exact piece of remaining work or one owned effect."""

    kind: str
    identity: str
    detail: str
    uncertain: bool = False

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "identity": self.identity,
            "detail": self.detail,
            "uncertain": self.uncertain,
        }

    @staticmethod
    def from_dict(payload: Mapping[str, object]) -> RemainingItem:
        return RemainingItem(
            kind=str(payload["kind"]),
            identity=str(payload["identity"]),
            detail=str(payload.get("detail", "")),
            uncertain=bool(payload.get("uncertain", False)),
        )


@dataclass(frozen=True, slots=True)
class SystemState:
    intent: Intent
    phase: Phase
    force: bool
    requested_by: str
    reason: str
    remaining: tuple[RemainingItem, ...]
    receipt: dict[str, object]
    requested_at: str | None
    updated_at: str | None
    settled_at: str | None
    version: int = 0

    @property
    def execution_allowed(self) -> bool:
        return self.intent == "on" and self.phase == "on"

    @property
    def inspection_only(self) -> bool:
        return not self.execution_allowed

    @property
    def force_stop_operation(self) -> dict[str, object] | None:
        """The claim on the in-flight force-stop operation, if any --
        durable proof of which caller owns destructive effects right
        now (owned while its recorded pid is alive; :func:`force_stop`)."""

        operation = self.receipt.get("force_stop_operation")
        return dict(operation) if isinstance(operation, dict) else None

    def as_dict(self) -> dict[str, object]:
        return {
            "intent": self.intent,
            "phase": self.phase,
            "force": self.force,
            "requested_by": self.requested_by,
            "reason": self.reason,
            "execution_allowed": self.execution_allowed,
            "remaining": [item.as_dict() for item in self.remaining],
            "receipt": dict(self.receipt),
            "requested_at": self.requested_at,
            "updated_at": self.updated_at,
            "settled_at": self.settled_at,
            "version": self.version,
            "force_stop_operation": self.force_stop_operation,
        }


ON_STATE = SystemState(
    intent="on",
    phase="on",
    force=False,
    requested_by="",
    reason="",
    remaining=(),
    receipt={},
    requested_at=None,
    updated_at=None,
    settled_at=None,
    version=0,
)


def _pid_alive(pid: int) -> bool:
    """Whether ``pid`` names a live process on this host (signal 0)."""

    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _claim_active(
    claim: Mapping[str, object] | None,
    *,
    process_alive: Callable[[int], bool] | None = None,
) -> bool:
    """Whether a force-stop claim still fences out other operations: the
    owner process it records is alive, or its owner cannot be proven
    dead. Never a function of elapsed time."""

    if not claim:
        return False
    pid = claim.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return True
    return (process_alive or _pid_alive)(pid)


def current_system_state(connection: Any) -> SystemState:
    """The durable operating state; :data:`ON_STATE` when no row exists."""

    row = connection.execute(
        "SELECT * FROM system_operating_state WHERE state_id = 1"
    ).fetchone()
    if row is None:
        return ON_STATE
    try:
        remaining = tuple(
            RemainingItem.from_dict(item)
            for item in json.loads(str(row["remaining_json"]))
        )
    except (ValueError, KeyError, TypeError):
        remaining = ()
    try:
        receipt = json.loads(str(row["receipt_json"]))
    except ValueError:
        receipt = {}
    return SystemState(
        intent=str(row["intent"]),  # type: ignore[arg-type]
        phase=str(row["phase"]),  # type: ignore[arg-type]
        force=bool(row["force"]),
        requested_by=str(row["requested_by"]),
        reason=str(row["reason"]),
        remaining=remaining,
        receipt=receipt if isinstance(receipt, dict) else {},
        requested_at=str(row["requested_at"]),
        updated_at=str(row["updated_at"]),
        settled_at=None if row["settled_at"] is None else str(row["settled_at"]),
        version=int(row["version"]),
    )


def execution_allowed(connection: Any) -> bool:
    """The ONE predicate every automatic start/restart path consults."""

    return current_system_state(connection).execution_allowed


def system_hold(connection: Any) -> str | None:
    """A human-readable reason execution is held, or ``None`` when on."""

    state = current_system_state(connection)
    if state.execution_allowed:
        return None
    return f"system is {state.phase} (intent {state.intent}): {state.reason}"


class _Processes(Protocol):
    """The slice of ``processes.ProcessRegistry`` this module uses."""

    def active(self, project_key: str | None = None) -> tuple[Any, ...]: ...

    def expire_dead(self) -> list[str]: ...

    def find_orphans(self) -> list[Any]: ...

    def request_stop(self, lease_id: str, checkpoint_id: str) -> Any: ...


class _CheckpointRequests(Protocol):
    """The slice of ``checkpoints.CheckpointRequests`` this module uses."""

    def pending(self) -> Any: ...

    def request(self, *args: Any, **kwargs: Any) -> Any: ...


def remaining_work(
    connection: Any, *, processes: _Processes | None = None
) -> tuple[RemainingItem, ...]:
    """The exact inventory that stands between "winding down" and
    "safely off", read from the existing records (never rewritten):

    * ``child`` -- ``lead_children`` rows still ``started`` on a live seat;
    * ``process`` -- owned ``process_leases`` still active/stopping
      (from ``processes.active()`` when given, else the table);
    * ``worktree`` -- an active worktree lease whose seat has no CURRENT
      ``checkpoint_safety`` evidence: the exact predicate
      :meth:`~hermes_orchestrator.checkpoints.CheckpointSafetyStore.current`
      uses (``state = 'safe'`` bound to that exact cell AND session).
      Missing, invalidated, or evidence still bound to a stale session
      all count as remaining -- only a fresh safe record for the exact
      current session retires this item;
    * ``review`` -- a review still awaiting a verdict; correction-required
      reviews and queued corrections are preserved for explicit resume;
    * ``settlement`` -- a merge settlement still ``merging``;
    * ``external_effect`` -- a pending effect other than a Linear projection;
    * ``activation`` -- an activation without a proven quiescent outcome.
    """

    items: list[RemainingItem] = []
    live_sessions = [
        str(row["session_id"])
        for row in connection.execute(
            f"SELECT session_id FROM project_cells "
            f"WHERE state IN ({_placeholders(LIVE_CELL_STATES)}) "
            "AND session_id IS NOT NULL",
            LIVE_CELL_STATES,
        ).fetchall()
    ]
    if live_sessions:
        for row in connection.execute(
            f"SELECT session_id, child_id FROM lead_children "
            f"WHERE state = 'started' AND session_id IN "
            f"({', '.join('?' for _ in live_sessions)})",
            tuple(live_sessions),
        ).fetchall():
            items.append(
                RemainingItem(
                    "child",
                    str(row["child_id"]),
                    f"background child still started on session {row['session_id']}",
                )
            )
    if processes is not None:
        for lease in processes.active():
            items.append(
                RemainingItem(
                    "process",
                    str(getattr(lease, "lease_id", lease)),
                    f"owned process lease ({getattr(lease, 'kind', '?')}) is "
                    f"{getattr(lease, 'state', 'active')}",
                )
            )
    else:
        for row in connection.execute(
            "SELECT lease_id, kind, state FROM process_leases "
            "WHERE state IN ('active', 'stopping')"
        ).fetchall():
            items.append(
                RemainingItem(
                    "process",
                    str(row["lease_id"]),
                    f"owned process lease ({row['kind']}) is {row['state']}",
                )
            )
    for row in connection.execute(
        f"SELECT wl.lease_id, wl.issue_id, wl.project_key, pc.cell_id, pc.session_id "
        f"FROM worktree_leases wl "
        f"JOIN work_claims wc ON wc.project_key = wl.project_key "
        f"AND wc.issue_id = wl.issue_id AND wc.state = 'active' "
        f"JOIN project_cells pc ON pc.cell_id = wc.cell_id "
        f"AND pc.state IN ({_placeholders(LIVE_CELL_STATES)}) "
        f"WHERE wl.state = 'active'",
        LIVE_CELL_STATES,
    ).fetchall():
        # Mirror CheckpointSafetyStore.current() exactly: at most one
        # row per cell_id (its PK), so a plain lookup by cell_id is
        # enough to tell "no evidence" from "evidence exists but is
        # invalidated or bound to a different session" from "current".
        safety = connection.execute(
            "SELECT session_id, state, invalidation_reason, boundary_kind, evidence_id "
            "FROM checkpoint_safety WHERE cell_id = ?",
            (str(row["cell_id"]),),
        ).fetchone()
        detail: str | None
        if safety is None:
            detail = "no checkpoint safety evidence recorded for this cell"
        elif str(safety["state"]) != "safe":
            reason = safety["invalidation_reason"] or "unknown"
            detail = f"checkpoint safety evidence invalidated ({reason})"
        elif str(safety["session_id"]) != str(row["session_id"]):
            detail = "checkpoint safety evidence is bound to another session"
        elif safety["boundary_kind"] == "native_stop":
            from hermes_orchestrator.checkpoints import native_stop_evidence

            stop = native_stop_evidence(
                connection, str(row["cell_id"]), str(row["session_id"])
            )
            detail = (
                None
                if stop is not None and stop["event_id"] == safety["evidence_id"]
                else "native checkpoint is no longer idle"
            )
        else:
            detail = None  # current: safe, exact cell/session match
        if detail is not None:
            items.append(
                RemainingItem(
                    "worktree",
                    str(row["lease_id"]),
                    f"active lease for {row['issue_id']} has no current "
                    f"checkpoint safety evidence -- {detail}",
                )
            )
    for row in connection.execute(
        f"SELECT review_id, issue_id, state FROM reviews "
        f"WHERE state NOT IN ({_placeholders(REVIEW_QUIESCENT_STATES)})",
        REVIEW_QUIESCENT_STATES,
    ).fetchall():
        items.append(
            RemainingItem(
                "review",
                str(row["review_id"]),
                f"review for {row['issue_id']} is {row['state']}",
            )
        )
    for row in connection.execute(
        "SELECT settlement_id, issue_id FROM merge_settlements WHERE state = 'merging'"
    ).fetchall():
        items.append(
            RemainingItem(
                "settlement",
                str(row["settlement_id"]),
                f"merge settlement for {row['issue_id']} is merging",
            )
        )
    for row in connection.execute(
        "SELECT effect_id, adapter, operation FROM external_effects "
        "WHERE state = 'pending' "
        "AND NOT (adapter = 'linear' AND operation IN "
        "('project', 'task_link', 'task_sync', 'task_issue_create', "
        "'decision_comment')) "
        # INFRA-622: an operator notice is advisory and retries forever;
        # it never holds the system from winding down.
        "AND adapter != 'operator_notify'"
    ).fetchall():
        items.append(
            RemainingItem(
                "external_effect",
                str(row["effect_id"]),
                f"pending {row['adapter']} {row['operation']}",
            )
        )
    try:
        for row in connection.execute(
            "SELECT apply_id, state, target_generation, updated_at "
            "FROM activation_applies "
            "WHERE state NOT IN ('verified', 'rolled_back', 'failed', 'refused')"
        ).fetchall():
            # A later verified activation and matching daemon prove that
            # a superseded target no longer controls the runtime. Keep
            # the interrupted apply history without treating it as live.
            if (
                row["state"] in ("restarted", "ambiguous")
                and connection.execute(
                    "SELECT 1 FROM runtime_activations old "
                    "JOIN runtime_activations r ON r.generation > old.generation "
                    "AND r.state = 'active' "
                    "JOIN activation_applies verified "
                    "ON verified.target_generation = r.generation "
                    "AND verified.state = 'verified' "
                    "JOIN events e "
                    "ON e.event_type = 'daemon.started' "
                    "AND json_extract(e.payload_json, '$.activation_generation') "
                    "= r.generation "
                    "AND json_extract(e.payload_json, '$.checkout_root') "
                    "= r.checkout_root "
                    "AND json_extract(e.payload_json, '$.binary_path') = r.binary_path "
                    "WHERE old.generation = ? AND old.state = 'superseded' "
                    "AND e.occurred_at >= ? "
                    "AND e.occurred_at >= verified.created_at LIMIT 1",
                    (row["target_generation"], row["updated_at"]),
                ).fetchone()
                is not None
            ):
                continue
            items.append(
                RemainingItem(
                    "activation",
                    str(row["apply_id"]),
                    f"runtime activation apply is {row['state']}",
                )
            )
    except sqlite3.OperationalError:
        pass
    return tuple(items)


def _write_state(
    connection: sqlite3.Connection,
    *,
    intent: Intent,
    phase: Phase,
    force: bool,
    requested_by: str,
    reason: str,
    remaining: tuple[RemainingItem, ...],
    receipt: Mapping[str, object],
    requested_at: str,
    updated_at: str,
    settled: bool,
    version: int,
) -> None:
    """Every call bumps ``version`` (INFRA-330 correction, migration
    0101): the durable fence :func:`force_stop` binds its claim and its
    final compare-and-set to, so a stale operation's own post-effect
    write can never be mistaken for the row it started with."""

    connection.execute(
        "INSERT INTO system_operating_state("
        "state_id, intent, phase, force, requested_by, reason, remaining_json, "
        "receipt_json, requested_at, updated_at, settled_at, version) "
        "VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(state_id) DO UPDATE SET intent = excluded.intent, "
        "phase = excluded.phase, force = excluded.force, "
        "requested_by = excluded.requested_by, reason = excluded.reason, "
        "remaining_json = excluded.remaining_json, "
        "receipt_json = excluded.receipt_json, "
        "requested_at = excluded.requested_at, updated_at = excluded.updated_at, "
        "settled_at = excluded.settled_at, version = excluded.version",
        (
            intent,
            phase,
            int(force),
            requested_by,
            reason,
            json.dumps([item.as_dict() for item in remaining]),
            json.dumps(dict(receipt), sort_keys=True),
            requested_at,
            updated_at,
            updated_at if settled else None,
            version,
        ),
    )


def _journal(
    connection: sqlite3.Connection,
    events: EventStore,
    event_type: str,
    payload: Mapping[str, object],
    *,
    actor: str,
) -> None:
    events.append(
        connection,
        EventInput(
            event_type=event_type,
            aggregate_type="system",
            aggregate_id="operating_state",
            actor=actor,
            payload=dict(payload),
        ),
    )


def request_wind_down(
    database: Database,
    *,
    events: EventStore,
    actor: str,
    reason: str,
    force: bool = False,
    now: Callable[[], datetime] | None = None,
) -> SystemState:
    """Persist the ``off`` intent FIRST (phase ``winding_down``), so every
    admission and restart path refuses from this commit on. Idempotent:
    an intent already ``off`` is returned unchanged (``force`` may be
    raised, never lowered, on a repeat)."""

    if not actor.strip() or not reason.strip():
        raise ValueError("wind-down requires a non-blank actor and reason")
    stamp = (now or _utc_now)().isoformat()
    with database.transaction() as connection:
        current = current_system_state(connection)
        if current.intent == "off":
            if force and not current.force:
                _write_state(
                    connection,
                    intent="off",
                    phase=current.phase,
                    force=True,
                    requested_by=current.requested_by,
                    reason=current.reason,
                    remaining=current.remaining,
                    receipt=current.receipt,
                    requested_at=current.requested_at or stamp,
                    updated_at=stamp,
                    settled=current.settled_at is not None,
                    version=current.version + 1,
                )
                _journal(
                    connection,
                    events,
                    FORCE_STOP_EVENT,
                    {"phase": current.phase, "actor": actor, "requested": True},
                    actor=actor,
                )
            return current_system_state(connection)
        _write_state(
            connection,
            intent="off",
            phase="winding_down",
            force=force,
            requested_by=actor,
            reason=reason,
            remaining=(),
            receipt={"requested_at": stamp},
            requested_at=stamp,
            updated_at=stamp,
            settled=False,
            version=current.version + 1,
        )
        _journal(
            connection,
            events,
            WIND_DOWN_REQUESTED_EVENT,
            {"reason": reason, "force": force, "requested_at": stamp},
            actor=actor,
        )
        return current_system_state(connection)


def advance_wind_down(
    database: Database,
    *,
    events: EventStore,
    processes: _Processes | None = None,
    checkpoints: _CheckpointRequests | None = None,
    now: Callable[[], datetime] | None = None,
) -> SystemState:
    """One idempotent pass toward "safely off".

    Recomputes :func:`remaining_work`; an empty inventory settles the row
    ``off`` (:data:`SAFELY_OFF_EVENT`). Otherwise the row records the
    exact remaining items and the phase is ``winding_down`` while every
    remaining item is a live seat's own work that can still reach a
    checkpoint (children, unsafe worktrees, pending reviews) or
    ``blocked`` when an owned process is mid-stop with an unconfirmed
    outcome or an external effect is pending. The receipt names every
    seat still owing a checkpoint (``checkpoint_needed_for``); the fence
    already stops those seats from taking new work, and each one records
    its own checkpoint safety at its next Stop boundary -- the existing
    ``CheckpointRequests`` primitive only requests a checkpoint from a
    seat that has ALREADY proven a safe boundary, so nothing here claims
    a request that was not made. Nothing is ever reported safely off on
    a timeout.
    """

    stamp = (now or _utc_now)().isoformat()
    if current_system_state(database).intent != "off":
        return current_system_state(database)
    # Reconcile using the registry's PID/start-time/group identity proof.
    # This writes its own transactions; do it before opening ours.
    expired = processes.expire_dead() if processes is not None else []
    with database.transaction() as connection:
        current = current_system_state(connection)
        if current.intent != "off":
            return current
        from hermes_orchestrator.checkpoints import CheckpointSafetyStore

        CheckpointSafetyStore(database, events).record_native_stops_in(connection)
        remaining = remaining_work(connection, processes=processes)
        if not remaining:
            _write_state(
                connection,
                intent="off",
                phase="off",
                force=current.force,
                requested_by=current.requested_by,
                reason=current.reason,
                remaining=(),
                receipt={
                    **current.receipt,
                    "expired_process_leases": expired,
                    "safely_off_at": stamp,
                    "remaining": [],
                    "uncertain_effects": [
                        item.as_dict() for item in current.remaining if item.uncertain
                    ],
                },
                requested_at=current.requested_at or stamp,
                updated_at=stamp,
                settled=True,
                version=current.version + 1,
            )
            if current.phase != "off":
                _journal(
                    connection,
                    events,
                    SAFELY_OFF_EVENT,
                    {"safely_off_at": stamp, "requested_by": current.requested_by},
                    actor="hermes",
                )
            return current_system_state(connection)
        blocking = [
            item
            for item in remaining
            if item.kind in ("process", "external_effect", "settlement", "activation")
            or item.uncertain
        ]
        phase: Phase = "blocked" if blocking else "winding_down"
        checkpoint_needed_for = [
            item.identity for item in remaining if item.kind == "worktree"
        ]
        checkpoint_pending: str | None = None
        if checkpoints is not None:
            pending = checkpoints.pending()
            if pending is not None:
                checkpoint_pending = str(getattr(pending, "request_id", pending))
        _write_state(
            connection,
            intent="off",
            phase=phase,
            force=current.force,
            requested_by=current.requested_by,
            reason=current.reason,
            remaining=remaining,
            receipt={
                **current.receipt,
                "last_advanced_at": stamp,
                "expired_process_leases": expired,
                "remaining_count": len(remaining),
                "blocking_count": len(blocking),
                "checkpoint_needed_for": checkpoint_needed_for,
                "checkpoint_request_pending": checkpoint_pending,
            },
            requested_at=current.requested_at or stamp,
            updated_at=stamp,
            settled=False,
            version=current.version + 1,
        )
        if phase != current.phase:
            _journal(
                connection,
                events,
                BLOCKED_EVENT if phase == "blocked" else WINDING_DOWN_EVENT,
                {
                    "remaining": [item.as_dict() for item in remaining],
                    "blocking": [item.as_dict() for item in blocking],
                },
                actor="hermes",
            )
        return current_system_state(connection)


def force_stop(
    database: Database,
    *,
    events: EventStore,
    processes: _Processes,
    actor: str,
    checkpoint_id: str,
    now: Callable[[], datetime] | None = None,
    process_alive: Callable[[int], bool] | None = None,
) -> SystemState:
    """The SEPARATE explicit force path: stop every owned active process
    lease through ``ProcessRegistry.request_stop`` and record each
    outcome honestly -- ``terminated``/``killed`` are stops, an
    ``kill_unconfirmed`` result is an UNCERTAIN effect that keeps the
    phase ``blocked``. Never fabricates checkpoint success.

    INFRA-330 correction (Sol packet 3): this is a durably CLAIMED
    operation, not a bare read-then-write-later. One short transaction
    first requires the recorded off intent and CLAIMS the operation --
    an ``operation_id``/``actor``/``claimed_at``/``bound_version``
    record in the receipt -- refusing (:class:`ValueError`) when
    another claim's owner process (its recorded pid) is still alive or
    cannot be proven dead -- elapsed time alone never releases a claim,
    because a hung owner may still be issuing stops. ``process_alive``
    is the injectable liveness probe (default: signal 0 to the pid).
    This is the concurrency fence that keeps two callers from both
    issuing destructive stops.

    Before EVERY ``request_stop`` this then re-reads the row and
    re-proves, fresh, that the intent is still off AND the claim is
    still ours. The instant either fails -- a newer explicit resume, or
    a newer claim -- no further destructive effects are issued; what
    was and was not stopped is journaled as
    :data:`FORCE_STOP_SUPERSEDED_EVENT` and the CURRENT row is returned
    completely untouched (intent/phase/receipt are never rewritten out
    from under newer state). The same re-proof runs once more inside
    the final receipt-commit transaction, so a stale operation whose
    loop already finished can still never overwrite what happened
    since. The claim is cleared from the receipt on completion.
    """

    if not actor.strip():
        raise ValueError("force stop requires a non-blank actor")
    now_dt = (now or _utc_now)()
    stamp = now_dt.isoformat()
    operation_id = uuid.uuid4().hex

    with database.transaction() as connection:
        current = current_system_state(connection)
        if current.intent != "off":
            raise ValueError("force stop requires a recorded off intent")
        existing_claim = current.force_stop_operation
        if existing_claim is not None and _claim_active(
            existing_claim, process_alive=process_alive
        ):
            raise ValueError(
                f"force stop {existing_claim.get('operation_id')} is "
                f"already in progress (claimed by "
                f"{existing_claim.get('actor')} at "
                f"{existing_claim.get('claimed_at')}, pid "
                f"{existing_claim.get('pid')}); retry after it completes "
                "or its owner process is gone"
            )
        claim = {
            "operation_id": operation_id,
            "actor": actor,
            "claimed_at": stamp,
            "pid": os.getpid(),
            "bound_version": current.version,
        }
        _write_state(
            connection,
            intent="off",
            phase=current.phase,
            force=True,
            requested_by=current.requested_by or actor,
            reason=current.reason,
            remaining=current.remaining,
            receipt={**current.receipt, "force_stop_operation": claim},
            requested_at=current.requested_at or stamp,
            updated_at=stamp,
            settled=False,
            version=current.version + 1,
        )

    def _authorized(state: SystemState) -> bool:
        claim = state.force_stop_operation
        return (
            state.intent == "off"
            and claim is not None
            and claim.get("operation_id") == operation_id
        )

    def _superseded(
        connection: sqlite3.Connection,
        *,
        stopped: list[RemainingItem],
        not_attempted: list[str],
    ) -> SystemState:
        _journal(
            connection,
            events,
            FORCE_STOP_SUPERSEDED_EVENT,
            {
                "operation_id": operation_id,
                "actor": actor,
                "stopped": [item.as_dict() for item in stopped],
                "not_attempted": list(not_attempted),
            },
            actor=actor,
        )
        return current_system_state(connection)

    outcomes: list[RemainingItem] = []
    active_leases = list(processes.active())
    for index, lease in enumerate(active_leases):
        lease_id = str(getattr(lease, "lease_id", lease))
        with database.transaction() as connection:
            reproof = current_system_state(connection)
            if not _authorized(reproof):
                not_attempted = [
                    str(getattr(item, "lease_id", item))
                    for item in active_leases[index:]
                ]
                return _superseded(
                    connection, stopped=outcomes, not_attempted=not_attempted
                )
        try:
            result = processes.request_stop(lease_id, checkpoint_id)
            exited = bool(getattr(result, "exited", False))
            outcome = str(getattr(result, "outcome", "unknown"))
        except Exception as error:  # honest uncertain accounting
            exited = False
            outcome = f"error: {str(error)[:120]}"
        outcomes.append(
            RemainingItem(
                "process",
                lease_id,
                f"force stop outcome: {outcome}",
                uncertain=not exited,
            )
        )

    with database.transaction() as connection:
        current = current_system_state(connection)
        if not _authorized(current):
            return _superseded(connection, stopped=outcomes, not_attempted=[])
        uncertain = [item for item in outcomes if item.uncertain]
        receipt = {
            **current.receipt,
            "force_stop_at": stamp,
            "force_stop_outcomes": [item.as_dict() for item in outcomes],
        }
        receipt.pop("force_stop_operation", None)
        _write_state(
            connection,
            intent="off",
            phase="blocked" if uncertain else current.phase,
            force=True,
            requested_by=current.requested_by or actor,
            reason=current.reason,
            remaining=tuple(uncertain)
            + tuple(item for item in current.remaining if item.kind != "process"),
            receipt=receipt,
            requested_at=current.requested_at or stamp,
            updated_at=stamp,
            settled=False,
            version=current.version + 1,
        )
        _journal(
            connection,
            events,
            FORCE_STOP_EVENT,
            {
                "operation_id": operation_id,
                "outcomes": [item.as_dict() for item in outcomes],
                "actor": actor,
            },
            actor=actor,
        )
    return advance_wind_down(database, events=events, processes=processes, now=now)


def request_resume(
    database: Database,
    *,
    events: EventStore,
    actor: str,
    reason: str,
    now: Callable[[], datetime] | None = None,
    process_alive: Callable[[int], bool] | None = None,
) -> SystemState:
    """Persist the ``on`` intent with phase ``resuming``: execution stays
    held until :func:`complete_resume` proves reconciliation. Idempotent.

    INFRA-330 correction (Sol packet 3), resume-vs-force-stop policy:
    while a :func:`force_stop` claim is owned by a live (or not
    provably dead) process, resume is REFUSED with a clear
    :class:`ValueError` rather than racing it -- the daemon/CLI cannot
    reopen admission while a destructive stop is still issuing effects
    under the older intent. Retrying after the claim completes (or its
    owner process is proven dead, for a crashed caller) succeeds
    normally; elapsed time alone never releases it. This is a
    deliberate choice over letting resume silently supersede the stop
    mid-flight; :func:`force_stop` itself is what detects and journals
    a supersession for a stop that was already committed to acting
    before a resume got through.
    """

    if not actor.strip() or not reason.strip():
        raise ValueError("resume requires a non-blank actor and reason")
    now_dt = (now or _utc_now)()
    stamp = now_dt.isoformat()
    with database.transaction() as connection:
        current = current_system_state(connection)
        if current.intent == "on":
            return current
        claim = current.force_stop_operation
        if claim is not None and _claim_active(claim, process_alive=process_alive):
            raise ValueError(
                f"force stop {claim.get('operation_id')} in progress "
                f"(pid {claim.get('pid')}); retry after it completes or "
                "its owner process is gone"
            )
        _write_state(
            connection,
            intent="on",
            phase="resuming",
            force=False,
            requested_by=actor,
            reason=reason,
            remaining=(),
            receipt={"resume_requested_at": stamp, "previous": current.receipt},
            requested_at=stamp,
            updated_at=stamp,
            settled=False,
            version=current.version + 1,
        )
        _journal(
            connection,
            events,
            RESUME_REQUESTED_EVENT,
            {"reason": reason, "previous_phase": current.phase},
            actor=actor,
        )
        return current_system_state(connection)


def complete_resume(
    database: Database,
    *,
    events: EventStore,
    processes: _Processes | None = None,
    now: Callable[[], datetime] | None = None,
) -> SystemState:
    """One idempotent pass from ``resuming`` to ``on``.

    Reconciles ACTUAL processes first (dead leases expired; any orphan
    is listed and blocks), then in-flight external effects (pending non-projection
    effects are listed and block), then reopens admission by settling the
    row ``on``. Ownership that is still valid is adopted as is -- issue
    pauses, cancellations, claims, leases, candidates, reviews and the
    current intent revision are not written -- so unfinished work
    continues under the latest user intent with no duplicate agents,
    merges or publications."""

    stamp = (now or _utc_now)().isoformat()
    unresolved: list[RemainingItem] = []
    if processes is not None:
        expired = processes.expire_dead()
        for lease in processes.find_orphans():
            unresolved.append(
                RemainingItem(
                    "process",
                    str(getattr(lease, "lease_id", lease)),
                    "orphaned process lease must be reconciled before resume",
                    uncertain=True,
                )
            )
    else:
        expired = []
    with database.transaction() as connection:
        current = current_system_state(connection)
        if current.intent != "on" or current.phase == "on":
            return current
        for row in connection.execute(
            "SELECT effect_id, adapter, operation FROM external_effects "
            "WHERE state = 'pending' "
            "AND NOT (adapter = 'linear' AND operation IN "
            "('project', 'task_link', 'task_sync', 'task_issue_create', "
            "'decision_comment')) AND adapter != 'operator_notify'"
        ).fetchall():
            unresolved.append(
                RemainingItem(
                    "external_effect",
                    str(row["effect_id"]),
                    f"pending {row['adapter']} {row['operation']} must settle "
                    "before admission reopens",
                    uncertain=True,
                )
            )
        receipt = {
            **current.receipt,
            "last_reconciled_at": stamp,
            "expired_process_leases": list(expired),
            "unresolved": [item.as_dict() for item in unresolved],
        }
        if unresolved:
            _write_state(
                connection,
                intent="on",
                phase="resuming",
                force=False,
                requested_by=current.requested_by,
                reason=current.reason,
                remaining=tuple(unresolved),
                receipt=receipt,
                requested_at=current.requested_at or stamp,
                updated_at=stamp,
                settled=False,
                version=current.version + 1,
            )
            return current_system_state(connection)
        _write_state(
            connection,
            intent="on",
            phase="on",
            force=False,
            requested_by=current.requested_by,
            reason=current.reason,
            remaining=(),
            receipt={**receipt, "resumed_at": stamp},
            requested_at=current.requested_at or stamp,
            updated_at=stamp,
            settled=True,
            version=current.version + 1,
        )
        _journal(
            connection,
            events,
            RESUMED_EVENT,
            {"resumed_at": stamp, "expired_process_leases": list(expired)},
            actor=current.requested_by or "hermes",
        )
        return current_system_state(connection)


def note_inspection_only_start(
    database: Database, *, events: EventStore, service: str, pid: int
) -> SystemState:
    """Journal that a daemon started while execution is held, so the
    durable record shows inspection/control came back without running
    work. Returns the state the daemon must honor."""

    with database.transaction() as connection:
        state = current_system_state(connection)
        if state.inspection_only:
            _journal(
                connection,
                events,
                INSPECTION_ONLY_EVENT,
                {"service": service, "pid": pid, "phase": state.phase},
                actor="hermes",
            )
        return state


@dataclass(frozen=True, slots=True)
class SystemStatus:
    state: SystemState
    remaining_now: tuple[RemainingItem, ...] = field(default_factory=tuple)
    #: INFRA-352: dashboard task Linear planning effects still owed. Not
    #: remaining work (they never hold wind-down or admission); reported
    #: so a backlog the daemon's drain has not cleared is visible.
    task_linear_pending: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            **self.state.as_dict(),
            "remaining_now": [item.as_dict() for item in self.remaining_now],
            "task_linear_pending": self.task_linear_pending,
        }


def system_status(
    connection: Any, *, processes: _Processes | None = None
) -> SystemStatus:
    """The inspectable status: the durable state plus a fresh read-only
    remaining-work inventory (never written back here)."""

    state = current_system_state(connection)
    remaining = remaining_work(connection, processes=processes)
    pending = connection.execute(
        "SELECT count(*) FROM external_effects WHERE adapter = 'linear' "
        "AND operation IN ('task_link', 'task_sync', 'task_issue_create', "
        "'decision_comment') "
        "AND state = 'pending'"
    ).fetchone()[0]
    return SystemStatus(
        state=state, remaining_now=remaining, task_linear_pending=int(pending)
    )
