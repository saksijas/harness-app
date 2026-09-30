"""Role topology drift reconciler (INFRA-579 slice S10).

``role_reconcile.reconcile_roles`` REPORTS a role lane whose live seat
carries another runtime/model/provider/role-package identity than the
daemon's desired topology (``config/roles.yaml`` v2, loaded once by
``load_settings``). This module CONVERGES such a lane, one step per
daemon tick, through the owners that already launch each kind of seat:

    drain  -> start -> move -> retire -> adopt

* ``drain``: prove the old seat is at a boundary. A Reviewer has no
  claimed/delivered/admitted-unsettled wake; a Builder has no rotation
  in flight, no running children and a Stop newer than its last turn.
* ``start``: the new seat is launched by the lane's existing owner (a
  Builder through the ``request-rotation`` + ``rotate-lead`` handoff, a
  Claude Reviewer through ``ReviewSeatRecovery.switch_in``). The drain
  is re-proven immediately before EVERY owner call (the first attempt
  and each retry): a start that waits while the drain is blocked costs
  nothing, because both owners reuse their own launched-but-uninstalled
  seat on the next attempt. A durable ``start_requested`` marker is
  committed before the first external effect.
* ``move``: the channel (Reviewer) or lead surface (Builder) names the
  new seat. The owners move it atomically with the launch; this step
  proves it.
* ``retire``: the old seat is no longer bound.
* ``adopt``: ``reconcile_roles`` reports the lane ``adopted`` with the
  new seat -- only then is the episode completed.

Durable state
-------------
No migration. An episode is a journal-is-the-aggregate stream in the
existing ``events`` table (aggregate type :data:`AGGREGATE_TYPE`, id
``<project>:<lane_role>``); every write is a
:meth:`EventStore.require_revision` compare-and-set on the revision the
decision was read at, under a deterministic ``event_id`` (the column is
UNIQUE), so a replayed or raced tick writes nothing. Searched before
choosing this: ``profile_rollouts`` (``selected_workers`` rows are
operator-requested profile rollouts keyed by rollout id, not topology
digests), ``rotation_queue``/``handoffs`` (Builder-only),
``reviewer_channels.replacement_reason`` (one column, no step state) and
``control_operations`` (operator packets) -- none holds a per-lane
multi-step episode keyed to a desired digest plus old/new seat identity.

Identity
--------
An episode is keyed to the exact desired digest (sha256 of the row's
canonical ``desired`` dict) and the exact old seat ``(seat_id,
session_id, generation)``; the ``start`` step records the exact new
seat. A different desired digest (a topology edit: the daemon was
restarted on another ``roles.yaml``) supersedes the open episode before
anything else happens, as does an old seat that moved before the start
marker, a lane with no seat at all after it, a seat after it that is not
a successor of the old one (:func:`is_successor`: a higher channel
generation for a Reviewer; another cell or a higher worker generation on
the same cell for a Builder), or a seat that is neither old nor new once
the new one is recorded. The superseding tick writes only the
``superseded`` event; a following tick opens a fresh episode from what
is live then, so two edits never mix.

The ``new`` seat is the successor observed on the lane after the start
marker. That proves it replaced the drained seat, not that this
episode's owner call launched it (an operator's own rotation in the same
window is accepted too); ``adopt`` then proves its identity matches the
desired topology, which is the property the episode exists for.

Off by default, opt-in per project: the daemon reconciles only the
projects ``policy.role_drift_reconcile`` lists
(``cli._drive_role_drift_reconcile``); for every other project it only
releases a switch fence left behind (:func:`release_switch_fence`).
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import sqlite3
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import (
    AggregateRevisionConflict,
    EventInput,
    EventRecord,
    EventStore,
)
from hermes_orchestrator.execution_occupancy import active_workers
from hermes_orchestrator.instance_profiles import (
    OwnerAnswer,
    WorkerTarget,
    current_worker_rollout,
)
from hermes_orchestrator.lead_wakes import seat_is_idle
from hermes_orchestrator.reviewer_channel_store import admitted_unsettled_event_ids
from hermes_orchestrator.reviewer_seats import reviewer_seat_cell_id

AGGREGATE_TYPE = "role_drift_reconcile"
EPISODE_STARTED = "role_drift.episode_started"
START_REQUESTED = "role_drift.start_requested"
STEP_COMPLETED = "role_drift.step_completed"
WAITING = "role_drift.waiting"
EPISODE_COMPLETED = "role_drift.episode_completed"
EPISODE_SUPERSEDED = "role_drift.episode_superseded"

STEPS = ("drain", "start", "move", "retire")
ADOPT = "adopt"

#: Routes an episode can take; chosen once, at episode start.
ROUTE_BUILDER = "builder_rotation"
ROUTE_REVIEWER_SEAT = "reviewer_seat"
ROUTE_REVIEWER_CODEX = "reviewer_codex"
ROUTE_UNSUPPORTED = "unsupported"

#: Drift-reason clauses that name an identity a seat switch changes.
#: ``profile_revision`` alone is a profile rollout (INFRA-515), never a
#: topology switch, so it opens no episode.
_SWITCH_CLAUSES = ("runtime:", "model:", "provider:", "role_package:")

_ID_NAMESPACE = uuid.UUID("5b0c3c2e-8e0f-4c1b-9a57-579d0000510a")

REVERT_CLEARING = (
    "revert the config/roles.yaml edit and restart the daemon (the "
    "restart supersedes this episode)"
)


#: INFRA-579 S11: the merger runtime switch's own journal, on its OWN
#: aggregate (so the episode aggregate's compare-and-set revision is
#: never moved by it), under a deterministic ``event_id``: a replayed
#: write writes nothing. Only what a reader needs is journaled:
#: ``fence`` (the ``replacement_reason`` the fence overwrote),
#: ``start`` (the installed target), and the ONE record of every
#: ``thread/start`` the switch sends -- ``start_sent`` (write-ahead,
#: committed before the RPC), ``created`` (the id it returned) and
#: ``resolved`` (installed and named, refused, or operator-cleared);
#: :func:`unresolved_start` is its only reader.
SWITCH_AGGREGATE_TYPE = "merger_switch"
SWITCH_STEPS = ("fence", "start", "start_sent", "created", "resolved")
#: The ``reviewer_channels.replacement_reason`` a Codex switch's fence
#: writes: ``<prefix><episode_id>``.
FENCE_PREFIX = "merger_switch:"


def aggregate_id(project_key: str, lane_role: str) -> str:
    return f"{project_key}:{lane_role}"


def desired_digest(desired: Mapping[str, object]) -> str:
    canonical = json.dumps(desired, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


# --- identities -------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SeatIdentity:
    """One exact seat: the cell/thread id, the session (``None`` for a
    Codex thread) and the generation (worker generation for a Builder,
    channel generation for a Reviewer)."""

    seat_id: str
    session_id: str | None
    generation: int

    def as_dict(self) -> dict[str, object]:
        return {
            "seat_id": self.seat_id,
            "session_id": self.session_id,
            "generation": self.generation,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any] | None) -> SeatIdentity | None:
        if not value:
            return None
        session = value.get("session_id")
        return cls(
            seat_id=str(value["seat_id"]),
            session_id=None if session is None else str(session),
            generation=int(value["generation"]),
        )


def observe_seat(
    executor: Database | sqlite3.Connection, project_key: str, kind: str
) -> SeatIdentity | None:
    """The seat durably holding the lane NOW, or ``None``.

    Builder: the development cell (``active``, or ``handoff_required``
    while its incumbent still runs a checkpoint) and its active worker
    binding. Reviewer: the reviewer channel's thread and generation,
    with the seat cell's active session when the channel is seat-routed.
    """

    if kind == "implementer":
        row = executor.execute(
            "SELECT b.cell_id, b.session_id, b.generation FROM project_cells AS c "
            "JOIN worker_bindings AS b ON b.cell_id = c.cell_id "
            "AND b.state = 'active' WHERE c.project_key = ? "
            "AND c.lane_role = 'development' "
            "AND c.state IN ('active', 'handoff_required') "
            "ORDER BY c.state = 'active' DESC LIMIT 1",
            (project_key,),
        ).fetchone()
        if row is None:
            return None
        return SeatIdentity(
            str(row["cell_id"]), str(row["session_id"]), int(row["generation"])
        )
    row = executor.execute(
        "SELECT thread_id, generation FROM reviewer_channels WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    if row is None:
        return None
    thread_id = str(row["thread_id"])
    session: str | None = None
    if thread_id == reviewer_seat_cell_id(project_key):
        seat = executor.execute(
            "SELECT session_id FROM worker_bindings WHERE cell_id = ? "
            "AND state = 'active'",
            (thread_id,),
        ).fetchone()
        session = None if seat is None else str(seat["session_id"])
    return SeatIdentity(thread_id, session, int(row["generation"]))


def is_successor(kind: str, old: SeatIdentity, seat: SeatIdentity) -> bool:
    """Is ``seat`` a replacement of ``old`` rather than the same seat
    re-observed under another session? Exact, from monotonic durable
    generations: every Reviewer channel move bumps the channel's
    generation; a Builder rotation binds the cell at a higher worker
    generation (or the lane moved to another cell)."""

    if seat == old:
        return False
    if kind == "merger":
        return seat.generation > old.generation
    return seat.seat_id != old.seat_id or seat.generation > old.generation


def open_episode_lanes(
    executor: Database | sqlite3.Connection, project_key: str
) -> tuple[str, ...]:
    """Every lane of ``project_key`` whose journal holds an OPEN episode."""

    prefix = f"{project_key}:"
    rows = executor.execute(
        "SELECT DISTINCT aggregate_id FROM events WHERE aggregate_type = ? "
        "AND substr(aggregate_id, 1, ?) = ? ORDER BY aggregate_id",
        (AGGREGATE_TYPE, len(prefix), prefix),
    ).fetchall()
    lanes: list[str] = []
    for row in rows:
        agg = str(row["aggregate_id"])
        episode, _ = fold(EventStore.for_aggregate(executor, AGGREGATE_TYPE, agg))
        if episode is not None and episode.state == "open":
            lanes.append(agg[len(prefix) :])
    return tuple(lanes)


# --- episode fold -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Wait:
    step: str
    reason: str
    detail: str
    clearing: str

    def as_dict(self) -> dict[str, str]:
        return {
            "step": self.step,
            "reason": self.reason,
            "detail": self.detail,
            "clearing": self.clearing,
        }


@dataclass(slots=True)
class Episode:
    episode_id: str
    project_key: str
    lane_role: str
    kind: str
    route: str
    desired_digest: str
    desired: dict[str, Any]
    old: SeatIdentity
    new: SeatIdentity | None = None
    completed: list[str] = field(default_factory=list)
    start_requested: bool = False
    state: str = "open"  # open | completed | superseded
    wait: Wait | None = None

    @property
    def next_step(self) -> str:
        for step in STEPS:
            if step not in self.completed:
                return step
        return ADOPT

    def status(self) -> dict[str, object]:
        return {
            "episode_id": self.episode_id,
            "route": self.route,
            "step": self.next_step,
            "desired_digest": self.desired_digest,
            "old": self.old.as_dict(),
            "new": None if self.new is None else self.new.as_dict(),
            "completed_steps": list(self.completed),
            "start_requested": self.start_requested,
            "waiting": (
                None
                if self.wait is None or self.wait.step != self.next_step
                else self.wait.as_dict()
            ),
        }


def fold(events: Sequence[EventRecord]) -> tuple[Episode | None, int]:
    """The newest episode of one lane's aggregate and the count of
    episodes ever started (the next episode's ordinal)."""

    episode: Episode | None = None
    started = 0
    for event in events:
        payload = event.payload
        if event.event_type == EPISODE_STARTED:
            started += 1
            old = SeatIdentity.from_dict(payload["old"])
            assert old is not None
            episode = Episode(
                episode_id=str(payload["episode_id"]),
                project_key=str(payload["project_key"]),
                lane_role=str(payload["lane_role"]),
                kind=str(payload["kind"]),
                route=str(payload["route"]),
                desired_digest=str(payload["desired_digest"]),
                desired=dict(payload["desired"]),
                old=old,
            )
            continue
        if episode is None or payload.get("episode_id") != episode.episode_id:
            continue
        if event.event_type == START_REQUESTED:
            episode.start_requested = True
        elif event.event_type == STEP_COMPLETED:
            step = str(payload["step"])
            if step not in episode.completed:
                episode.completed.append(step)
            if step == "start":
                episode.new = SeatIdentity.from_dict(payload.get("new"))
            episode.wait = None
        elif event.event_type == WAITING:
            episode.wait = Wait(
                step=str(payload["step"]),
                reason=str(payload["reason"]),
                detail=str(payload.get("detail", "")),
                clearing=str(payload.get("clearing", "")),
            )
        elif event.event_type == EPISODE_COMPLETED:
            episode.state = "completed"
        elif event.event_type == EPISODE_SUPERSEDED:
            episode.state = "superseded"
    return episode, started


def reconciling_status(
    executor: Database | sqlite3.Connection, project_key: str, lane_role: str
) -> dict[str, object] | None:
    """The OPEN episode of one lane for ``roles status``, or ``None``."""

    events = EventStore.for_aggregate(
        executor, AGGREGATE_TYPE, aggregate_id(project_key, lane_role)
    )
    episode, _ = fold(events)
    if episode is None or episode.state != "open":
        return None
    return episode.status()


# --- ports ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StepAnswer:
    """A step port's answer: ``done``, or a typed wait whose
    ``clearing`` names what clears it."""

    done: bool
    reason: str = ""
    detail: str = ""
    clearing: str = ""

    @classmethod
    def ok(cls, detail: str = "") -> StepAnswer:
        return cls(True, detail=detail)

    @classmethod
    def wait(cls, reason: str, detail: str, clearing: str) -> StepAnswer:
        return cls(False, reason, detail, clearing)


class LaneSwitch(Protocol):
    """The external half of one route. Every method is idempotent and
    re-checks the exact identities of the episode it is handed."""

    def drain_blocker(self, episode: Episode) -> StepAnswer | None: ...

    async def start(self, episode: Episode) -> StepAnswer: ...

    def move(self, episode: Episode) -> StepAnswer | Awaitable[StepAnswer]: ...

    def retire(self, episode: Episode) -> StepAnswer | Awaitable[StepAnswer]: ...

    # Optional hooks (looked up with ``getattr``): ``release(episode)``
    # undoes the route's own fence when the episode is superseded;
    # ``adopted(episode)`` runs just before the episode completes.


class SwitchPorts(Protocol):
    def switch_for(self, route: str) -> LaneSwitch: ...


def route_for(
    kind: str, desired: Mapping[str, Any], observed: Mapping[str, Any] | None
) -> str:
    runtime = desired.get("runtime")
    observed_runtime = None if observed is None else observed.get("runtime")
    if kind == "implementer":
        if runtime == "claude-code" and observed_runtime in (None, "claude-code"):
            return ROUTE_BUILDER
        return ROUTE_UNSUPPORTED
    if kind == "merger":
        if runtime == "claude-code":
            return ROUTE_REVIEWER_SEAT
        if runtime == "codex":
            return ROUTE_REVIEWER_CODEX
    return ROUTE_UNSUPPORTED


# --- DB drain probes ---------------------------------------------------------


def merger_drain_blocker(
    executor: Database | sqlite3.Connection,
    project_key: str,
    old: SeatIdentity,
    *,
    own_fence: str | None = None,
) -> StepAnswer | None:
    """A Reviewer is drained when its channel is ``ready`` and no wake is
    ``claimed``/``delivered``, ``pending`` with a ``dispatch_key`` (already
    dispatched to a seat), or ``admitted`` without a settled verdict: a
    review is never cut mid-flight. These are exactly the wakes the
    channel move's ``rotate_seat_in`` would requeue (plus the admitted
    ones it leaves to settlement). An undispatched ``pending`` wake simply
    follows the channel; a ``stalled`` one is not running.

    ``own_fence`` (INFRA-579 S11): the ``replacement_reason`` a switch's
    own fence wrote. A channel ``replacing`` under exactly that reason at
    the old identity is this switch's own boundary, so only the wakes
    are re-proven."""

    channel = executor.execute(
        "SELECT state, replacement_reason, thread_id, generation "
        "FROM reviewer_channels WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    fenced = (
        own_fence is not None
        and channel is not None
        and str(channel["state"]) == "replacing"
        and channel["replacement_reason"] == own_fence
        and str(channel["thread_id"]) == old.seat_id
        and int(channel["generation"]) == old.generation
    )
    if channel is not None and str(channel["state"]) != "ready" and not fenced:
        return StepAnswer.wait(
            "channel_not_ready",
            f"reviewer channel is {channel['state']!r}",
            "`hermes-orchestrator merger-channel-reconcile --project "
            f"{project_key} --thread {old.seat_id} --generation "
            f"{old.generation}` (an 'uncertain' channel), or finish the open "
            "replacement; the daemon retries every tick",
        )
    rows = executor.execute(
        "SELECT event_id, state FROM wake_deliveries WHERE project_key = ? "
        "AND (state IN ('claimed', 'delivered') "
        "OR (state = 'pending' AND dispatch_key IS NOT NULL)) ORDER BY event_id",
        (project_key,),
    ).fetchall()
    busy = [
        f"{row['event_id']}"
        f"({'dispatched' if row['state'] == 'pending' else row['state']})"
        for row in rows
    ]
    busy += [
        f"{event_id}(admitted)"
        for event_id in admitted_unsettled_event_ids(executor, project_key)
    ]
    if busy:
        return StepAnswer.wait(
            "drain_pending",
            "in-flight review wakes: " + ", ".join(busy),
            "none needed: clears when the review's verdict settles (a wake "
            "that ended without one goes `stalled` and stops blocking)",
        )
    return None


def builder_children(
    executor: Database | sqlite3.Connection, project_key: str, seat: SeatIdentity
) -> int:
    """The Builder seat's current workers, as the ONE active-worker
    predicate counts them (``execution_occupancy.active_workers``: live
    child executions plus launch reservations, paired by exact
    ``tool_use_id``), for the seat's cell. Matched on the cell alone
    (``active_workers`` reports one entry per cell, under the cell's own
    session), so a lagging session column never hides a worker."""

    occupancy = active_workers(executor, project_key=project_key)
    return sum(
        session.workers
        for session in occupancy.sessions
        if session.cell_id == seat.seat_id
    )


_CHILDREN_CLEARING = (
    "none needed: clears when the Builder's children return (a stale "
    "reserved packet is cleared with the packet gate's `reject_packet`)"
)


def _rotation_in_flight_clear(
    executor: Database | sqlite3.Connection, cell_id: str
) -> str:
    """The ``rotation_in_flight`` wait's clear text (correction e677d58a
    packet 4): ordinarily the daemon's own rotation continuation finishes
    the open attempt by itself, but when the cell's newest handoff has a
    PENDING ``rotation_abandon_required`` decision the continuation
    (``_rotation_continuation_owns``) keeps answering ``rotation_
    attempt_open`` for a stopped attempt no relaunch will ever finish --
    only the operator's abandon can. Named here exactly as
    ``LeadRotation._abandon_command`` builds it, so the two never drift
    apart."""

    from hermes_orchestrator.operator_decisions import (
        ROTATION_ABANDON_REQUIRED_CATEGORY,
    )

    handoff = executor.execute(
        "SELECT handoff_id FROM handoffs WHERE cell_id = ? "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (cell_id,),
    ).fetchone()
    if handoff is not None:
        handoff_id = str(handoff["handoff_id"])
        pending = executor.execute(
            "SELECT 1 FROM operator_decisions WHERE request_key = ? "
            "AND status = 'pending'",
            (f"{ROTATION_ABANDON_REQUIRED_CATEGORY}:{handoff_id}",),
        ).fetchone()
        if pending is not None:
            return (
                f"run `rotate-lead --cell {cell_id} --abandon "
                f"--handoff {handoff_id}`"
            )
    return (
        "none needed: the daemon's rotation continuation finishes it "
        "(`hermes-orchestrator rotate-lead` resumes it by hand)"
    )


def builder_drain_blocker(
    executor: Database | sqlite3.Connection,
    project_key: str,
    old: SeatIdentity,
    rotation_owner: Callable[[str], str | None] | None,
) -> StepAnswer | None:
    """A Builder is drained at its idle boundary: no rotation already in
    flight, no running child, and a Stop newer than its last turn."""

    owner = None if rotation_owner is None else rotation_owner(old.seat_id)
    if owner is not None:
        return StepAnswer.wait(
            "rotation_in_flight",
            f"cell {old.seat_id!r}: {owner}",
            _rotation_in_flight_clear(executor, old.seat_id),
        )
    children = builder_children(executor, project_key, old)
    if children:
        return StepAnswer.wait(
            "builder_children_running",
            f"session {old.session_id!r} has {children} running or reserved "
            "child(ren); a Builder is never relaunched under them",
            _CHILDREN_CLEARING,
        )
    if old.session_id is None or not seat_is_idle(executor, old.session_id):
        return StepAnswer.wait(
            "builder_turn_active",
            f"session {old.session_id!r} has no Stop newer than its last turn",
            "none needed: clears at the Builder's next Stop",
        )
    return None


# --- the merger switch journal (INFRA-579 S11) --------------------------------


def switch_journal(
    executor: Database | sqlite3.Connection, episode: Episode
) -> dict[str, dict[str, Any]]:
    """``{step: payload}`` of every ``merger_switch.<step>`` event this
    episode journaled."""

    events = EventStore.for_aggregate(
        executor,
        SWITCH_AGGREGATE_TYPE,
        aggregate_id(episode.project_key, episode.lane_role),
    )
    prefix = f"{SWITCH_AGGREGATE_TYPE}."
    return {
        event.event_type[len(prefix) :]: dict(event.payload)
        for event in events
        if event.payload.get("episode_id") == episode.episode_id
        and event.event_type.startswith(prefix)
    }


def _switch_event(
    project_key: str,
    episode_id: str,
    route: str,
    step: str,
    payload: Mapping[str, Any],
    *,
    actor: str = "merger_switch",
    occurred_at: str | None = None,
    key: str = "",
) -> EventInput:
    """The ONE ``merger_switch.<step>`` event of ``episode_id`` (and
    ``key``, for a step an episode may record more than once): its
    ``event_id`` is a uuid5 of the episode, step and key (the column is
    UNIQUE), so a replay can never append a second."""

    if step not in SWITCH_STEPS:
        raise ValueError(f"unknown merger switch step {step!r}")
    stamp = {} if occurred_at is None else {"occurred_at": occurred_at}
    return EventInput(
        event_type=f"merger_switch.{step}",
        aggregate_type=SWITCH_AGGREGATE_TYPE,
        aggregate_id=aggregate_id(project_key, "merger"),
        payload={"episode_id": episode_id, "route": route, **payload},
        correlation_id=episode_id,
        actor=actor,
        event_id=str(
            uuid.uuid5(
                _ID_NAMESPACE, f"{SWITCH_AGGREGATE_TYPE}:{episode_id}:{step}{key}"
            )
        ),
        **stamp,
    )


def journal_switch_step(
    database: Database, episode: Episode, step: str, payload: Mapping[str, Any]
) -> bool:
    """Append this episode's ONE ``merger_switch.<step>`` event. ``False``
    (zero writes) when it already exists."""

    try:
        with database.transaction() as connection:
            EventStore(database).append(
                connection,
                _switch_event(
                    episode.project_key,
                    episode.episode_id,
                    episode.route,
                    step,
                    payload,
                ),
            )
    except sqlite3.IntegrityError:
        return False
    return True


def unresolved_starts(
    executor: Database | sqlite3.Connection, project_key: str
) -> list[dict[str, Any]]:
    """Every ``thread/start`` a merger switch of ``project_key`` sent
    whose outcome is not resolved, oldest first: ``{record_id,
    episode_id, route, sent_at, thread_id}`` where ``thread_id`` is the
    id the RPC returned (``merger_switch.created``), ``None`` while no
    id was recorded (the RPC timed out, was cancelled, returned no id,
    or the process died mid-call). ``merger_switch.resolved`` naming
    the ``record_id`` ends a record."""

    records: dict[str, dict[str, Any]] = {}
    prefix = f"{SWITCH_AGGREGATE_TYPE}."
    for event in EventStore.for_aggregate(
        executor, SWITCH_AGGREGATE_TYPE, aggregate_id(project_key, "merger")
    ):
        step = event.event_type.removeprefix(prefix)
        if step == "start_sent":
            records[event.event_id] = {
                "record_id": event.event_id,
                "episode_id": event.payload.get("episode_id"),
                "route": event.payload.get("route"),
                "sent_at": event.occurred_at,
                "thread_id": None,
            }
        elif step == "created":
            record = records.get(str(event.payload.get("record_id")))
            if record is not None:
                record["thread_id"] = event.payload.get("thread_id")
        elif step == "resolved":
            records.pop(str(event.payload.get("record_id")), None)
    return list(records.values())


def unresolved_start(
    executor: Database | sqlite3.Connection, project_key: str
) -> dict[str, Any] | None:
    """THE unresolved ``thread/start`` record every create path of a
    merger switch reads first (:func:`unresolved_starts`), the newest
    one carrying a created id before any id-less one; ``None`` when
    every ``thread/start`` ever sent is resolved."""

    records = unresolved_starts(executor, project_key)
    known = [record for record in records if record["thread_id"]]
    return (known or records or [None])[-1]


def _journal_start_sent_in(
    database: Database,
    connection: sqlite3.Connection,
    episode: Episode,
    *,
    now: datetime,
) -> dict[str, Any]:
    """Append ``episode``'s next ``merger_switch.start_sent`` (one per
    ``thread/start`` it sends: the key is its ordinal) and return the
    record."""

    ordinal = sum(
        1
        for event in EventStore.for_aggregate(
            connection,
            SWITCH_AGGREGATE_TYPE,
            aggregate_id(episode.project_key, "merger"),
        )
        if event.event_type == f"{SWITCH_AGGREGATE_TYPE}.start_sent"
        and event.payload.get("episode_id") == episode.episode_id
    )
    event = _switch_event(
        episode.project_key,
        episode.episode_id,
        episode.route,
        "start_sent",
        {"old": episode.old.as_dict()},
        occurred_at=now.isoformat(),
        key=f":{ordinal}",
    )
    EventStore(database).append(connection, event)
    return {
        "record_id": event.event_id,
        "episode_id": episode.episode_id,
        "route": episode.route,
        "sent_at": now.isoformat(),
        "thread_id": None,
    }


def _record_event_in(
    database: Database,
    connection: sqlite3.Connection,
    project_key: str,
    record: Mapping[str, Any],
    step: str,
    payload: Mapping[str, Any],
    *,
    actor: str,
    now: datetime,
) -> bool:
    """Append ``record``'s ONE ``merger_switch.<step>`` (``created`` or
    ``resolved``); ``False`` (zero writes) when it already exists."""

    event = _switch_event(
        project_key,
        str(record["episode_id"]),
        str(record.get("route") or ROUTE_REVIEWER_CODEX),
        step,
        {**payload, "record_id": record["record_id"]},
        actor=actor,
        occurred_at=now.isoformat(),
        key=f":{record['record_id']}",
    )
    exists = connection.execute(
        "SELECT 1 FROM events WHERE event_id = ?", (event.event_id,)
    ).fetchone()
    if exists is not None:
        return False
    EventStore(database).append(connection, event)
    return True


def switch_clear_command(project_key: str, thread_id: str | None = None) -> str:
    thread = "" if thread_id is None else f" --thread {thread_id}"
    return f"`hermes-orchestrator roles switch-clear --project {project_key}{thread}`"


#: ``roles switch-clear`` (no ``--thread``) refused: the unresolved
#: ``thread/start`` record names the task it created; only the operator's
#: ``--thread <id>`` assertion that the task is gone clears it.
SWITCH_START_HAS_TASK = "switch_start_has_task"
#: ``roles switch-clear --thread <id>`` refused: no unresolved
#: ``thread/start`` record names that task; nothing is cleared.
SWITCH_RECORD_NOT_FOUND = "switch_record_not_found"


class SwitchClearRefused(RuntimeError):
    """``roles switch-clear`` refused with zero writes; ``code`` is the
    registered refusal code."""

    def __init__(self, code: str, message: str, *, thread_id: str) -> None:
        super().__init__(message)
        self.code = code
        self.thread_id = thread_id


class _StartRecordOpen(RuntimeError):
    """A switch's write-ahead found an unresolved ``thread/start`` record
    committed by a racing stepper; it appended nothing and sends
    nothing."""

    def __init__(self, record: Mapping[str, Any]) -> None:
        super().__init__(f"thread/start record {record['record_id']} is open")
        self.record = record


def clear_switch_uncertain(
    database: Database,
    project_key: str,
    *,
    now: datetime,
    thread_id: str | None = None,
) -> dict[str, Any]:
    """The operator's clear of a merger switch's unresolved
    ``thread/start`` record (``roles switch-clear``), resolved
    ``operator_clear`` so the next switch may create a task.

    Without ``thread_id`` it clears the id-less records only: the
    operator asserts that the ``thread/start`` created no task (see
    :func:`_uncertain_clearing` for the evidence checked first). Refused
    (:class:`SwitchClearRefused`, ``switch_start_has_task``, zero writes)
    while any unresolved record carries the id its ``thread/start``
    returned: that clear needs the operator's explicit ``thread_id``.

    With ``thread_id`` the operator asserts that the task the record
    names is gone in Codex (archived or deleted, so the switch waits
    ``switch_target_unreadable`` on it forever): exactly the unresolved
    record(s) naming that id are resolved, and nothing else is written.
    Refused (``switch_record_not_found``, zero writes) when no
    unresolved record names it. Plain SQL: no Codex stack is needed.
    Idempotent: without ``thread_id`` and nothing to clear it writes
    nothing and says so."""

    with database.transaction() as connection:
        records = unresolved_starts(connection, project_key)
        if thread_id is not None:
            targets = [r for r in records if r["thread_id"] == thread_id]
            if not targets:
                raise SwitchClearRefused(
                    SWITCH_RECORD_NOT_FOUND,
                    "no unresolved thread/start record of this project's "
                    f"merger switch names Codex task {thread_id!r}; nothing "
                    "was cleared",
                    thread_id=thread_id,
                )
        else:
            known = [record for record in records if record["thread_id"]]
            if known:
                named = str(known[-1]["thread_id"])
                raise SwitchClearRefused(
                    SWITCH_START_HAS_TASK,
                    f"the switch's thread/start record {known[-1]['record_id']} "
                    f"names Codex task {named!r}, which that call created: "
                    "while it exists the next merger switch tick adopts it; "
                    "once it is gone in Codex, "
                    f"{switch_clear_command(project_key, named)} clears the "
                    "record; nothing was cleared",
                    thread_id=named,
                )
            targets = records
        for record in targets:
            _record_event_in(
                database,
                connection,
                project_key,
                record,
                "resolved",
                {"by": "operator_clear"},
                actor="operator",
                now=now,
            )
    return {
        "project_key": project_key,
        "cleared_records": targets,
        "cleared": bool(targets),
    }


# --- route implementations ---------------------------------------------------


class UnavailableSwitch:
    """A route this slice cannot drive: it waits at ``drain`` (so no
    boundary is taken for nothing) with a typed reason."""

    def __init__(
        self, reason: str, detail: str, clearing: str = REVERT_CLEARING
    ) -> None:
        self._answer = StepAnswer.wait(reason, detail, clearing)

    def drain_blocker(self, episode: Episode) -> StepAnswer | None:
        return self._answer

    async def start(self, episode: Episode) -> StepAnswer:
        return self._answer

    def move(self, episode: Episode) -> StepAnswer:
        return self._answer

    def retire(self, episode: Episode) -> StepAnswer:
        return self._answer


class BuilderRotationSwitch:
    """Builder model/package change through the ``LeadRotation`` handoff:
    ``replace`` is ``cli._ProfileWorkerReplacer.replace`` in production
    (``request_rotation`` for the exact session, then ``rotate-lead``
    once its checkpoint is submitted), which launches the new session
    under the daemon's desired template."""

    def __init__(
        self,
        database: Database,
        *,
        replace: Callable[[WorkerTarget], Awaitable[OwnerAnswer]],
        rotation_owner: Callable[[str], str | None] | None = None,
    ) -> None:
        self._database = database
        self._replace = replace
        self._rotation_owner = rotation_owner

    def drain_blocker(self, episode: Episode) -> StepAnswer | None:
        return builder_drain_blocker(
            self._database, episode.project_key, episode.old, self._rotation_owner
        )

    async def start(self, episode: Episode) -> StepAnswer:
        # The engine proved, this tick, that the lane still holds the old
        # seat and re-proved the drain (children included) immediately
        # before this call.
        answer = await self._replace(
            WorkerTarget(
                project_key=episode.project_key,
                role="implementer",
                seat_id=episode.old.seat_id,
                generation=episode.old.generation,
                session_id=episode.old.session_id,
            )
        )
        current = observe_seat(self._database, episode.project_key, "implementer")
        if current is not None and current != episode.old:
            return StepAnswer.ok()
        if answer.failure is not None:
            return StepAnswer.wait(
                f"builder_rotation_{answer.failure}",
                answer.note or "",
                "resolve the refusal the detail names (the daemon retries "
                f"every tick), or {REVERT_CLEARING}",
            )
        return StepAnswer.wait(
            "builder_rotation_pending",
            answer.note or "rotation requested",
            "none needed: the incumbent's handoff and the daemon's rotation "
            "continuation finish it (`hermes-orchestrator rotate-lead` by hand)",
        )

    def move(self, episode: Episode) -> StepAnswer:
        new = episode.new
        assert new is not None
        row = self._database.execute(
            "SELECT 1 FROM cmux_surface_bindings WHERE role = 'lead' "
            "AND cell_id = ? AND session_id = ? AND state = 'active'",
            (new.seat_id, new.session_id),
        ).fetchone()
        if row is None:
            return StepAnswer.wait(
                "lead_surface_not_moved",
                f"no active lead surface names session {new.session_id!r}",
                "none needed: the rotation's install binds it (`hermes-"
                "orchestrator rotate-lead` resumes an interrupted rotation)",
            )
        return StepAnswer.ok()

    def retire(self, episode: Episode) -> StepAnswer:
        old = episode.old
        bound = self._database.execute(
            "SELECT 1 FROM worker_bindings WHERE cell_id = ? AND session_id = ? "
            "AND state = 'active' UNION ALL SELECT 1 FROM cmux_surface_bindings "
            "WHERE role = 'lead' AND session_id = ? AND state = 'active'",
            (old.seat_id, old.session_id, old.session_id),
        ).fetchone()
        if bound is not None:
            return StepAnswer.wait(
                "old_seat_still_bound",
                f"session {old.session_id!r} still holds an active binding",
                "none needed: the rotation retires it (`hermes-orchestrator "
                "rotate-lead` resumes an interrupted rotation)",
            )
        return StepAnswer.ok()


class ReviewerSeatSwitch:
    """Reviewer onto a managed Claude seat through
    ``ReviewSeatRecovery.switch_in`` (launch, then ONE install
    transaction that moves the channel, binds the package and replaces
    the pair member). ``recovery`` composes the daemon's review-lane
    recovery per call; ``None`` when it cannot be composed."""

    def __init__(self, database: Database, recovery: Callable[[], Any]) -> None:
        self._database = database
        self._recovery = recovery

    def drain_blocker(self, episode: Episode) -> StepAnswer | None:
        return merger_drain_blocker(self._database, episode.project_key, episode.old)

    async def start(self, episode: Episode) -> StepAnswer:
        # As for the Builder: the engine proved the lane still holds the
        # old seat and re-proved the drain immediately before this call.
        # No fence: ``switch_in`` launches first and moves the channel in
        # ONE install transaction (the channel CAS on the drained
        # identity), so there is no window with a half-moved channel.
        recovery = self._recovery()
        if recovery is None:
            return StepAnswer.wait(
                "review_lane_unavailable",
                "the review-lane recovery could not be composed (cmux, the "
                "profile pool or the merger runtime is unavailable)",
                f"configure cmux and the profile pool, or {REVERT_CLEARING}",
            )
        outcome = await recovery.switch_in(
            episode.project_key,
            expected_thread_id=episode.old.seat_id,
            expected_generation=episode.old.generation,
        )
        current = observe_seat(self._database, episode.project_key, "merger")
        if current is not None and current != episode.old:
            return StepAnswer.ok()
        if outcome is None:
            # ``switch_in`` returns ``None`` only when the channel no
            # longer holds the drained (thread, generation); the tick
            # observed it did, so it moved in between. The next tick sees
            # the move: a successor completes the start, anything else
            # supersedes (``_supersede_reason``).
            return StepAnswer.wait(
                "channel_moved",
                "the reviewer channel moved off the drained identity during "
                "this attempt",
                "none needed: the next tick re-observes the lane",
            )
        return StepAnswer.wait(
            f"review_seat_{outcome.status}",
            outcome.detail,
            "the step the detail names; the daemon retries every tick",
        )

    def move(self, episode: Episode) -> StepAnswer:
        new = episode.new
        row = self._database.execute(
            "SELECT thread_id, generation, state FROM reviewer_channels "
            "WHERE project_key = ?",
            (episode.project_key,),
        ).fetchone()
        if (
            new is None
            or row is None
            or str(row["thread_id"]) != reviewer_seat_cell_id(episode.project_key)
            or int(row["generation"]) != new.generation
            or str(row["state"]) != "ready"
        ):
            return StepAnswer.wait(
                "channel_not_moved",
                "reviewer channel does not name the new seat at generation "
                f"{None if new is None else new.generation}",
                "none needed: the switch-in install moves it",
            )
        return StepAnswer.ok()

    def retire(self, episode: Episode) -> StepAnswer:
        old = episode.old
        if old.session_id is None:
            # A Codex thread: the channel no longer references it. It is
            # deliberately left unarchived, named and pinned: a later
            # switch back to Codex RE-ADOPTS it (``ReviewerCodexSwitch``),
            # so the project keeps ONE visible Reviewer task (INFRA-303).
            return StepAnswer.ok(f"codex thread {old.seat_id!r} left unreferenced")
        bound = self._database.execute(
            "SELECT 1 FROM worker_bindings WHERE cell_id = ? AND session_id = ? "
            "AND state = 'active'",
            (old.seat_id, old.session_id),
        ).fetchone()
        if bound is not None:
            return StepAnswer.wait(
                "old_seat_still_bound",
                f"seat session {old.session_id!r} is still registered",
                "none needed: the switch-in registration retires it",
            )
        return StepAnswer.ok()


_SWITCH_RETIRE_REASON = "merger_runtime_switch"


def _uncertain_clearing(
    project_key: str, record: Mapping[str, Any] | None = None
) -> str:
    keep = (
        "in Codex, keep exactly one task for this project named `Reviewer: "
        f"{project_key}` (the next tick adopts it)"
    )
    if record is None:
        return f"{keep}; or {REVERT_CLEARING}"
    return (
        f"{keep}. Before clearing, look for the task the unrecorded "
        f"thread/start (sent at {record['sent_at']}) may have created: the "
        "Codex App Server's `thread/list` (archived=false, every page) "
        "gives each task's id, name and createdAt, and a task with NO name "
        f"created at or after {record['sent_at']} is that task (no "
        "hermes-orchestrator command lists unnamed tasks). One found: name "
        f"it `Reviewer: {project_key}` in Codex and the next tick adopts "
        f"it. None found: {switch_clear_command(project_key)} (the next tick "
        f"then creates one). Or {REVERT_CLEARING}"
    )


def release_merger_fence(
    database: Database,
    project_key: str,
    old: SeatIdentity,
    fence: str,
    prior_reason: str | None,
    now: datetime,
) -> str | None:
    """Undo a Codex switch's own fence: ``replacing`` under exactly
    ``fence`` at the old identity goes back to ``ready`` with the
    ``replacement_reason`` the fence overwrote. A compare-and-set; zero
    writes (``None``) for any other row, else the reason released.
    Plain SQL on purpose: the daemon that supersedes an episode may
    compose no Codex stack at all (it restarted onto another topology).
    The fence carries no ``thread/start`` evidence (the switch's
    ``start_sent`` record does, :func:`unresolved_start`), so releasing
    it never loses a task."""

    with database.transaction() as connection:
        cursor = connection.execute(
            "UPDATE reviewer_channels SET state = 'ready', "
            "replacement_reason = ?, updated_at = ? "
            "WHERE project_key = ? AND thread_id = ? AND generation = ? "
            "AND state = 'replacing' AND replacement_reason = ?",
            (
                prior_reason,
                now.isoformat(),
                project_key,
                old.seat_id,
                old.generation,
                fence,
            ),
        )
    return fence if cursor.rowcount == 1 else None


def fence_clear_command(project_key: str) -> str:
    """The operator command that releases a merger switch's fence."""

    return (
        "`hermes-orchestrator roles switch-clear --project "
        f"{project_key} --release-fence`"
    )


def release_switch_fence(
    database: Database, project_key: str, now: datetime
) -> str | None:
    """Release WHATEVER merger-switch fence holds ``project_key``'s
    reviewer channel -- the fence of an episode no daemon step will
    drive (the project is not opted into ``policy.role_drift_reconcile``,
    or the operator's ``roles switch-clear --release-fence``). The
    channel's own ``(thread_id, generation)`` is the fenced identity and
    the switch's journaled ``merger_switch.fence`` names the
    ``replacement_reason`` it overwrote; the write is
    :func:`release_merger_fence`'s compare-and-set, so a replay, a
    channel that is not fenced, or one another fence holds writes
    nothing (``None``). Safe against a racing switch: its install
    (``complete_replacement``) and its ``thread/start`` both require the
    fence, so they refuse and the next reconcile tick re-fences and
    re-proves the drain; any ``thread/start`` already sent is kept by
    its record (:func:`unresolved_start`), never by the fence."""

    row = database.execute(
        "SELECT thread_id, generation, state, replacement_reason "
        "FROM reviewer_channels WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    if row is None or row["state"] != "replacing":
        return None
    fence = str(row["replacement_reason"] or "")
    if not fence.startswith(FENCE_PREFIX):
        return None
    episode_id = fence[len(FENCE_PREFIX) :]
    prior: str | None = None
    for event in EventStore.for_aggregate(
        database, SWITCH_AGGREGATE_TYPE, aggregate_id(project_key, "merger")
    ):
        if (
            event.event_type == f"{SWITCH_AGGREGATE_TYPE}.fence"
            and event.payload.get("episode_id") == episode_id
        ):
            value = event.payload.get("prior_replacement_reason")
            prior = None if value is None else str(value)
    return release_merger_fence(
        database,
        project_key,
        SeatIdentity(str(row["thread_id"]), None, int(row["generation"])),
        fence,
        prior,
        now,
    )


class ReviewerCodexSwitch:
    """Reviewer from a managed Claude seat onto a Codex App Server task
    (INFRA-579 S11), through the channel store's own replacement
    compare-and-sets -- the sequence ``sol_task_reconcile`` already
    proved (``begin_replacement`` -> ``complete_replacement`` ->
    ``configure_adopted_thread``):

    * ``drain``: :func:`merger_drain_blocker` (``drain_pending`` while a
      review is in flight).
    * ``start``: ``verify_chatgpt_auth`` (``chatgpt_auth``: no thread RPC
      is sent), then the ONE target resolution every attempt runs, fenced
      or not, before it writes anything (:meth:`_resolve_target`): this
      episode's journaled ``start`` target; else the task an unresolved
      ``thread/start`` record names (:func:`unresolved_start`, adopted by
      id); else the ONE existing ``Reviewer:``/``Merger:`` task for the
      project, RE-ADOPTED (the INFRA-303 one-visible-task rule, narrowed
      exactly like ``CodexMerger.adoptable_sol_task``); an id-less
      unresolved record with no such task waits
      ``switch_thread_uncertain``; only with no record and no task is a
      thread created. An adopt target is read (``thread/status``) before
      the fence. Then ``merger_switch.fence`` (the ``replacement_reason``
      the fence overwrites) is journaled, ``begin_replacement`` fences
      the channel at the drained identity and the drain is re-proven
      under the fence (a wake that landed first releases it and waits).
      A create journals ``merger_switch.start_sent`` in its own committed
      transaction before the ``thread/start`` RPC, and the returned id
      as ``merger_switch.created`` in the transaction that journals the
      launch cohort: a timeout, a cancellation, a crash or a SIGKILL
      leaves the record unresolved, so no path ever sends a second
      ``thread/start`` over it. ``merger_switch.start`` records the
      target, the target's retirement/reconciliation reservation is
      re-checked, then ``complete_replacement`` installs it at
      generation+1 (``configuring``) -- the LAST effect, because the
      engine completes ``start`` from the observed successor alone. A
      wait releases the fence (the old seat serves meanwhile); the
      ``thread/start`` record alone gates creation. The write-ahead
      re-reads the open records inside its own transaction, so two
      racing steppers never both append a record and send.
    * ``move``: ``configure_adopted_thread`` proves the task's own
      model/provider, names and pins it, binds the package and publishes
      ``ready``; only the ``thread/start`` records belonging to the
      installed task are resolved (the one naming its id, the id-less
      one it was adopted for, or this episode's own id-less start);
      the pair's reviewer member follows (``replace_reviewer_member``).
    * ``retire``: the old seat's worker binding is retired and its
      surfaces go ``residual`` (``CmuxResidualSweep`` closes the pane).
    * ``release`` (superseded): :func:`release_merger_fence`.

    ``channels(project_key)`` is the RPC-backed ``CodexMerger`` serving
    the project, ``None`` when this daemon composes none (the switch
    waits ``codex_unavailable`` at drain, zero writes). ``teams()`` is
    the pair service, ``None`` to skip the pair."""

    def __init__(
        self,
        database: Database,
        channels: Callable[[str], Any | None],
        teams: Callable[[], Any | None],
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._channels = channels
        self._teams = teams
        self._now = now or (lambda: datetime.now(UTC))

    @staticmethod
    def fence_reason(episode: Episode) -> str:
        return f"{FENCE_PREFIX}{episode.episode_id}"

    @staticmethod
    def _unavailable(episode: Episode) -> StepAnswer:
        return StepAnswer.wait(
            "codex_unavailable",
            "this daemon composes no Codex App Server merger stack for "
            f"{episode.project_key!r} (the merge flow has no RPC transport "
            "serving it)",
            "run the daemon with the Codex App Server available and a codex "
            f"merger binding in config/roles.yaml, or {REVERT_CLEARING}",
        )

    @staticmethod
    def _moved(episode: Episode) -> StepAnswer:
        return StepAnswer.wait(
            "channel_moved",
            "the reviewer channel no longer holds the drained identity "
            f"{episode.old.as_dict()}",
            "none needed: the next tick re-observes the lane",
        )

    def drain_blocker(self, episode: Episode) -> StepAnswer | None:
        if episode.old.seat_id != reviewer_seat_cell_id(episode.project_key):
            return StepAnswer.wait(
                "codex_to_codex_unsupported",
                f"the lane holds Codex thread {episode.old.seat_id!r}; only a "
                "managed seat is switched onto a Codex task",
                REVERT_CLEARING,
            )
        if self._channels(episode.project_key) is None:
            return self._unavailable(episode)
        return merger_drain_blocker(
            self._database,
            episode.project_key,
            episode.old,
            own_fence=self.fence_reason(episode),
        )

    def _release(self, episode: Episode) -> str | None:
        plan = switch_journal(self._database, episode).get("fence")
        return release_merger_fence(
            self._database,
            episode.project_key,
            episode.old,
            self.fence_reason(episode),
            None if plan is None else plan.get("prior_replacement_reason"),
            self._now(),
        )

    def _released_wait(self, episode: Episode, answer: StepAnswer) -> StepAnswer:
        """``answer``, after releasing this switch's fence so the old seat
        serves meanwhile. Always: an unresolved ``thread/start`` record,
        not the fence, gates every create path (:func:`unresolved_start`)."""

        self._release(episode)
        return answer

    async def _resolve_target(
        self, merger: Any, episode: Episode, journal: Mapping[str, Any]
    ) -> tuple[str | None, str, StepAnswer | None]:
        """``(target, mode, wait)``: the ONE target resolution (see the
        class docstring); ``target`` ``None`` with no wait means create.
        No write."""

        from hermes_orchestrator.codex_merger import MergerThreadUncertain
        from hermes_orchestrator.codex_rpc import CodexRequestFailed

        project_key = episode.project_key
        started = journal.get("start")
        if started is not None:
            return str(started["target"]), str(started.get("mode")), None
        record = unresolved_start(self._database, project_key)
        if record is not None and record["thread_id"]:
            target, mode = str(record["thread_id"]), "created"
            gone = (
                f"a task gone in Codex (archived or deleted): "
                f"{switch_clear_command(project_key, target)} resolves its "
                "thread/start record and the next tick creates one"
            )
        else:
            try:
                found = await merger.adoptable_sol_task(project_key)
            except MergerThreadUncertain as error:
                return (
                    None,
                    "",
                    StepAnswer.wait(
                        "switch_thread_uncertain",
                        str(error),
                        _uncertain_clearing(project_key, record),
                    ),
                )
            if found is None and record is not None:
                return (
                    None,
                    "",
                    StepAnswer.wait(
                        "switch_thread_uncertain",
                        f"a thread/start sent at {record['sent_at']} (switch "
                        f"{record['episode_id']}) has no recorded outcome and "
                        f"no Reviewer task is found for {project_key!r}; no "
                        "second task is created",
                        _uncertain_clearing(project_key, record),
                    ),
                )
            if found is None:
                return None, "create", None
            target, mode = str(found), "adopt"
            gone = (
                f"a task that is not this project's Reviewer: rename it in "
                "Codex so it is no longer named `Reviewer: "
                f"{project_key}` (the next tick then creates one)"
            )
        try:
            await merger.thread_status(target)
        except CodexRequestFailed as error:
            return (
                None,
                "",
                StepAnswer.wait(
                    "switch_target_unreadable",
                    f"Codex task {target!r} could not be read: {error}",
                    "none needed for a transient App Server failure (the "
                    f"daemon retries every tick); for {gone}; or "
                    f"{REVERT_CLEARING}",
                ),
            )
        return target, mode, None

    async def _create(
        self, merger: Any, episode: Episode
    ) -> tuple[str | None, StepAnswer | None]:
        """Send the switch's ``thread/start`` behind its write-ahead
        ``merger_switch.start_sent`` record: ``(thread_id, None)`` or
        ``(None, wait)``."""

        from hermes_orchestrator.codex_merger import StaleChannelError
        from hermes_orchestrator.codex_rpc import CodexRequestFailed

        project_key = episode.project_key
        record: dict[str, Any] = {}

        def write_ahead(connection: sqlite3.Connection) -> None:
            # Re-read under this BEGIN IMMEDIATE transaction: a racing
            # stepper whose record committed after this attempt resolved
            # its target wins, and this attempt sends nothing.
            raced = unresolved_starts(connection, project_key)
            if raced:
                raise _StartRecordOpen(raced[-1])
            record.update(
                _journal_start_sent_in(
                    self._database, connection, episode, now=self._now()
                )
            )

        def created(connection: sqlite3.Connection, thread_id: str) -> None:
            _record_event_in(
                self._database,
                connection,
                project_key,
                record,
                "created",
                {"thread_id": thread_id},
                actor="merger_switch",
                now=self._now(),
            )

        try:
            target = await merger.start_replacement_thread(
                project_key,
                expected_thread_id=episode.old.seat_id,
                expected_generation=episode.old.generation,
                fence_reason=self.fence_reason(episode),
                write_ahead=write_ahead,
                on_created=created,
            )
        except StaleChannelError:
            # Refused before the write-ahead: nothing was sent.
            return None, self._moved(episode)
        except _StartRecordOpen as raced:
            # Lost the race to another stepper's write-ahead: nothing sent.
            return None, self._released_wait(
                episode,
                StepAnswer.wait(
                    "switch_start_in_flight",
                    f"thread/start record {raced.record['record_id']} (switch "
                    f"{raced.record['episode_id']}) committed first; this "
                    "attempt sent no thread/start",
                    "none needed: the next tick reads that record and adopts "
                    "the task it names",
                ),
            )
        except CodexRequestFailed as error:
            # Definitive: the App Server refused it, no task exists.
            with self._database.transaction() as connection:
                assert record, "CodexRequestFailed only follows the write-ahead"
                _record_event_in(
                    self._database,
                    connection,
                    project_key,
                    record,
                    "resolved",
                    {"by": "refused"},
                    actor="merger_switch",
                    now=self._now(),
                )
            return None, self._released_wait(
                episode,
                StepAnswer.wait(
                    "switch_thread_start_refused",
                    f"thread/start was refused: {error}",
                    "none needed for a transient App Server refusal (the "
                    f"daemon retries every tick); otherwise {REVERT_CLEARING}",
                ),
            )
        # Any other outcome -- a timeout, a cancellation, a start that
        # returned no id, the process killed mid-call -- propagates and
        # leaves the committed ``start_sent`` record unresolved: every
        # later attempt reads it first and never sends a second start.
        return target, None

    async def start(self, episode: Episode) -> StepAnswer:
        merger = self._channels(episode.project_key)
        if merger is None:
            return self._unavailable(episode)
        try:
            return await self._start(merger, episode)
        except (Exception, asyncio.CancelledError):
            # A start that FAILED -- a thread/start timeout, a
            # cancellation, a start that returned no id, any other raise
            # -- never leaves its fence behind: the old seat serves again
            # at once (the seat driver waits ``merger_switch_fenced`` on
            # a fenced channel), and the next attempt re-fences. The
            # committed ``start_sent`` record, not the fence, keeps a
            # possibly-created task (:func:`release_merger_fence`). Only
            # a process killed mid-call skips this; the next daemon tick
            # then resumes (or, not opted in, releases) it.
            self._release(episode)
            raise

    async def _start(self, merger: Any, episode: Episode) -> StepAnswer:
        from hermes_orchestrator.codex_merger import (
            MergerThreadUncertain,
            StaleChannelError,
        )

        project_key, old = episode.project_key, episode.old
        fence = self.fence_reason(episode)
        health = await merger.verify_chatgpt_auth()
        if not health.eligible:
            return self._released_wait(
                episode,
                StepAnswer.wait(
                    "chatgpt_auth",
                    f"failed: chatgpt_auth ({health.reason}): the Codex App "
                    "Server is not signed in with ChatGPT; this attempt sent "
                    "no thread RPC",
                    "sign the Codex App Server in with ChatGPT; the daemon "
                    f"retries every tick, or {REVERT_CLEARING}",
                ),
            )
        channel = merger.read_channel(project_key)
        if channel is None or (channel.thread_id, channel.generation) != (
            old.seat_id,
            old.generation,
        ):
            return self._moved(episode)
        journal = switch_journal(self._database, episode)
        target, mode, wait = await self._resolve_target(merger, episode, journal)
        if wait is not None:
            return self._released_wait(episode, wait)
        if not (channel.state == "replacing" and channel.replacement_reason == fence):
            if "fence" not in journal:
                journal_switch_step(
                    self._database,
                    episode,
                    "fence",
                    {
                        "old": old.as_dict(),
                        "prior_replacement_reason": channel.replacement_reason,
                    },
                )
            try:
                merger.begin_replacement(
                    project_key,
                    expected_thread_id=old.seat_id,
                    expected_generation=old.generation,
                    reason=fence,
                )
            except StaleChannelError:
                return self._moved(episode)
            # Fence first, then re-prove the drain under it: a wake that
            # reached the old seat just before the fence releases it --
            # even with a ``thread/start`` record unresolved, because the
            # seat driver skips a fenced channel and that wake could then
            # never settle; the record, not the fence, is the evidence.
            busy = merger_drain_blocker(
                self._database, project_key, old, own_fence=fence
            )
            if busy is not None:
                self._release(episode)
                return busy
        if target is None:
            target, wait = await self._create(merger, episode)
            if wait is not None:
                return wait
            assert target is not None
        if "start" not in journal:
            payload: dict[str, Any] = {
                "old": old.as_dict(),
                "target": target,
                "mode": mode,
            }
            pending = unresolved_start(self._database, project_key)
            if mode == "adopt" and pending is not None and not pending["thread_id"]:
                # The one Reviewer task found by name is the task the
                # operator named for this id-less record (its wait's
                # clearing): the install resolves exactly that record.
                payload["record_id"] = pending["record_id"]
            journal_switch_step(self._database, episode, "start", payload)
        if merger._reserved_for_retirement_or_reconcile(
            self._database, project_key, target
        ):
            return self._released_wait(
                episode,
                StepAnswer.wait(
                    "switch_target_reserved",
                    f"Codex task {target!r} is reserved by an open sol-task "
                    "retirement or reconciliation; it is not installed",
                    "finish that operation (`hermes-orchestrator "
                    f"sol-task-reconcile --project {project_key}`); the daemon "
                    f"retries every tick, or {REVERT_CLEARING}",
                ),
            )
        try:
            merger.complete_replacement(
                project_key,
                expected_thread_id=old.seat_id,
                expected_generation=old.generation,
                new_thread_id=target,
            )
        except StaleChannelError:
            return self._moved(episode)
        except MergerThreadUncertain as error:
            return StepAnswer.wait(
                "switch_install_refused", str(error), REVERT_CLEARING
            )
        return StepAnswer.ok()

    async def move(self, episode: Episode) -> StepAnswer:
        from hermes_orchestrator.codex_merger import (
            MergerModelMismatch,
            MergerThreadUncertain,
            StaleChannelError,
        )
        from hermes_orchestrator.codex_rpc import CodexRequestFailed

        merger = self._channels(episode.project_key)
        if merger is None:
            return self._unavailable(episode)
        project_key, old, new = episode.project_key, episode.old, episode.new
        channel = merger.read_channel(project_key)
        if (
            new is None
            or channel is None
            or (channel.thread_id, channel.generation) != (new.seat_id, new.generation)
        ):
            return StepAnswer.wait(
                "channel_not_moved",
                f"reviewer channel does not name the started Codex task "
                f"{None if new is None else new.as_dict()}",
                "none needed: the next tick re-observes the lane",
            )
        if channel.state != "ready" or channel.configured_at is None:
            try:
                await merger.configure_adopted_thread(
                    project_key,
                    expected_thread_id=new.seat_id,
                    recover_uncertain=channel.state == "uncertain",
                )
            except (
                MergerThreadUncertain,
                MergerModelMismatch,
                StaleChannelError,
                CodexRequestFailed,
            ) as error:
                return StepAnswer.wait(
                    "switch_configure_failed",
                    f"{type(error).__name__}: {error}",
                    "none needed for a transient App Server failure (the "
                    "daemon retries every tick and recovers an `uncertain` "
                    "channel at this exact task); a task on the wrong model "
                    f"needs the task fixed in Codex, or {REVERT_CLEARING}",
                )
            channel = merger.read_channel(project_key)
            if channel is None or channel.thread_id != new.seat_id:
                return self._moved(episode)
        owned = (switch_journal(self._database, episode).get("start") or {}).get(
            "record_id"
        )
        with self._database.transaction() as connection:
            # The one Reviewer task is installed, named and pinned: the
            # ``thread/start`` records that belong to it are resolved --
            # one naming its id, the id-less one this episode adopted it
            # for (journaled ``start.record_id``), or this episode's own
            # id-less start. Every other record stays, never forgotten.
            for record in unresolved_starts(connection, project_key):
                if not (
                    record["thread_id"] == new.seat_id
                    or record["record_id"] == owned
                    or (
                        record["thread_id"] is None
                        and record["episode_id"] == episode.episode_id
                    )
                ):
                    continue
                _record_event_in(
                    self._database,
                    connection,
                    project_key,
                    record,
                    "resolved",
                    {"by": "installed", "installed": new.seat_id},
                    actor="merger_switch",
                    now=self._now(),
                )
        teams = self._teams()
        if teams is not None:
            previous = (old.seat_id, old.generation)
            try:
                with self._database.transaction() as connection:
                    live = teams.live_team(project_key)
                    member = (
                        None
                        if live is None or live.sol_thread_id is None
                        else (str(live.sol_thread_id), int(live.sol_generation))
                    )
                    teams.replace_reviewer_member(
                        connection,
                        project_key,
                        thread_id=new.seat_id,
                        generation=new.generation,
                        runtime=str(episode.desired.get("runtime")),
                        model=str(channel.model),
                        provider=str(channel.provider),
                        expected_previous=previous if member == previous else None,
                    )
            except ValueError as error:
                refusal = getattr(error, "refusal", None)
                if refusal is None:
                    raise
                return StepAnswer.wait(
                    f"team_{refusal}",
                    str(error),
                    "`hermes-orchestrator roles status --project "
                    f"{project_key}` names the pair's state; or {REVERT_CLEARING}",
                )
        return StepAnswer.ok()

    def retire(self, episode: Episode) -> StepAnswer:
        from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
        from hermes_orchestrator.work_claims import WorkerBindings

        old = episode.old
        events = EventStore(self._database)
        if old.session_id is not None:
            surfaces = CmuxSurfaceBindings(
                database=self._database, events=events, now=self._now
            )
            for row in self._database.execute(
                "SELECT binding_id FROM cmux_surface_bindings WHERE cell_id = ? "
                "AND session_id = ? AND state = 'active' ORDER BY binding_id",
                (old.seat_id, old.session_id),
            ).fetchall():
                surfaces.mark_residual(
                    str(row["binding_id"]), reason=_SWITCH_RETIRE_REASON
                )
            with self._database.transaction() as connection:
                WorkerBindings(self._database, events=events, now=self._now).retire_in(
                    connection,
                    cell_id=old.seat_id,
                    expected_session_id=old.session_id,
                    reason=_SWITCH_RETIRE_REASON,
                )
            still = self._database.execute(
                "SELECT 1 FROM worker_bindings WHERE cell_id = ? AND session_id = ? "
                "AND state = 'active'",
                (old.seat_id, old.session_id),
            ).fetchone()
            if still is not None:
                return StepAnswer.wait(
                    "old_seat_still_bound",
                    f"seat session {old.session_id!r} is still registered",
                    "none needed: the daemon retries every tick",
                )
        return StepAnswer.ok()

    def release(self, episode: Episode) -> None:
        """The episode is being superseded: undo this switch's fence if
        the install never happened (the old seat serves again). Always:
        the ``thread/start`` record, not the fence, carries the evidence
        of a possibly-created task (:func:`release_merger_fence`)."""

        self._release(episode)


# --- engine -----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReconcileOutcome:
    project_key: str
    lane_role: str
    #: idle | started | step | waiting | completed | superseded | conflict
    #: | error
    action: str
    step: str | None = None
    reason: str | None = None
    detail: str = ""
    episode_id: str | None = None


class RoleDriftReconciler:
    """One step per drifted lane per :meth:`tick`."""

    def __init__(
        self,
        database: Database,
        topology: Any,
        ports: SwitchPorts,
        *,
        project_keys: Sequence[str],
        now: Callable[[], datetime] | None = None,
        actor: str = "role_drift_reconcile",
    ) -> None:
        self._database = database
        self._topology = topology
        self._ports = ports
        self._project_keys = tuple(project_keys)
        self._now = now or (lambda: datetime.now(UTC))
        self._events = EventStore(database)
        self._actor = actor

    async def tick(self) -> tuple[ReconcileOutcome, ...]:
        from hermes_orchestrator.role_reconcile import reconcile_roles

        view = reconcile_roles(
            self._database,
            self._topology,
            project_keys=self._project_keys,
            now=self._now(),
            annotate=False,
        )
        outcomes: list[ReconcileOutcome] = []
        visited: set[tuple[str, str]] = set()
        for row in view.roles:
            if row.kind not in ("implementer", "merger") or row.project_key is None:
                continue
            if row.project_key not in self._project_keys:
                continue
            visited.add((row.project_key, row.lane_role))
            outcomes.append(
                await self._guarded(row.project_key, row.lane_role, self.step(row))
            )
        # A lane the view no longer reports (missing and not required, or
        # no longer assigned) can still hold an open episode: it is
        # stepped too, so every episode ends completed or superseded.
        for project_key in self._project_keys:
            for lane_role in open_episode_lanes(self._database, project_key):
                if (project_key, lane_role) in visited:
                    continue
                outcomes.append(
                    await self._guarded(
                        project_key,
                        lane_role,
                        self._unreported(project_key, lane_role),
                    )
                )
        return tuple(outcomes)

    @staticmethod
    async def _guarded(
        project_key: str, lane_role: str, step: Awaitable[ReconcileOutcome]
    ) -> ReconcileOutcome:
        try:
            return await step
        except Exception as error:  # one lane never blocks the others
            return ReconcileOutcome(
                project_key,
                lane_role,
                "error",
                detail=f"{type(error).__name__}: {error}",
            )

    async def _unreported(self, project_key: str, lane_role: str) -> ReconcileOutcome:
        """An open episode on a lane with no view row: it cannot be
        stepped (there is no desired row to adopt against), so it is
        superseded with a typed reason naming what is live."""

        agg = aggregate_id(project_key, lane_role)
        events = EventStore.for_aggregate(self._database, AGGREGATE_TYPE, agg)
        episode, _ = fold(events)
        assert episode is not None and episode.state == "open"
        current = observe_seat(self._database, project_key, episode.kind)
        reason = "lane_seat_gone" if current is None else "lane_not_reported"
        detail = (
            "the lane holds no seat and the role view no longer reports it"
            if current is None
            else f"the role view no longer reports this lane (it holds "
            f"{current.as_dict()})"
        )
        return self._supersede(
            agg, EventStore.revision(events), episode, reason, detail
        )

    async def step(self, row: Any) -> ReconcileOutcome:
        project_key, lane_role, kind = str(row.project_key), row.lane_role, row.kind
        agg = aggregate_id(project_key, lane_role)
        events = EventStore.for_aggregate(self._database, AGGREGATE_TYPE, agg)
        revision = EventStore.revision(events)
        episode, ordinal = fold(events)
        digest = desired_digest(row.desired)
        current = observe_seat(self._database, project_key, kind)

        if episode is None or episode.state != "open":
            return self._maybe_start(row, agg, revision, ordinal, digest, current)

        # Supersession is checked first and is the whole tick.
        superseded = self._supersede_reason(episode, digest, current)
        if superseded is not None:
            return self._supersede(agg, revision, episode, *superseded)

        switch = self._ports.switch_for(episode.route)
        step = episode.next_step
        if step == "drain":
            blocker = switch.drain_blocker(episode)
            if blocker is not None:
                return self._wait(agg, revision, episode, step, blocker)
            return self._complete_step(agg, revision, episode, step, {})
        if step == "start":
            if (
                episode.start_requested
                and current is not None
                and current != episode.old
            ):
                # A successor holds the lane (``_supersede_reason`` proved
                # it): the start is done, no owner call.
                return self._complete_step(
                    agg, revision, episode, step, {"new": current.as_dict()}
                )
            # The ONE drain re-proof, immediately before EVERY owner call:
            # a wake delivered to (or a child launched under) the old
            # seat while an earlier attempt waited must never be cut by a
            # retry. Waiting is safe: each owner reuses its own launched-
            # but-uninstalled seat on the next attempt.
            blocker = switch.drain_blocker(episode)
            if blocker is not None:
                return self._wait(agg, revision, episode, step, blocker)
            if not episode.start_requested:
                record = self._commit(
                    agg,
                    revision,
                    START_REQUESTED,
                    episode,
                    {},
                    key=f"{episode.episode_id}:start_requested",
                )
                if record is None:
                    return self._conflict(episode)
                revision = record.sequence
                episode.start_requested = True
            answer = await switch.start(episode)
            observed = observe_seat(self._database, project_key, kind)
            if (
                answer.done
                and observed is not None
                and is_successor(kind, episode.old, observed)
            ):
                return self._complete_step(
                    agg, revision, episode, step, {"new": observed.as_dict()}
                )
            if answer.done:
                answer = StepAnswer.wait(
                    "new_seat_not_observed",
                    "the owner reported done but the lane still holds the old seat",
                    "none needed: the daemon re-observes every tick",
                )
            return self._wait(agg, revision, episode, step, answer)
        if step in ("move", "retire"):
            answer = switch.move(episode) if step == "move" else switch.retire(episode)
            if inspect.isawaitable(answer):
                answer = await answer
            if answer.done:
                return self._complete_step(
                    agg, revision, episode, step, {"detail": answer.detail}
                )
            return self._wait(agg, revision, episode, step, answer)
        # adopt
        if row.status == "adopted" and current == episode.new:
            return self._commit_outcome(
                agg,
                revision,
                EPISODE_COMPLETED,
                episode,
                {"new": None if episode.new is None else episode.new.as_dict()},
                key=f"{episode.episode_id}:completed",
                action="completed",
                step=ADOPT,
            )
        return self._wait(
            agg,
            revision,
            episode,
            ADOPT,
            StepAnswer.wait(
                "new_seat_not_adopted",
                f"{row.status}: {row.reason}",
                "run the command the reason names (`hermes-orchestrator roles "
                f"status --project {project_key}` shows the lane's reason, "
                "which ends with it); "
                + (
                    "if the new seat itself runs the wrong identity, rotate "
                    "it through its owner (`hermes-orchestrator "
                    f"request-rotation --cell {current.seat_id} --kind "
                    f"session --session {current.session_id}`, then "
                    f"`hermes-orchestrator rotate-lead --cell {current.seat_id}` "
                    "once its handoff is submitted); "
                    if kind == "implementer" and current is not None
                    else "a gone or stale seat is recovered with "
                    f"`hermes-orchestrator start-lane --project {project_key} "
                    "--lane review`; "
                )
                + f"or {REVERT_CLEARING}",
            ),
        )

    # -- decisions --------------------------------------------------------

    def _maybe_start(
        self,
        row: Any,
        agg: str,
        revision: int,
        ordinal: int,
        digest: str,
        current: SeatIdentity | None,
    ) -> ReconcileOutcome:
        project_key, lane_role = str(row.project_key), row.lane_role
        idle = ReconcileOutcome(project_key, lane_role, "idle")
        if row.status != "drift":
            return idle
        clauses = [part.strip() for part in str(row.reason).split(";")]
        if not any(part.startswith(_SWITCH_CLAUSES) for part in clauses):
            return idle
        if current is None:
            return idle
        role = "implementer" if row.kind == "implementer" else "reviewer"
        rollout = current_worker_rollout(self._database, project_key, role)
        if rollout is not None and rollout.state == "pending":
            # An operator profile rollout owns this worker; never fight it.
            return ReconcileOutcome(
                project_key, lane_role, "idle", reason="profile_rollout_pending"
            )
        route = route_for(row.kind, row.desired, row.observed)
        episode_id = hashlib.sha256(
            json.dumps(
                [project_key, lane_role, digest, current.as_dict(), ordinal + 1],
                sort_keys=True,
            ).encode()
        ).hexdigest()[:32]
        episode = Episode(
            episode_id=episode_id,
            project_key=project_key,
            lane_role=lane_role,
            kind=row.kind,
            route=route,
            desired_digest=digest,
            desired=dict(row.desired),
            old=current,
        )
        return self._commit_outcome(
            agg,
            revision,
            EPISODE_STARTED,
            episode,
            {
                "project_key": project_key,
                "lane_role": lane_role,
                "kind": row.kind,
                "role": row.role,
                "route": route,
                "desired_digest": digest,
                "desired": dict(row.desired),
                "old": current.as_dict(),
                "observed": row.observed,
                "drift_reason": row.reason,
                "ordinal": ordinal + 1,
            },
            key=f"{episode_id}:started",
            action="started",
        )

    def _supersede_reason(
        self, episode: Episode, digest: str, current: SeatIdentity | None
    ) -> tuple[str, str] | None:
        if episode.desired_digest != digest:
            return (
                "desired_changed",
                f"desired digest {episode.desired_digest[:12]} -> {digest[:12]}",
            )
        if not episode.start_requested:
            if current != episode.old:
                return (
                    "old_seat_changed",
                    f"lane moved off {episode.old.as_dict()} before the start",
                )
            return None
        if current is None:
            return (
                "lane_seat_gone",
                "the lane holds no seat after the start was requested "
                f"(old {episode.old.as_dict()}"
                + ("" if episode.new is None else f", started {episode.new.as_dict()}")
                + ")",
            )
        if (
            episode.route == ROUTE_REVIEWER_CODEX
            and episode.new is None
            and current != episode.old
            and self._is_seat(episode.project_key, current)
        ):
            # A seat successor (``reviewer-seat rotate`` moves the channel
            # from ANY state) is never a Codex switch's result: nothing on
            # the Codex side is ever pointed at it.
            return (
                "seat_changed_not_codex",
                f"lane holds managed seat {current.as_dict()}, not a Codex "
                f"task started over {episode.old.as_dict()}",
            )
        if (
            episode.new is None
            and current != episode.old
            and not is_successor(episode.kind, episode.old, current)
        ):
            return (
                "seat_changed_not_successor",
                f"lane holds {current.as_dict()}, which is not a successor of "
                f"{episode.old.as_dict()} (no higher generation)",
            )
        if episode.new is not None and current != episode.new:
            return (
                "seat_changed_after_start",
                f"lane holds {current.as_dict()}, not the started "
                f"{episode.new.as_dict()}",
            )
        return None

    def _is_seat(self, project_key: str, current: SeatIdentity) -> bool:
        from hermes_orchestrator.codex_merger import is_seat_runtime_identity

        return current.seat_id == reviewer_seat_cell_id(
            project_key
        ) or is_seat_runtime_identity(self._database, current.seat_id)

    # -- writes -----------------------------------------------------------

    def _supersede(
        self, agg: str, revision: int, episode: Episode, reason: str, detail: str
    ) -> ReconcileOutcome:
        # A route that fenced shared state (the Codex switch fences the
        # reviewer channel) undoes its OWN fence first -- a compare-and-set
        # on that exact fence, so it is a no-op once the install moved the
        # channel -- and before the superseded event, so a crash between
        # the two leaves nothing fenced behind a closed episode.
        release = getattr(self._ports.switch_for(episode.route), "release", None)
        if release is not None:
            release(episode)
        return self._commit_outcome(
            agg,
            revision,
            EPISODE_SUPERSEDED,
            episode,
            {"reason": reason, "detail": detail},
            key=f"{episode.episode_id}:superseded",
            action="superseded",
            reason=reason,
            detail=detail,
        )

    def _commit(
        self,
        agg: str,
        expected: int,
        event_type: str,
        episode: Episode,
        payload: dict[str, Any],
        *,
        key: str,
    ) -> EventRecord | None:
        """ONE compare-and-set append; ``None`` (zero writes) when the
        aggregate moved or this exact event already exists."""

        body = {"episode_id": episode.episode_id, **payload}
        try:
            with self._database.transaction() as connection:
                EventStore.require_revision(connection, AGGREGATE_TYPE, agg, expected)
                return self._events.append(
                    connection,
                    EventInput(
                        event_type=event_type,
                        aggregate_type=AGGREGATE_TYPE,
                        aggregate_id=agg,
                        payload=body,
                        correlation_id=episode.episode_id,
                        actor=self._actor,
                        event_id=str(uuid.uuid5(_ID_NAMESPACE, key)),
                        occurred_at=self._now().isoformat(),
                    ),
                )
        except (AggregateRevisionConflict, sqlite3.IntegrityError):
            return None

    def _commit_outcome(
        self,
        agg: str,
        expected: int,
        event_type: str,
        episode: Episode,
        payload: dict[str, Any],
        *,
        key: str,
        action: str,
        step: str | None = None,
        reason: str | None = None,
        detail: str = "",
    ) -> ReconcileOutcome:
        if self._commit(agg, expected, event_type, episode, payload, key=key) is None:
            return self._conflict(episode)
        return ReconcileOutcome(
            episode.project_key,
            episode.lane_role,
            action,
            step=step,
            reason=reason,
            detail=detail,
            episode_id=episode.episode_id,
        )

    def _complete_step(
        self,
        agg: str,
        expected: int,
        episode: Episode,
        step: str,
        payload: dict[str, Any],
    ) -> ReconcileOutcome:
        return self._commit_outcome(
            agg,
            expected,
            STEP_COMPLETED,
            episode,
            {"step": step, **payload},
            key=f"{episode.episode_id}:{step}",
            action="step",
            step=step,
        )

    def _wait(
        self,
        agg: str,
        expected: int,
        episode: Episode,
        step: str,
        answer: StepAnswer,
    ) -> ReconcileOutcome:
        wait = Wait(step, answer.reason, answer.detail, answer.clearing)
        outcome = ReconcileOutcome(
            episode.project_key,
            episode.lane_role,
            "waiting",
            step=step,
            reason=answer.reason,
            detail=answer.detail,
            episode_id=episode.episode_id,
        )
        if episode.wait == wait:
            return outcome  # an identical wait is already the newest record
        if (
            self._commit(
                agg,
                expected,
                WAITING,
                episode,
                wait.as_dict(),
                key=f"{episode.episode_id}:wait:{expected}",
            )
            is None
        ):
            return self._conflict(episode)
        return outcome

    @staticmethod
    def _conflict(episode: Episode) -> ReconcileOutcome:
        return ReconcileOutcome(
            episode.project_key,
            episode.lane_role,
            "conflict",
            episode_id=episode.episode_id,
        )
