"""Desired-vs-observed role reconciliation (INFRA-254).

The declarative role topology (templates + assignments, defined in the
sibling ``role_topology`` module -- deliberately NOT imported here, see
below) is the DESIRED state: which roles Hermes wants running, and what
runtime/model/provider/role-package identity each one should carry.
Durable bindings, leases, and receipts recorded in the state database are
the OBSERVED state: what is actually running right now, or what most
recently ran.

Reconciliation never rewrites either side. It only walks the exact chain
of durable evidence a role's identity rests on --

    project_cells (active cell)
      -> worker_bindings (active worker generation)
        -> cmux_surface_bindings (active visible lead panel)
          -> seat_package_bindings + role_package_snapshots (bound identity)

for an implementer/harness role, the equivalent (channel, then package)
chain for a merger role (plus, for a seat-routed project, the seat view
of ``_review_seat_view`` -- INFRA-397 slice B), and the equivalent
(surface, then package) chain
for the single global orchestrator role -- and reports exactly where that
chain is intact, broken, stale, or unverifiable. A configured role with
no live or recoverable visible panel is reported explicitly (``missing``,
reason ``"no visible panel"``) rather than silently omitted.

This module intentionally does NOT import ``role_topology`` (implemented
in a parallel packet). Instead it defines the minimal structural
``Protocol``s it needs from a desired topology below, so it can be
developed and tested against plain dataclasses that satisfy the same
shape, and will accept the real module's objects unmodified once it
lands (structural typing, no import coupling).

Never reads secrets: only ids, states, hashes, and the runtime/model/
provider identity fields a role package snapshot's ``binding`` carries.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol

from hermes_orchestrator.db import Database
from hermes_orchestrator.instance_profiles import (
    PROFILE_ROLES,
    DesiredProfile,
    RevisionCheck,
    adoption_mismatches,
    resolve_desired,
)
from hermes_orchestrator.role_bindings import RoleBindingsConfig

# --- Desired-topology structural contract (do NOT import role_topology) --


class DesiredAssignment(Protocol):
    project_key: str | None
    role: str
    kind: str  # orchestrator | implementer | harness | merger
    required: bool
    # INFRA-393 "Coordinator on the claude-code runtime": ``True`` for
    # every non-orchestrator assignment and for an orchestrator
    # assignment that never declared ``managed: false`` -- see
    # ``role_topology.RoleAssignment.managed``.
    managed: bool
    lane_role: str  # development | harness | merger | orchestrator


class DesiredTemplateLike(Protocol):
    name: str
    kind: str
    runtime: str
    model: str
    provider: str | None
    role_package: str
    visible_panel: bool
    max_children: int | None
    wake_route: str


class DesiredTopologyLike(Protocol):
    templates: Mapping[str, DesiredTemplateLike]
    assignments: Sequence[DesiredAssignment]


# --- Public observed/drift model -----------------------------------------

_ROLE_STATUS = Literal[
    "adopted", "missing", "stale", "drift", "unconfigured", "unproven",
    "unmanaged",
]


@dataclass(frozen=True, slots=True)
class ObservedRole:
    """One durable role identity as currently recorded in the database."""

    kind: str
    project_key: str | None
    lane_role: str
    cell_or_seat_id: str | None
    session_id: str | None
    generation: int | None
    profile_alias: str | None
    runtime: str | None
    model: str | None
    provider: str | None
    package_id: str | None
    content_hash: str | None
    visible_surface: bool
    surface_state: str | None
    live: bool
    #: INFRA-513: the instance profile revision the observed generation's
    #: launch package names (``binding.profile_revision``), ``None`` when
    #: it was launched without one.
    profile_revision: str | None = None


@dataclass(frozen=True, slots=True)
class RoleDrift:
    """One desired-vs-observed comparison for a single role slot."""

    project_key: str | None
    lane_role: str
    role: str
    kind: str
    status: _ROLE_STATUS
    reason: str
    desired: dict[str, object]
    observed: dict[str, object] | None
    # INFRA-397 slice B: the review-lane seat view -- present ONLY on
    # the merger row of a project whose ready reviewer channel names a
    # ``reviewer-seat:*`` cell (see ``_review_seat_view``). ``None`` for
    # every other row, and then absent from ``as_dict`` altogether, so a
    # Codex/hermes-routed project's row is byte-identical to before.
    seat: dict[str, object] | None = None
    # INFRA-579 S10: the lane's OPEN role-drift reconcile episode
    # (``role_drift_reconcile.reconciling_status``) -- its next step,
    # route, exact old/new seat and typed wait. ``None`` (and absent from
    # ``as_dict``) while no episode is open.
    reconciling: dict[str, object] | None = None


@dataclass(frozen=True, slots=True)
class ReconciliationView:
    """The full desired-vs-observed snapshot for a reconciliation run."""

    as_of: str
    roles: tuple[RoleDrift, ...]
    adopted: int
    missing: int
    stale: int
    drift: int
    unconfigured: int
    unproven: int
    # INFRA-393 "Coordinator on the claude-code runtime": count of
    # ``managed: false`` orchestrator assignments -- see
    # ``role_topology.RoleAssignment.managed``.
    unmanaged: int = 0

    def as_dict(self) -> dict[str, object]:
        return {
            "as_of": self.as_of,
            "roles": [
                {
                    "project_key": role.project_key,
                    "lane_role": role.lane_role,
                    "role": role.role,
                    "kind": role.kind,
                    "status": role.status,
                    "reason": role.reason,
                    "desired": role.desired,
                    "observed": role.observed,
                    **({"seat": role.seat} if role.seat is not None else {}),
                    **(
                        {"reconciling": role.reconciling}
                        if role.reconciling is not None
                        else {}
                    ),
                }
                for role in self.roles
            ],
            "adopted": self.adopted,
            "missing": self.missing,
            "stale": self.stale,
            "drift": self.drift,
            "unconfigured": self.unconfigured,
            "unproven": self.unproven,
            "unmanaged": self.unmanaged,
        }


# --- Internal evidence-chain walk -----------------------------------------

# Stage vocabulary, one per point the evidence chain can stop at:
#   no_cell          -- (lane only) no active project_cells row
#   binding_missing  -- active cell, no worker_bindings row at all
#   binding_stale    -- active cell, only a retired worker_bindings row
#   surface_missing  -- active binding/channel, no surface row at all
#   surface_stale    -- active binding/channel, only a non-active surface
#   channel_missing  -- (merger only) no reviewer_channels row, or one not
#                       in state 'ready'
#   seat_unproven    -- fully live, but no seat_package_bindings row
#   ready            -- fully live with a bound, resolvable identity
_Stage = Literal[
    "no_cell",
    "binding_missing",
    "binding_stale",
    "surface_missing",
    "surface_stale",
    "channel_missing",
    "seat_unproven",
    "ready",
]

_LIVE_STAGES = frozenset({"seat_unproven", "ready"})


@dataclass(frozen=True, slots=True)
class _Chain:
    """The evidence gathered walking one role's durable identity chain."""

    kind: str
    project_key: str | None
    lane_role: str
    stage: _Stage
    evidence: bool
    cell_or_seat_id: str | None = None
    session_id: str | None = None
    generation: int | None = None
    profile_alias: str | None = None
    runtime: str | None = None
    model: str | None = None
    provider: str | None = None
    package_id: str | None = None
    content_hash: str | None = None
    visible_surface: bool = False
    surface_state: str | None = None
    # INFRA-395 (critique I5): the launch pins a claude-code
    # Coordinator generation froze in its package (``None``/``False``
    # for every package that carries neither -- every hermes one).
    launch_profile: str | None = None
    launch_unattended: bool = False
    profile_revision: str | None = None
    # INFRA-579 S11: a ``channel_missing`` merger channel's named clear
    # when it is stranded (see :func:`_stranded_channel_clearing`).
    channel_clearing: str | None = None


def _fetch_package(
    database: Database, *, seat_id: str, generation: int
) -> dict[str, object] | None:
    row = database.execute(
        "SELECT seat_package_bindings.content_hash AS content_hash, "
        "role_package_snapshots.package_id AS package_id, "
        "role_package_snapshots.canonical_json AS canonical_json "
        "FROM seat_package_bindings "
        "JOIN role_package_snapshots "
        "ON role_package_snapshots.content_hash = seat_package_bindings.content_hash "
        "WHERE seat_package_bindings.seat_id = ? "
        "AND seat_package_bindings.generation = ?",
        (seat_id, generation),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(str(row["canonical_json"]))
    except ValueError:
        payload = {}
    binding_payload = payload.get("binding") if isinstance(payload, dict) else None
    binding_payload = binding_payload if isinstance(binding_payload, dict) else {}
    provider_raw = binding_payload.get("provider")
    return {
        "content_hash": str(row["content_hash"]),
        "package_id": str(row["package_id"]),
        "runtime": binding_payload.get("runtime"),
        "model": binding_payload.get("model"),
        "provider": str(provider_raw) if provider_raw else None,
        "launch_profile": (
            str(binding_payload["profile"])
            if binding_payload.get("profile")
            else None
        ),
        "launch_unattended": binding_payload.get("unattended") is True,
        "profile_revision": (
            str(binding_payload["profile_revision"])
            if binding_payload.get("profile_revision")
            else None
        ),
    }


def _lookup_provider_session(database: Database, generation: int) -> str | None:
    """Best-effort session-id enrichment from an optional receipt event.

    ``provider_session.acknowledged`` events are entirely optional --
    absent in most databases -- so this never affects live/stage
    determination, only fills in ``session_id`` when the orchestrator's
    own surface-binding row did not carry one.
    """

    rows = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'provider_session.acknowledged' "
        "ORDER BY sequence DESC LIMIT 200"
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(str(row["payload_json"]))
        except ValueError:
            continue
        if not isinstance(payload, dict):
            continue
        if payload.get("role") != "orchestrator":
            continue
        if payload.get("generation") != generation:
            continue
        session_ref = payload.get("session_ref")
        if session_ref:
            return str(session_ref)
    return None


def lead_surface_binding(
    database: Database, *, cell_id: str, lane_role: str
) -> sqlite3.Row | None:
    """The lead surface binding this cell's identity actually rests on:
    the ``active`` one, or -- when none is active -- the NEWEST of any
    state, whatever session it names. ``None`` only when the cell has
    never had a lead surface at all.

    The ONE place that rule is written. :func:`_walk_lane` below reports
    a non-active answer as ``surface_stale``, and
    ``lead_binding_heal.lost_lead_bindings`` heals exactly the same row.
    INFRA-421 correction a3492c1f (packet 2): the heal shipped with its
    own narrower rule -- the newest binding had to be ``lost``/``stale``
    AND to name the cell's own session -- so the live incident, a
    newest ``closed`` binding naming a session that is gone, was
    invisible to the heal while this chain reported it stale. Two
    detectors that disagree is one too many."""

    return database.execute(
        "SELECT binding_id, project_key, cell_id, lane_role, generation, "
        "state, session_id, profile_alias, updated_at "
        "FROM cmux_surface_bindings WHERE role = 'lead' AND cell_id = ? "
        "AND lane_role = ? "
        "ORDER BY (state = 'active') DESC, generation DESC LIMIT 1",
        (cell_id, lane_role),
    ).fetchone()


def _walk_lane(
    database: Database,
    project_key: str,
    lane_role: str,
    *,
    cell_states: tuple[str, ...] = ("active",),
) -> _Chain:
    """Walk the implementer/harness chain: cell -> binding -> surface -> package.

    ``cell_states``: the cell states that hold the lane. Every observer
    walks ``active`` cells only; the INFRA-515 profile driver
    (``instance_profiles.live_worker``) also walks a ``handoff_required``
    cell, whose incumbent still runs while its checkpoint is pending."""

    kind = "implementer" if lane_role == "development" else "harness"
    placeholders = ",".join("?" for _ in cell_states)
    cell = database.execute(
        "SELECT cell_id FROM project_cells "
        f"WHERE project_key = ? AND lane_role = ? AND state IN ({placeholders})",
        # At most one row: the unique index one_active_cell_per_project_lane
        # (migration 0054) covers every state a caller walks.
        (project_key, lane_role, *cell_states),
    ).fetchone()
    if cell is None:
        any_cell = database.execute(
            "SELECT 1 FROM project_cells WHERE project_key = ? AND lane_role = ? "
            "LIMIT 1",
            (project_key, lane_role),
        ).fetchone()
        return _Chain(
            kind=kind,
            project_key=project_key,
            lane_role=lane_role,
            stage="no_cell",
            evidence=any_cell is not None,
        )
    cell_id = str(cell["cell_id"])

    binding = database.execute(
        "SELECT generation, session_id, profile_alias FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active'",
        (cell_id,),
    ).fetchone()
    if binding is None:
        retired = database.execute(
            "SELECT generation, session_id, profile_alias FROM worker_bindings "
            "WHERE cell_id = ? ORDER BY generation DESC LIMIT 1",
            (cell_id,),
        ).fetchone()
        if retired is None:
            return _Chain(
                kind=kind,
                project_key=project_key,
                lane_role=lane_role,
                stage="binding_missing",
                evidence=True,
                cell_or_seat_id=cell_id,
            )
        return _Chain(
            kind=kind,
            project_key=project_key,
            lane_role=lane_role,
            stage="binding_stale",
            evidence=True,
            cell_or_seat_id=cell_id,
            generation=int(retired["generation"]),
            session_id=str(retired["session_id"]),
            profile_alias=str(retired["profile_alias"]),
            surface_state="retired",
        )

    generation = int(binding["generation"])
    session_id = str(binding["session_id"])
    profile_alias = str(binding["profile_alias"])

    surface = lead_surface_binding(database, cell_id=cell_id, lane_role=lane_role)
    if surface is None:
        return _Chain(
            kind=kind,
            project_key=project_key,
            lane_role=lane_role,
            stage="surface_missing",
            evidence=True,
            cell_or_seat_id=cell_id,
            generation=generation,
            session_id=session_id,
            profile_alias=profile_alias,
        )
    if str(surface["state"]) != "active":
        return _Chain(
            kind=kind,
            project_key=project_key,
            lane_role=lane_role,
            stage="surface_stale",
            evidence=True,
            cell_or_seat_id=cell_id,
            generation=int(surface["generation"]),
            session_id=session_id,
            profile_alias=profile_alias,
            surface_state=str(surface["state"]),
        )

    package = _fetch_package(database, seat_id=cell_id, generation=generation)
    if package is None:
        return _Chain(
            kind=kind,
            project_key=project_key,
            lane_role=lane_role,
            stage="seat_unproven",
            evidence=True,
            cell_or_seat_id=cell_id,
            generation=generation,
            session_id=session_id,
            profile_alias=profile_alias,
            visible_surface=True,
            surface_state="active",
        )
    return _Chain(
        kind=kind,
        project_key=project_key,
        lane_role=lane_role,
        stage="ready",
        evidence=True,
        cell_or_seat_id=cell_id,
        generation=generation,
        session_id=session_id,
        profile_alias=profile_alias,
        visible_surface=True,
        surface_state="active",
        runtime=package["runtime"],  # type: ignore[arg-type]
        model=package["model"],  # type: ignore[arg-type]
        provider=package["provider"],  # type: ignore[arg-type]
        package_id=package["package_id"],  # type: ignore[arg-type]
        content_hash=package["content_hash"],  # type: ignore[arg-type]
        profile_revision=package["profile_revision"],  # type: ignore[arg-type]
    )


def _stranded_channel_clearing(
    database: Database, project_key: str, state: str, prior_thread_id: Any
) -> str | None:
    """INFRA-579 S11: a reviewer channel left ``configuring`` on a Codex
    task installed over the project's Reviewer seat (its
    ``prior_thread_id``) with no open merger switch episode to finish it
    -- the switch was reverted after its install. Nothing ticks it
    again; ``reviewer-seat rotate`` moves the channel (and the pair)
    back onto the seat. ``None`` for any other channel. A pure read."""

    from hermes_orchestrator.reviewer_seats import reviewer_seat_cell_id
    from hermes_orchestrator.role_drift_reconcile import reconciling_status

    seat = reviewer_seat_cell_id(project_key)
    if state != "configuring" or prior_thread_id != seat:
        return None
    if reconciling_status(database, project_key, "merger") is not None:
        return None
    binding = database.execute(
        "SELECT session_id, generation FROM worker_bindings "
        "WHERE cell_id = ? AND state = 'active' ORDER BY generation DESC",
        (seat,),
    ).fetchone()
    session, generation = (
        ("<session>", "<generation>")
        if binding is None
        else (binding["session_id"], binding["generation"])
    )
    return (
        "the channel is configuring a Codex task installed over the "
        "Reviewer seat by a merger switch that was reverted, and nothing "
        "finishes it; clear with `hermes-orchestrator reviewer-seat rotate "
        f"--project {project_key} --session {session} "
        f"--expected-generation {generation}`"
    )


def _fenced_channel_clearing(
    project_key: str, state: str, replacement_reason: Any
) -> str | None:
    """INFRA-579 S11: a reviewer channel a merger runtime switch holds
    fenced (``replacing`` under ``merger_switch:<episode>``). The switch
    clears its own fence, and the daemon releases it for a project not
    opted into the reconciler; ``roles switch-clear --release-fence``
    releases one nothing clears. ``None`` for any other channel."""

    from hermes_orchestrator.role_drift_reconcile import (
        FENCE_PREFIX,
        fence_clear_command,
    )

    if state != "replacing" or not str(replacement_reason or "").startswith(
        FENCE_PREFIX
    ):
        return None
    return (
        f"the channel is fenced by a merger runtime switch ({replacement_reason}); "
        "the switch's next daemon step clears it, or "
        f"{fence_clear_command(project_key)} releases it (the old seat serves "
        "again)"
    )


def _walk_merger(database: Database, project_key: str) -> _Chain:
    """Walk the merger chain: reviewer channel -> package."""

    row = database.execute(
        "SELECT thread_id, generation, state, prior_thread_id, replacement_reason "
        "FROM reviewer_channels WHERE project_key = ?",
        (project_key,),
    ).fetchone()
    if row is None:
        return _Chain(
            kind="merger",
            project_key=project_key,
            lane_role="merger",
            stage="channel_missing",
            evidence=False,
        )
    thread_id = str(row["thread_id"])
    generation = int(row["generation"])
    state = str(row["state"])
    if state != "ready":
        return _Chain(
            kind="merger",
            project_key=project_key,
            lane_role="merger",
            stage="channel_missing",
            evidence=True,
            cell_or_seat_id=thread_id,
            generation=generation,
            surface_state=state,
            channel_clearing=_stranded_channel_clearing(
                database, project_key, state, row["prior_thread_id"]
            )
            or _fenced_channel_clearing(
                project_key, state, row["replacement_reason"]
            ),
        )

    package = _fetch_package(database, seat_id=thread_id, generation=generation)
    if package is None:
        return _Chain(
            kind="merger",
            project_key=project_key,
            lane_role="merger",
            stage="seat_unproven",
            evidence=True,
            cell_or_seat_id=thread_id,
            generation=generation,
            visible_surface=True,
            surface_state=state,
        )
    return _Chain(
        kind="merger",
        project_key=project_key,
        lane_role="merger",
        stage="ready",
        evidence=True,
        cell_or_seat_id=thread_id,
        generation=generation,
        visible_surface=True,
        surface_state=state,
        runtime=package["runtime"],  # type: ignore[arg-type]
        model=package["model"],  # type: ignore[arg-type]
        provider=package["provider"],  # type: ignore[arg-type]
        package_id=package["package_id"],  # type: ignore[arg-type]
        content_hash=package["content_hash"],  # type: ignore[arg-type]
        profile_revision=package["profile_revision"],  # type: ignore[arg-type]
    )


# --- INFRA-397 slice B: the review-lane seat view ---------------------------

#: How long review work OFFERED to a seat may go unfetched, with no
#: packet fetch at all from the bound session, before the seat view
#: reads ``stale``. A constant, not a setting: ``stale`` is a prompt to
#: look, never a verdict.
SEAT_STALE_AFTER = timedelta(minutes=30)

#: The runtime a reviewer SEAT is always bound under -- the value
#: ``duo_check.SEAT_ROUTED_RUNTIME`` passes to the same reader. It
#: only labels the returned ``SeatRef``; this view reads no field of
#: it that depends on the runtime.
_SEAT_ROUTED_RUNTIME = "claude-code"

#: Wake states in which a wake dispatched to the seat still waits on it
#: (the ``waiting_*`` display fields).
_SEAT_WAITING_STATES = ("pending", "claimed", "delivered", "stalled")

#: The states in which a wake can still hold a LIVE OFFER on the seat --
#: a ``seat_packets`` row under its dispatch receipt that is still
#: ``published``, i.e. out and not yet fetched. Membership alone decides
#: nothing (INFRA-397 correction, packet 1): the offer itself does, and
#: is looked up per wake through ``seat_packet_wakes.unfetched_packets``.
#:
#: ``delivered`` is excluded because the seat driver dispatches one wake
#: at a time and a review fetches its packet once, at the start, so a
#: ``delivered`` wake IS the review in progress. ``stalled`` is excluded
#: because every writer of that state (``merger_turns.
#: _mark_wake_stalled`` and ``_retain_start_failure``, and
#: ``completed_turn_stall``) moves the row
#: from ``delivered``/``admitted``: a stalled wake's packet was FETCHED,
#: so it is never "offered and not fetched" -- it is decided on its own
#: stall age instead (:data:`_SEAT_STALLED_STATE`).
_SEAT_UNFETCHED_STATES = ("pending", "claimed")

#: The one waiting state that is decided on the AGE OF THE STATE rather
#: than on a live offer: a turn that ended with no verdict. The row's
#: ``updated_at`` is when it stalled, and
#: ``wake-deliver-administrative --requeue-stalled`` -- the command this
#: view prints for it -- writes exactly that column, so running the
#: printed command clears the status it was printed for.
_SEAT_STALLED_STATE = "stalled"

#: How long a wake has waited in the shape it is in NOW. ``updated_at``
#: is written by every state change (the requeue included);
#: ``dispatched_at`` is written only when a dispatch records a receipt
#: under a NEW dispatch key and is deliberately left in place by every
#: requeue path, so the later of the two -- never ``dispatched_at``
#: alone, and never ``COALESCE(dispatched_at, updated_at)``, which
#: prefers the superseded receipt -- is the row's own last movement.
#: ``updated_at`` is ``NOT NULL`` (migration 0004), so the ``IFNULL``
#: guard is only for the receipt column and this never yields ``NULL``.
_SEAT_WAITING_SINCE = "MAX(IFNULL(dispatched_at, ''), updated_at)"


def _parse_stamp(value: object) -> datetime | None:
    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return stamp if stamp.tzinfo is not None else stamp.replace(tzinfo=UTC)


def _age_seconds(now: datetime, stamp: datetime | None) -> int | None:
    return None if stamp is None else max(0, int((now - stamp).total_seconds()))


def _review_seat_view(
    database: Database, chain: _Chain, now: datetime
) -> dict[str, object] | None:
    """The seat behind a seat-routed project's ready reviewer channel.

    ``None`` unless the channel is ``ready`` and names the project's
    ``reviewer-seat:*`` cell -- a Codex thread has no seat to describe.

    A pure read over rows the lane, the channel store and the DELIVERER
    already read, through their own readers -- never a second copy of
    any of them (INFRA-397 correction, packet 2):

    * which seat the cell is occupied by, and whether it is the exact
      one this channel generation was bound to, come from
      ``claude_merger_delivery.active_seat_ref`` and
      ``seat_not_ready_reason`` -- the pair
      ``ClaudeMergerDelivery._seat_refusal`` classifies a delivery with
      and ``duo_check.probe_merger_seat`` already reports. So this view
      says ``seat_unbound``/``seat_generation_stale`` in the deliverer's
      own words, and cannot disagree with the refusal it predicts;
    * the remedy for either state is ``seat_remedies.
      seat_not_bound_remedy``, the one text ``duo-check`` prints;
    * whether a wake's packet is still OUT AND UNFETCHED comes from
      ``seat_packet_wakes.unfetched_packets``, which already reads
      exactly "still ``published``" per packet;
    * ``review_seat_lane.managed_seat_session`` (the
      ``managed_launches`` proof INFRA-396 keys on) and
      ``reviewer_channel_store.admitted_unsettled_event_ids``.

    It never probes a process, so it never says "alive" or "dead".
    ``stale`` means one of exactly two durable things, each older than
    :data:`SEAT_STALE_AFTER` and each with no packet fetch from the
    bound session in that time:

    * a LIVE OFFER the seat never took -- a ``pending`` or ``claimed``
      wake whose dispatch receipt names a ``seat_packets`` row that is
      still ``published``, aged from THAT PACKET's ``created_at``; or
    * a ``stalled`` wake -- a turn that ended with no verdict -- aged
      from the row's own ``updated_at``.

    Neither is ever aged from ``dispatched_at``. A dispatch receipt
    outlives every requeue (``AdministrativeWakeDeliveries.
    requeue_stalled``, ``merger_turns._requeue_stalled_wake`` and
    ``codex_merger._requeue_expired_claims`` all write state and
    ``updated_at`` only), and ``record_wake_dispatch`` REUSES the stored
    ``dispatched_at`` when a redispatch carries the same dispatch key --
    so a receipt's age is the age of a possibly superseded offer, and
    deciding on it printed a clearing command that could not clear the
    status it was printed for (INFRA-397 correction, packet 1).

    A review in progress (``delivered``) is shown in ``waiting_*`` and
    never decides anything, so a seat that died MID-REVIEW reads
    ``adopted``.

    The sign of life is the newest ``seat_packets.received_at`` of the
    bound SESSION: the one row the seat's own process writes by itself
    (its ``packet-fetch``), keyed by the exact session id -- every other
    candidate (``wake_admission.*``, ``submitted_verdicts``) is written
    by the daemon or keyed by thread and channel generation, which a
    replacement session shares.
    """

    from hermes_orchestrator.reviewer_seats import reviewer_seat_cell_id

    project_key = chain.project_key
    if (
        project_key is None
        or chain.stage not in _LIVE_STAGES
        or chain.generation is None
        or chain.cell_or_seat_id != reviewer_seat_cell_id(project_key)
    ):
        return None
    # Imported only for a seat-routed project: these modules pull in the
    # Codex merger and the cmux stack, which no other reader here needs.
    from hermes_orchestrator.claude_merger_delivery import (
        active_seat_ref,
        seat_not_ready_reason,
    )
    from hermes_orchestrator.claude_seat_adapter import PACKET_ID_LENGTH
    from hermes_orchestrator.review_seat_lane import managed_seat_session
    from hermes_orchestrator.reviewer_channel_store import (
        admitted_unsettled_event_ids,
    )
    from hermes_orchestrator.seat_packet_wakes import unfetched_packets
    from hermes_orchestrator.seat_remedies import (
        CLI_PREFIX,
        rotate_command,
        seat_not_bound_remedy,
        start_lane_command,
    )

    cell_id = chain.cell_or_seat_id
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    view: dict[str, object] = {
        "status": "adopted",
        "detail": "the reviewer channel names the bound seat",
        "clearing_command": None,
        # Set when the command is only safe AFTER a human-checkable step,
        # so an agent reading the command field alone is never walked into
        # launching a second Reviewer beside a live hand-launched one.
        "clearing_precondition": None,
        "cell_id": cell_id,
        "session_id": None,
        "worker_generation": None,
        "profile_alias": None,
        "managed": False,
        "channel_generation": chain.generation,
        "seat_matches_channel": False,
        "last_sign_of_life_at": None,
        "last_sign_of_life_age_seconds": None,
        "waiting_event_id": None,
        "waiting_state": None,
        "waiting_age_seconds": None,
        # The wake the ``stale`` decision is made on and the age it
        # compares against SEAT_STALE_AFTER -- a live offer's PACKET age
        # or a stalled wake's stall age, never a dispatch receipt's.
        # Separate fields because the decided wake is routinely NOT the
        # displayed one, and conflating the two ages is the defect this
        # correction closes.
        "decided_event_id": None,
        "decided_age_seconds": None,
        "admitted_unsettled_event_ids": admitted_unsettled_event_ids(
            database, project_key
        ),
    }
    start_lane = start_lane_command(project_key, prefix=CLI_PREFIX)
    # ``start-lane`` leaves a live MANAGED seat alone. Its process probe
    # cannot see a hand-launched session, so beside a live one it would
    # launch a second Reviewer and rotate the channel away mid-review:
    # every word printed for a seat with no managed launch says so. The
    # alternatives are not restated here: each branch appends
    # ``seat_not_bound_remedy``, the text ``duo-check`` prints, whose
    # commands are the ones that succeed in that exact state.
    launch_warning = (
        f"confirm it is gone or stop it first -- `{start_lane}` LAUNCHES a "
        "managed Reviewer and opts the project into managed recovery"
    )
    hand_launched = f"; hand-launched seat (managed=false): {launch_warning}"
    confirm_gone = (
        "confirm no hand-launched Reviewer is still running for this project "
        "(stop it first)"
    )
    # The deliverer's own pair: which seat occupies the cell, and whether
    # it is the exact one this channel generation was bound to. Not a
    # fourth copy of either (INFRA-397 correction, packet 2).
    seat_ref = active_seat_ref(
        database, project_key, thread_id=cell_id, runtime=_SEAT_ROUTED_RUNTIME
    )
    not_ready = seat_not_ready_reason(
        database,
        project_key,
        thread_id=cell_id,
        generation=chain.generation,
        seat_ref=seat_ref,
    )
    if not_ready == "seat_unbound":
        view.update(
            status="seat_unbound",
            detail=(
                f"no active Reviewer seat is bound to the ready channel "
                f"(seat cell {cell_id!r}); "
                + seat_not_bound_remedy(project_key, prefix=CLI_PREFIX)
                + f"; if a hand-launched Reviewer may still be running, "
                f"{launch_warning}"
            ),
            clearing_command=start_lane,
            clearing_precondition=confirm_gone,
        )
        return view
    assert seat_ref is not None
    session_id = seat_ref.session_id
    worker_generation = seat_ref.generation
    managed = managed_seat_session(database, cell_id) == session_id
    # One extra DISPLAY column for the seat the shared reader already
    # named -- not a second answer to "which seat is active".
    alias = database.execute(
        "SELECT profile_alias FROM worker_bindings WHERE cell_id = ? "
        "AND session_id = ? AND state = 'active'",
        (cell_id, session_id),
    ).fetchone()
    view.update(
        session_id=session_id,
        worker_generation=worker_generation,
        profile_alias=None if alias is None else str(alias["profile_alias"]),
        managed=managed,
        seat_matches_channel=not_ready is None,
    )
    if not_ready is not None:
        view.update(
            status=not_ready,
            detail=(
                f"the active Reviewer seat is not the one channel generation "
                f"{chain.generation} was bound to (worker generation "
                f"{worker_generation}, session {session_id}); "
                + seat_not_bound_remedy(
                    project_key,
                    session_id=session_id,
                    generation=worker_generation,
                    prefix=CLI_PREFIX,
                )
                + ("" if managed else hand_launched)
            ),
            clearing_command=rotate_command(
                project_key, session_id, worker_generation, prefix=CLI_PREFIX
            ),
        )
        return view

    fetched = database.execute(
        "SELECT MAX(received_at) AS received_at FROM seat_packets "
        "WHERE seat_id = ? AND session_id = ? AND received_at IS NOT NULL",
        (cell_id, session_id),
    ).fetchone()
    sign = _parse_stamp(fetched["received_at"])
    view.update(
        last_sign_of_life_at=None if sign is None else sign.isoformat(),
        last_sign_of_life_age_seconds=_age_seconds(now, sign),
    )
    placeholders = ", ".join("?" for _ in _SEAT_WAITING_STATES)
    rows = database.execute(
        "SELECT event_id, candidate_sha, state, dispatch_key, "
        f"{_SEAT_WAITING_SINCE} AS since FROM wake_deliveries "
        f"WHERE project_key = ? AND state IN ({placeholders}) "
        "AND (dispatch_thread_id = ? OR thread_id = ?) "
        "ORDER BY since ASC, rowid ASC",
        (project_key, *_SEAT_WAITING_STATES, cell_id, cell_id),
    ).fetchall()
    if not rows:
        return view
    view.update(
        waiting_event_id=str(rows[0]["event_id"]),
        waiting_state=str(rows[0]["state"]),
        waiting_age_seconds=_age_seconds(now, _parse_stamp(rows[0]["since"])),
    )
    # The live OFFERS on this seat: the packets that are still
    # ``published`` -- out and not fetched -- addressed to the bound
    # session, keyed by packet id. ``unfetched_packets`` is the reader
    # ``wake-deliver-administrative --list-pending`` already answers
    # "offered and not fetched" with, and its ``age_seconds`` is the
    # packet's own ``created_at`` age.
    offers = {
        str(packet["packet_id"]): packet
        for packet in unfetched_packets(database, project_key, now=now)
        if str(packet["seat_id"]) == cell_id
        and str(packet["session_id"]) == session_id
    }

    def _offer(row: Any) -> dict[str, Any] | None:
        """The live offer this wake's dispatch receipt names, if any.

        A seat packet's id IS the first 32 characters of the dispatch
        key both it and the receipt were written under
        (``ClaudeCodeSeatAdapter.deliver``), so the receipt's own key is
        the join -- a receipt whose packet was fetched, superseded or
        never written matches nothing and offers nothing.
        """

        key = row["dispatch_key"]
        if key is None or str(row["state"]) not in _SEAT_UNFETCHED_STATES:
            return None
        return offers.get(str(key)[:PACKET_ID_LENGTH])

    # Display is the oldest waiting wake; the decision is made on the
    # oldest one that is durably stuck ON THIS SEAT -- a live offer it
    # never took, or a turn that ended with no verdict.
    decided: tuple[Any, int | None, dict[str, Any] | None] | None = None
    for row in rows:
        offer = _offer(row)
        if offer is not None:
            decided = (row, offer["age_seconds"], offer)
            break
        if str(row["state"]) == _SEAT_STALLED_STATE:
            decided = (row, _age_seconds(now, _parse_stamp(row["since"])), None)
            break
    if decided is None:
        return view
    waiting, age, offer = decided
    view.update(decided_event_id=str(waiting["event_id"]), decided_age_seconds=age)
    if age is None or age <= SEAT_STALE_AFTER.total_seconds():
        return view
    if sign is not None and now - sign <= SEAT_STALE_AFTER:
        return view
    minutes = int(SEAT_STALE_AFTER.total_seconds() // 60)
    if offer is None:
        # A stalled wake: its packet was fetched and its turn ended with
        # no verdict. ``--requeue-stalled`` writes the very column this
        # age is read from, so running the printed command clears it.
        command = (
            f"{CLI_PREFIX}wake-deliver-administrative --project "
            f"{project_key} --event {waiting['event_id']} --candidate "
            f"{waiting['candidate_sha']} --requeue-stalled "
            '--reason "<why>"'
        )
        advice = ""
        detail = (
            f"wake {waiting['event_id']} has been stalled for over {minutes} "
            f"minutes -- its turn ended with no verdict -- with no packet "
            f"fetch from session {session_id} in that time (no process was "
            "probed)"
        )
    else:
        command = start_lane
        advice = "; if start-lane reports seat_alive, nothing needs clearing"
        detail = (
            f"wake {waiting['event_id']} ({waiting['state']}) was offered to "
            f"session {session_id} as packet {offer['packet_id']} over "
            f"{minutes} minutes ago and is still unfetched, with no packet "
            "fetch from that session in that time (no process was probed)"
        )
    view.update(
        status="stale",
        detail=detail + (advice if managed else hand_launched),
        clearing_command=command,
        clearing_precondition=(
            confirm_gone if (not managed and command == start_lane) else None
        ),
    )
    return view


def _walk_orchestrator(database: Database) -> _Chain:
    """Walk the single global orchestrator chain: surface -> package."""

    surface = database.execute(
        "SELECT generation, session_id, profile_alias FROM cmux_surface_bindings "
        "WHERE role = 'orchestrator' AND state = 'active'"
    ).fetchone()
    if surface is None:
        stale = database.execute(
            "SELECT generation, session_id, profile_alias, state "
            "FROM cmux_surface_bindings WHERE role = 'orchestrator' "
            "ORDER BY generation DESC LIMIT 1"
        ).fetchone()
        if stale is None:
            return _Chain(
                kind="orchestrator",
                project_key=None,
                lane_role="orchestrator",
                stage="surface_missing",
                evidence=False,
            )
        stale_session = stale["session_id"]
        return _Chain(
            kind="orchestrator",
            project_key=None,
            lane_role="orchestrator",
            stage="surface_stale",
            evidence=True,
            generation=int(stale["generation"]),
            session_id=str(stale_session) if stale_session is not None else None,
            profile_alias=(
                str(stale["profile_alias"])
                if stale["profile_alias"] is not None
                else None
            ),
            surface_state=str(stale["state"]),
        )

    generation = int(surface["generation"])
    raw_session_id = surface["session_id"]
    session_id = str(raw_session_id) if raw_session_id is not None else None
    raw_profile_alias = surface["profile_alias"]
    profile_alias = str(raw_profile_alias) if raw_profile_alias is not None else None
    if session_id is None:
        session_id = _lookup_provider_session(database, generation)

    package = _fetch_package(database, seat_id="orchestrator", generation=generation)
    if package is None:
        return _Chain(
            kind="orchestrator",
            project_key=None,
            lane_role="orchestrator",
            stage="seat_unproven",
            evidence=True,
            generation=generation,
            session_id=session_id,
            profile_alias=profile_alias,
            visible_surface=True,
            surface_state="active",
        )
    return _Chain(
        kind="orchestrator",
        project_key=None,
        lane_role="orchestrator",
        stage="ready",
        evidence=True,
        generation=generation,
        session_id=session_id,
        profile_alias=profile_alias,
        visible_surface=True,
        surface_state="active",
        runtime=package["runtime"],  # type: ignore[arg-type]
        model=package["model"],  # type: ignore[arg-type]
        provider=package["provider"],  # type: ignore[arg-type]
        package_id=package["package_id"],  # type: ignore[arg-type]
        content_hash=package["content_hash"],  # type: ignore[arg-type]
        profile_revision=package["profile_revision"],  # type: ignore[arg-type]
        launch_profile=package["launch_profile"],  # type: ignore[arg-type]
        launch_unattended=bool(package["launch_unattended"]),
    )


def _chain_to_observed(chain: _Chain) -> ObservedRole:
    return ObservedRole(
        kind=chain.kind,
        project_key=chain.project_key,
        lane_role=chain.lane_role,
        cell_or_seat_id=chain.cell_or_seat_id,
        session_id=chain.session_id,
        generation=chain.generation,
        profile_alias=chain.profile_alias,
        runtime=chain.runtime,
        model=chain.model,
        provider=chain.provider,
        package_id=chain.package_id,
        content_hash=chain.content_hash,
        visible_surface=chain.visible_surface,
        surface_state=chain.surface_state,
        live=chain.stage in _LIVE_STAGES,
        profile_revision=chain.profile_revision,
    )


def _observed_dict_from_chain(chain: _Chain) -> dict[str, object] | None:
    if chain.cell_or_seat_id is None and chain.generation is None:
        return None
    return {
        "cell_or_seat_id": chain.cell_or_seat_id,
        "session_id": chain.session_id,
        "generation": chain.generation,
        "profile_alias": chain.profile_alias,
        "runtime": chain.runtime,
        "model": chain.model,
        "provider": chain.provider,
        "package_id": chain.package_id,
        "content_hash": chain.content_hash,
        "visible_surface": chain.visible_surface,
        "surface_state": chain.surface_state,
    }


def _observed_dict_from_role(role: ObservedRole) -> dict[str, object]:
    return {
        "cell_or_seat_id": role.cell_or_seat_id,
        "session_id": role.session_id,
        "generation": role.generation,
        "profile_alias": role.profile_alias,
        "runtime": role.runtime,
        "model": role.model,
        "provider": role.provider,
        "package_id": role.package_id,
        "content_hash": role.content_hash,
        "visible_surface": role.visible_surface,
        "surface_state": role.surface_state,
    }


def _compare_identity(
    template: DesiredTemplateLike,
    desired: DesiredProfile | None,
    *,
    package_id: str | None,
    runtime: str | None,
    model: str | None,
    provider: str | None,
    profile_revision: str | None,
) -> list[str]:
    mismatches: list[str] = []
    if template.role_package != package_id:
        mismatches.append(
            f"role_package: desired {template.role_package} observed {package_id}"
        )
    if template.runtime != runtime:
        mismatches.append(f"runtime: desired {template.runtime} observed {runtime}")
    # INFRA-513: model AND profile revision, decided by the one adoption
    # predicate the profile rollout page uses too.
    mismatches.extend(
        adoption_mismatches(
            desired_model=_desired_model(template, desired),
            desired_revision=None if desired is None else desired.revision_id,
            model=model,
            profile_revision=profile_revision,
        )
    )
    if template.provider != provider:
        mismatches.append(
            f"provider: desired {template.provider} observed {provider}"
        )
    return mismatches


def _compare_launch_pins(
    template: DesiredTemplateLike, chain: _Chain
) -> list[str]:
    """INFRA-395 (critique I5): the orchestrator's ``profile`` and
    ``unattended`` are part of the binding identity. A claude-code
    Coordinator generation freezes both into its package
    (``seat_packages.orchestrator_launch_pins``); the desired side is
    normalized exactly the same way -- a template on any other runtime
    pins nothing, whatever it happens to declare -- so a hermes
    Coordinator never reports a pin drift."""

    claude = template.runtime == "claude-code"
    desired_profile = getattr(template, "profile", None) if claude else None
    desired_unattended = (
        bool(getattr(template, "unattended", False)) if claude else False
    )
    mismatches: list[str] = []
    if desired_profile != chain.launch_profile:
        mismatches.append(
            f"profile: desired {desired_profile} observed {chain.launch_profile}"
        )
    if desired_unattended != chain.launch_unattended:
        mismatches.append(
            f"unattended: desired {desired_unattended} observed "
            f"{chain.launch_unattended}"
        )
    return mismatches


def _resolve_status(
    chain: _Chain,
    template: DesiredTemplateLike,
    desired: DesiredProfile | None = None,
) -> tuple[_ROLE_STATUS, str, dict[str, object] | None]:
    observed_dict = _observed_dict_from_chain(chain)
    if chain.stage == "no_cell":
        return "missing", "no active cell", observed_dict
    if chain.stage == "binding_missing":
        return "missing", "cell without active worker binding", observed_dict
    if chain.stage == "binding_stale":
        return (
            "stale",
            f"worker binding generation {chain.generation} retired",
            observed_dict,
        )
    if chain.stage == "surface_missing":
        reason = "no visible panel" if template.visible_panel else (
            "no visible surface binding"
        )
        return "missing", reason, observed_dict
    if chain.stage == "surface_stale":
        return (
            "stale",
            f"surface binding generation {chain.generation} is {chain.surface_state}",
            observed_dict,
        )
    if chain.stage == "channel_missing":
        reason = "no ready merger channel"
        if chain.channel_clearing is not None:
            reason = f"{reason}: {chain.channel_clearing}"
        return "missing", reason, observed_dict
    if chain.stage == "seat_unproven":
        return (
            "unproven",
            f"no seat package binding for generation {chain.generation}",
            observed_dict,
        )
    # chain.stage == "ready"
    mismatches = _compare_identity(
        template,
        desired,
        package_id=chain.package_id,
        runtime=chain.runtime,
        model=chain.model,
        provider=chain.provider,
        profile_revision=chain.profile_revision,
    )
    if chain.kind == "orchestrator":
        mismatches.extend(_compare_launch_pins(template, chain))
    if mismatches:
        # INFRA-393 "Coordinator on the claude-code runtime": for the
        # single global orchestrator role, this exact comparison --
        # the active generation's frozen identity (runtime/model/
        # provider/role_package, read from ``seat_package_bindings`` +
        # ``role_package_snapshots`` via ``_walk_orchestrator``) versus
        # what the current topology resolves for it -- IS the
        # ``binding_drift`` deliverable: an operator who edits
        # ``config/roles.yaml`` to change the orchestrator's runtime/
        # model/provider (e.g. hermes -> claude-code) sees it here
        # immediately, before ever running ``orchestrator-workspace
        # adopt-binding``. Prefixed so it reads as a distinct,
        # searchable condition rather than an ordinary implementer/
        # merger drift.
        reason = "; ".join(mismatches)
        if chain.kind == "orchestrator":
            reason = f"binding_drift: {reason}"
        return "drift", reason, observed_dict
    return "adopted", "identity matches", observed_dict


#: The project-cell lifecycle states that count as live here. Mirrors
#: ``dashboard_sources._ACTIVE_CELL_STATES`` (itself mirroring
#: ``cells._ACTIVE_CELL_STATES``) verbatim, restated rather than
#: imported, which is this codebase's standing practice for that
#: vocabulary -- and it must stay identical to the dashboard's, because
#: the staleness clause below is the dashboard's clause.
_ACTIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")


def _blocked_channels(
    database: Database, project_keys: Sequence[str]
) -> dict[str, str]:
    """Every live, still-current ``channel.blocked`` receipt, by the
    session it is addressed to (INFRA-430 correction ec769a6c).

    The refusal a lead's own sidecar meets -- it presents a retired
    seat's identity and the hub refuses it every minute -- is durable
    only as this control operation. Nothing in the desired-versus-
    observed chain above can see it: the cell is active, the worker
    binding is active, and the surface row is whatever it is, so a
    channel-less lead reads as ``adopted``/``stale`` with no hint that
    it cannot be reached at all. Acceptance 2 of INFRA-430 requires the
    refusal to show on ``roles status``, so the reason carries one extra
    clause whenever a PUBLISHED (still unacknowledged) receipt names
    this role's session.

    Still a pure read: only ``published`` rows, keyed by the exact
    ``session_id`` the hub filed them under (which, for the incident
    this comes from, is the seat's OWN session -- the hub re-addresses
    the receipt from the hosting lead's binding, and ``_walk_lane``
    takes its session from the same seat's active worker binding).
    ``role_reconcile`` never writes, and an acknowledged receipt is
    deliberately absent: the hub republishes one as soon as the refusal
    recurs.

    Critique 3bc84a5b, F3/F6. ``published`` alone is not enough. A
    ``channel.blocked`` row is only cleared by the SAME session
    registering again (the ``channel.blocked`` UPDATE in
    ``channel_hub``'s registration path) or by a lead
    acknowledgement, so a receipt for a session the cell has since
    rotated away from stays ``published`` forever -- and ``_walk_lane``
    reaches such a session through its ``binding_stale`` branch, which
    reports the RETIRED worker binding's session. ``roles status``
    would then print a BLOCKED clause about an incident that ended with
    the rotation (measured live: 3 of 4 published rows were in that
    shape). The staleness clause is therefore reused VERBATIM from the
    one analogue that already projects a control operation into a
    status view, ``dashboard_sources.ControlAttentionProvider.latest``:
    the receipt counts only while its own session still holds a live
    cell, or while the project has no live cell at all (nothing has
    rotated, so nothing is stale). The scan is scoped to
    ``project_keys`` in the same query, so a reconciliation with no
    assignments reads nothing.
    """

    if not project_keys:
        return {}
    cell_states = ",".join("?" for _ in _ACTIVE_CELL_STATES)
    projects = ",".join("?" for _ in project_keys)
    rows = database.execute(
        "SELECT co.session_id, co.result_json FROM control_operations co "
        "WHERE co.kind = 'channel.blocked' AND co.state = 'published' "
        f"AND co.project_key IN ({projects}) "
        "AND (EXISTS ("
        "SELECT 1 FROM project_cells exact WHERE exact.cell_id = co.cell_id "
        "AND exact.session_id = co.session_id "
        f"AND exact.state IN ({cell_states})"
        ") OR NOT EXISTS ("
        "SELECT 1 FROM project_cells current "
        "WHERE current.project_key = co.project_key "
        f"AND current.state IN ({cell_states})"
        "))",
        (*project_keys, *_ACTIVE_CELL_STATES, *_ACTIVE_CELL_STATES),
    ).fetchall()
    blocked: dict[str, str] = {}
    for row in rows:
        session_id = str(row["session_id"])
        refusal = ""
        try:
            payload = json.loads(str(row["result_json"]))
        except json.JSONDecodeError:
            payload = {}
        if isinstance(payload, dict):
            refusal = str(payload.get("refusal") or "")
            presented = str(payload.get("presented_session") or "")
            if presented:
                refusal = (
                    f"{refusal}; its sidecar presents session {presented}"
                )
        blocked[session_id] = refusal
    return blocked


def _with_blocked_channel(
    reason: str, session_id: str | None, blocked: Mapping[str, str]
) -> str:
    """``reason`` plus the one channel-refusal clause, when there is one."""

    if session_id is None:
        return reason
    refusal = blocked.get(session_id)
    if refusal is None:
        return reason
    note = (
        "control channel BLOCKED (live channel.blocked receipt for session "
        f"{session_id}"
    )
    note = f"{note}: {refusal})" if refusal else f"{note})"
    return f"{reason}; {note}"


def _desired_profile(
    database: Database, roles: RoleBindingsConfig, assignment: DesiredAssignment
) -> DesiredProfile | None:
    """INFRA-513: what a new generation of a profile-resolved role
    (implementer/merger of a project) launches on, through the one
    desired resolution (``instance_profiles.resolve_desired``); ``None``
    for every other role, which no profile revision reaches."""

    if assignment.kind not in PROFILE_ROLES or not assignment.project_key:
        return None
    return resolve_desired(
        database, RevisionCheck(roles), assignment.project_key, assignment.kind
    )


def _desired_model(
    template: DesiredTemplateLike, desired: DesiredProfile | None
) -> str:
    return template.model if desired is None else desired.binding.model


def _desired_dict(
    assignment: DesiredAssignment,
    template: DesiredTemplateLike,
    desired: DesiredProfile | None = None,
) -> dict[str, object]:
    return {
        "role": assignment.role,
        "kind": assignment.kind,
        "lane_role": assignment.lane_role,
        "project_key": assignment.project_key,
        "required": assignment.required,
        "template": template.name,
        "runtime": template.runtime,
        "model": _desired_model(template, desired),
        "provider": template.provider,
        "role_package": template.role_package,
        "visible_panel": template.visible_panel,
        "profile_revision": None if desired is None else desired.revision_id,
    }


_MISSING_STAGES = frozenset(
    {"no_cell", "binding_missing", "surface_missing", "channel_missing"}
)


# --- Public API -------------------------------------------------------


def observe_roles(
    database: Database, project_keys: Sequence[str]
) -> tuple[ObservedRole, ...]:
    """Read every durable role identity with at least some evidence.

    Pure read: never writes, never infers or fabricates a role that has
    no durable trace. A project/lane with zero durable rows produces no
    entry at all; the single global orchestrator role is always checked
    once regardless of ``project_keys``.
    """

    roles: list[ObservedRole] = []
    for project_key in project_keys:
        for lane_role in ("development", "harness"):
            chain = _walk_lane(database, project_key, lane_role)
            if chain.evidence:
                roles.append(_chain_to_observed(chain))
        merger_chain = _walk_merger(database, project_key)
        if merger_chain.evidence:
            roles.append(_chain_to_observed(merger_chain))

    orchestrator_chain = _walk_orchestrator(database)
    if orchestrator_chain.evidence:
        roles.append(_chain_to_observed(orchestrator_chain))

    return tuple(roles)


def reconcile_roles(
    database: Database,
    topology: DesiredTopologyLike,
    *,
    project_keys: Sequence[str],
    now: datetime,
    annotate: bool = True,
) -> ReconciliationView:
    """Compare the desired topology against durable observed state.

    Pure read, deterministic for a given database snapshot and ``now``:
    never mutates the desired topology or any durable row. Every
    desired assignment is resolved to exactly one status; an observed
    live role with no desired assignment is reported ``unconfigured``.

    ``annotate`` (INFRA-579 S10): an implementer/merger row whose lane
    has an open role-drift reconcile episode carries it in
    ``reconciling`` and its reason is led by ``reconciling: <step>``.
    The reconciler itself reads with ``annotate=False``.
    """

    drifts: list[RoleDrift] = []
    desired_keys: set[tuple[str | None, str]] = set()
    blocked = _blocked_channels(database, project_keys)
    # INFRA-513: the topology as the one resolver's configuration, for
    # the desired profile of implementer/merger assignments.
    from hermes_orchestrator.role_topology import to_role_bindings

    roles = to_role_bindings(topology)  # type: ignore[arg-type]

    for assignment in topology.assignments:
        template = topology.templates.get(assignment.role)
        if template is None:
            raise ValueError(
                f"desired topology has no template named {assignment.role!r} "
                f"for assignment (project_key={assignment.project_key!r}, "
                f"lane_role={assignment.lane_role!r})"
            )
        desired_keys.add((assignment.project_key, assignment.lane_role))

        if assignment.kind in ("implementer", "harness"):
            if assignment.project_key is None:
                raise ValueError(
                    f"{assignment.kind} assignment requires a project_key"
                )
            chain = _walk_lane(database, assignment.project_key, assignment.lane_role)
        elif assignment.kind == "merger":
            if assignment.project_key is None:
                raise ValueError("merger assignment requires a project_key")
            chain = _walk_merger(database, assignment.project_key)
        elif assignment.kind == "orchestrator":
            # INFRA-393 "Coordinator on the claude-code runtime": an
            # explicit ``managed: false`` orchestrator assignment is
            # reported ``unmanaged`` outright, with no evidence-chain
            # walk at all -- the daemon composes no
            # ``OrchestratorWorkspaceOwner`` for this role (see
            # ``runtime.open_runtime``), so there is deliberately
            # nothing durable to check it against: an operator-launched
            # Coordinator session (the interim path) runs entirely
            # outside this lifecycle, and a stale hermes pane an
            # operator has not yet closed is neither this role's
            # concern to report as drift/missing nor something this
            # reconciler should ever nudge toward "fixing".
            if not getattr(assignment, "managed", True):
                drifts.append(
                    RoleDrift(
                        project_key=assignment.project_key,
                        lane_role=assignment.lane_role,
                        role=assignment.role,
                        kind=assignment.kind,
                        status="unmanaged",
                        reason=(
                            "orchestrator role is unmanaged "
                            "(managed: false); no OrchestratorWorkspace"
                            "Owner is composed for it"
                        ),
                        desired=_desired_dict(assignment, template),
                        observed=None,
                    )
                )
                continue
            chain = _walk_orchestrator(database)
        else:
            raise ValueError(f"unknown assignment kind {assignment.kind!r}")

        desired = _desired_profile(database, roles, assignment)
        status, reason, observed_dict = _resolve_status(chain, template, desired)
        if status == "missing" and not assignment.required:
            continue
        # INFRA-397 slice B: a seat-routed Reviewer whose identity
        # matches is ``adopted`` only while its seat view agrees. Any
        # other seat word makes the row ``stale`` (an existing status,
        # so every counter still sums), its reason led by that word and
        # ended by the command that clears it.
        seat = (
            _review_seat_view(database, chain, now)
            if assignment.kind == "merger"
            else None
        )
        if seat is not None and status == "adopted" and seat["status"] != "adopted":
            status = "stale"
            precondition = seat.get("clearing_precondition")
            reason = (
                f"{seat['status']}: {seat['detail']}; "
                + (f"FIRST {precondition}, then " if precondition else "")
                + f"clear with `{seat['clearing_command']}`"
            )
        # The channel-refusal clause is appended last, so it annotates
        # whichever reason the row ends up with -- the seat word's
        # included.
        reason = _with_blocked_channel(reason, chain.session_id, blocked)
        reconciling = None
        if annotate and assignment.kind in ("implementer", "merger"):
            from hermes_orchestrator.role_drift_reconcile import reconciling_status

            reconciling = reconciling_status(
                database, str(assignment.project_key), assignment.lane_role
            )
            if reconciling is not None:
                waiting = reconciling.get("waiting")
                lead = f"reconciling: {reconciling['step']}"
                if isinstance(waiting, dict):
                    lead += (
                        f" (waiting {waiting['reason']}: {waiting['detail']}; "
                        f"clear: {waiting['clearing']})"
                    )
                reason = f"{lead}; {reason}"

        drifts.append(
            RoleDrift(
                project_key=assignment.project_key,
                lane_role=assignment.lane_role,
                role=assignment.role,
                kind=assignment.kind,
                status=status,
                reason=reason,
                desired=_desired_dict(assignment, template, desired),
                observed=observed_dict,
                seat=seat,
                reconciling=reconciling,
            )
        )

    for observed in observe_roles(database, project_keys):
        if not observed.live:
            continue
        key = (observed.project_key, observed.lane_role)
        if key in desired_keys:
            continue
        drifts.append(
            RoleDrift(
                project_key=observed.project_key,
                lane_role=observed.lane_role,
                role=observed.kind,
                kind=observed.kind,
                status="unconfigured",
                reason=_with_blocked_channel(
                    (
                        f"{observed.kind} observed for project "
                        f"{observed.project_key!r} lane {observed.lane_role!r} "
                        "but not in desired topology"
                    ),
                    observed.session_id,
                    blocked,
                ),
                desired={},
                observed=_observed_dict_from_role(observed),
            )
        )

    counts = Counter(drift.status for drift in drifts)
    return ReconciliationView(
        as_of=now.isoformat(),
        roles=tuple(drifts),
        adopted=counts.get("adopted", 0),
        missing=counts.get("missing", 0),
        stale=counts.get("stale", 0),
        drift=counts.get("drift", 0),
        unconfigured=counts.get("unconfigured", 0),
        unproven=counts.get("unproven", 0),
        unmanaged=counts.get("unmanaged", 0),
    )
