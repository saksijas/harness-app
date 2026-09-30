"""INFRA-331: decommission an EMPTY project Builder/Merger duo in one
supported, idempotent transition.

A project whose unfinished work graph has been folded into another duo
leaves behind a ready ``project_teams`` generation, one active
zero-work development cell with its worker binding, profile lease,
channel registration and cmux surface, and a ready zero-Candidate
reviewer channel. Nothing today retires that set as a unit:
``ProjectTeamService.retire`` flips the team row on non-empty evidence
strings and touches nothing else; ``builder-seat-retire`` and
``sol-task-retire`` close only DUPLICATE members and refuse the live
ones; the config files can drop the project without any durable row
noticing. This module is the one owner-scoped transition that closes
the gap.

Shape (the same pattern as ``failed_launch_residue`` / ``terminal_
ownership`` / ``assignment_supersede``):

* :func:`decommission_project` runs exactly one ``BEGIN IMMEDIATE``.
  Discovery proves nothing; every predicate is re-proven on the
  transaction's own connection immediately before the writes, so a
  concurrent queue admission, claim, packet, wake, correction, or team
  change -- each a write that must wait for this lock -- either lands
  before the proof (and refuses the decommission) or after the commit
  (and is itself refused by :func:`project_is_decommissioned`).
* It fails closed with :class:`DecommissionRefused` and ZERO writes
  unless: the team is live at exactly ``expected_generation``; the
  project is absent from the desired configuration; the merge/runtime
  checkpoint is a real recorded runtime activation; the cleanup receipt
  is a real worktree cleanup/reclaim journal entry and every lease of
  the project is reclaimed; the fold destination is a different, ready
  team; and the project has no remaining work or output
  (:func:`remaining_work_blockers`).
* Its effects are atomic: the team row is retired, every LIVE cell of
  the project is moved to ``retired`` with its worker binding retired,
  the project's profile leases are released, its live channel
  registrations are closed, its active cmux surface bindings are
  parked ``residual`` (owned, external close pending), the reviewer
  channel is ``retired`` with an ``intended`` Sol task retirement, any
  active handoff permit is revoked and any still-live assignment
  packet on a terminal issue is retired, and one
  ``project_decommissions`` receipt is written. History is preserved:
  failed cells, their pending wakes and maintenance receipts, events,
  candidates, reviews and settlements are never rewritten -- the
  historical failed-launch residue sweep (INFRA-328) is a separate
  command this transition never runs.
* External surfaces and tasks are closed only AFTER that commit, by
  :func:`close_external`, from the durable receipt: each cmux
  workspace close, the Sol task archive, and the channel launch
  cleanup is a replayable step whose outcome (``closed`` /
  ``uncertain``) is recorded; a partial failure leaves the receipt
  ``partial`` and ``project-decommission-recover`` replays it.
* A retry finds the receipt and returns the identical
  ``already_decommissioned`` outcome with no writes.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from hermes_orchestrator.db import Database
from hermes_orchestrator.events import (
    REVIEWER_TASK_EXTERNAL_CLOSE_KIND,  # noqa: F401 -- re-exported, see below
    REVIEWER_TASK_RETIREMENT_AGGREGATE,
    REVIEWER_TASK_RETIREMENT_INTENDED_EVENT,
    SOL_TASK_EXTERNAL_CLOSE_KIND,  # noqa: F401 -- re-exported, see below
    EventInput,
    EventStore,
    is_reviewer_task_external_close_kind,
    minted_reviewer_task_aggregate,
    minted_reviewer_task_event,
    minted_reviewer_task_external_close_kind,
)
from hermes_orchestrator.operator_decisions import GATING_PENDING_DECISION_SQL
from hermes_orchestrator.project_team_names import (
    LIVE_TEAM_STATES,
    TeamColumns,
    is_live_team_state,
)

DECOMMISSION_SCHEMA_VERSION = 1

#: ``project_cells`` states that mean the cell is (or may become) live
#: -- mirrors ``cells._ACTIVE_CELL_STATES`` without importing ``cells``.
LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")
#: The terminal cell state this transition writes. Every consumer
#: enumerates live cells through an IN-list of :data:`LIVE_CELL_STATES`,
#: so a ``retired`` cell is simply not live anywhere.
RETIRED_CELL_STATE = "retired"
#: ``LIVE_TEAM_STATES`` (every stored spelling of a live ``project_teams``
#: state, INFRA-519) is imported from ``project_team_names`` above and
#: re-exported here for its existing importers.
TERMINAL_ISSUE_STATES = ("done", "cancelled")
REVIEW_TERMINAL_STATES = ("merged", "superseded", "qa_rejected", "stale")
PACKET_NONTERMINAL_STATES = ("planned", "reserved", "returned")
#: INFRA-331 (Sol correction): every ``wake_deliveries.state`` value that
#: still holds reviewer work, derived by enumerating each ``UPDATE
#: wake_deliveries SET state = ...`` write site in the codebase --
#: ``codex_merger.py`` writes ``pending`` (queued/reopened, unclaimed),
#: ``claimed`` (delivery claim held, unexpired), ``delivered`` (rendered
#: into the reviewer thread) and ``admitted`` (durably proven to have
#: landed in the preserved turn); ``review_holds.py`` writes
#: ``review_held`` (an approval verdict held pending a prerequisite
#: settlement); ``merger_turns.py`` / ``completed_turn_stall.py`` write
#: ``stalled`` (a completed/interrupted turn with no structured verdict,
#: or an expired delivery claim -- retryable via
#: ``MergerTurnService.retry_stalled_wake``, but the row still owns the
#: candidate identity until redelivered, i.e. the "retryable stalled"
#: case is nonterminal, not resolved). This is exactly the complement of
#: :data:`WAKE_TERMINAL_STATES` below.
WAKE_NONTERMINAL_STATES = (
    "pending",
    "claimed",
    "delivered",
    "admitted",
    "review_held",
    "stalled",
)
#: The three terminal states ``merger_turns._TERMINAL_WAKE_STATES``
#: documents as "the terminal completed/deferred/rejected written when a
#: verdict settles" -- produced by ``CodexMerger.complete_admitted_wake``
#: (``completed``) and ``CodexMerger.release_delivered_wake``
#: (``deferred``/``rejected``). Duplicated here rather than imported so
#: this module never depends on ``merger_turns``.
WAKE_TERMINAL_STATES = ("completed", "deferred", "rejected")
#: Control-operation kinds that are pure bookkeeping (``control_
#: operations.SILENT_MAINTENANCE_CONTROL_KINDS`` plus the channel
#: confirm receipts the hub mints per replay) -- never remaining work.
#: INFRA-437: a silent ``children.refill`` receipt is not remaining work
#: either; a still-running child is caught by the ``lead_children`` check.
MAINTENANCE_CONTROL_KINDS = (
    "children.refill",
    "channel.auto_confirmed",
    "channel.reregistered",
    "channel.replayed",
    "channel.confirm_claimed",
    "channel.approval_required",
    "lane_intent.resolved",
    "daemon.restarted",
    "intake.dedup_repaired",
    "lead.dead_worker_retired",
)
CLEANUP_RECEIPT_EVENT_TYPES = ("worktree.reclaimed", "worktree.cleanup_claimed")

DECOMMISSIONED_EVENT = "project.decommissioned"
CELL_DECOMMISSIONED_EVENT = "project_cell.decommissioned"
PROFILE_LEASE_RELEASED_EVENT = "profile_lease.released"
REVIEWER_RETIRED_EVENT = "reviewer_channel.retired"
EXTERNAL_CLOSED_EVENT = "project_decommission.external_closed"
EXTERNAL_UNCERTAIN_EVENT = "project_decommission.external_uncertain"
DECOMMISSION_REASON = "project_decommissioned"

#: INFRA-520 (INFRA-400 slice 6): the ``ExternalClose.kind`` this module
#: mints for a Sol/reviewer task retirement. The canonical/legacy/minted
#: tables and the ``is_reviewer_task_external_close_kind`` reader helper
#: live in ``events.py`` (see :data:`hermes_orchestrator.events.
#: REVIEWER_TASK_EXTERNAL_CLOSE_KIND`) -- a sibling table next to the
#: ``sol_task``/``sol_task_reconcile`` event and aggregate types, since
#: this is the same kind of durable, role-named rename, just not an
#: ``events`` table column. Re-exported under their existing names here
#: since ``project_teams.py`` and ``codex_merger.py`` already import
#: ``SOL_TASK_EXTERNAL_CLOSE_KIND`` from this module for their
#: pre-close fence consult (:func:`refuse_if_external_close_pending`),
#: for which either spelling is equivalent -- :func:`external_fence_target`
#: maps both to the same resource. Both names are imported, not
#: redefined, above.

#: The ``external_effects.adapter`` every in-flight external close records
#: itself under. A ``pending`` row here is the RESOURCE-scoped fence that
#: every supported ownership writer (cmux binding insert/rebind, Sol
#: thread binding/adoption, lead-session cell creation and channel
#: registration) consults inside its own write transaction, so no new
#: owner can commit onto a workspace, thread, or session whose destructive
#: close is still executing (Sol correction 34d01be0 packet 1).
EXTERNAL_FENCE_ADAPTER = "project_decommission"
#: Journal detail when a replay's claim on a step was taken over (its
#: owner process proven dead) before its own awaited effect returned: the
#: late outcome is discarded, never recorded.
EXTERNAL_CLAIM_LOST_DETAIL = "claim_lost"
#: Journal detail when a dead owner's effect could not be reconciled by a
#: positive probe: the step stays uncertain and fenced, and NOTHING is
#: re-executed (Sol correction 34d01be0 packet 2: elapsed time is never
#: authority to repeat a destructive call).
EXTERNAL_OUTCOME_UNKNOWN_DETAIL = "outcome_unknown"


class DecommissionRefused(Exception):
    """Refused with ZERO durable writes. ``reason_code`` is one of:
    ``NOT_LIVE``, ``GENERATION_MISMATCH``, ``CONFIG_PRESENT``,
    ``EVIDENCE_REQUIRED``, ``CHECKPOINT_UNPROVEN``, ``CLEANUP_UNPROVEN``,
    ``FOLD_UNPROVEN``, ``REMAINING_WORK``, ``CAS_DRIFT``."""

    def __init__(
        self,
        reason_code: str,
        detail: str,
        *,
        blockers: tuple[DecommissionBlocker, ...] = (),
    ) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail
        self.blockers = blockers


@dataclass(frozen=True, slots=True)
class DecommissionEvidence:
    """The four proofs the operator must supply; each is re-proven
    against durable state, never trusted as text."""

    merge_checkpoint_sha: str
    cleanup_receipt: str
    fold_destination: str
    fold_reference: str

    def as_dict(self) -> dict[str, object]:
        return {
            "merge_checkpoint_sha": self.merge_checkpoint_sha,
            "cleanup_receipt": self.cleanup_receipt,
            "fold_destination": self.fold_destination,
            "fold_reference": self.fold_reference,
        }


@dataclass(frozen=True, slots=True)
class DecommissionBlocker:
    kind: str
    identity: str
    detail: str

    def as_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "identity": self.identity, "detail": self.detail}


@dataclass(frozen=True, slots=True)
class ExternalClose:
    """One replayable post-commit close: ``cmux_surface`` (identity =
    binding id, ref = workspace uuid), ``sol_task`` (identity =
    retirement id, ref = thread id), ``channel_launch`` (identity = ref
    = session id).

    ``claim_token``/``claimed_at``/``pid``/``effect_id`` are the
    concurrent-recovery claim: a non-empty ``claim_token`` marks the step
    in flight under the :func:`close_external` replay running in process
    ``pid``, which also holds the ``external_effects`` fence row
    ``effect_id``. A second replay leaves such a step alone while that
    process is alive or cannot be proven dead; only a proven-dead owner
    plus a positive outcome probe lets a replay settle or take over the
    step. The claim is cleared once the step is ``closed``. Older
    receipts never carried these fields; :meth:`from_dict` defaults them
    to empty (unclaimed)."""

    kind: Literal["cmux_surface", "sol_task", "reviewer_task", "channel_launch"]
    identity: str
    ref: str
    state: Literal["pending", "closed", "uncertain"] = "pending"
    detail: str = ""
    claim_token: str = ""
    claimed_at: str = ""
    #: The process that owns the in-flight claim, and the ``external_
    #: effects`` fence row it holds. A claim is released only when this
    #: process is proven dead (never by its age) and the effect's real
    #: outcome has been positively reconciled.
    pid: int = 0
    effect_id: str = ""

    @property
    def fence_target(self) -> str:
        return external_fence_target(self.kind, self.ref)

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "identity": self.identity,
            "ref": self.ref,
            "state": self.state,
            "detail": self.detail,
            "claim_token": self.claim_token,
            "claimed_at": self.claimed_at,
            "pid": self.pid,
            "effect_id": self.effect_id,
        }

    @staticmethod
    def from_dict(payload: Mapping[str, object]) -> ExternalClose:
        return ExternalClose(
            kind=str(payload["kind"]),  # type: ignore[arg-type]
            identity=str(payload["identity"]),
            ref=str(payload["ref"]),
            state=str(payload.get("state", "pending")),  # type: ignore[arg-type]
            detail=str(payload.get("detail", "")),
            claim_token=str(payload.get("claim_token", "")),
            claimed_at=str(payload.get("claimed_at", "")),
            pid=int(payload.get("pid", 0) or 0),
            effect_id=str(payload.get("effect_id", "")),
        )


@dataclass(frozen=True, slots=True)
class DecommissionOutcome:
    kind: Literal["decommissioned", "already_decommissioned"]
    decommission_id: str
    project_key: str
    generation: int
    state: str
    retired: dict[str, int]
    preserved: dict[str, int]
    external: tuple[ExternalClose, ...]
    evidence: dict[str, object] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "decommission_id": self.decommission_id,
            "project_key": self.project_key,
            "generation": self.generation,
            "state": self.state,
            "retired": dict(self.retired),
            "preserved": dict(self.preserved),
            "external": [item.as_dict() for item in self.external],
            "evidence": dict(self.evidence),
        }


class _PermitRevoker(Protocol):
    def revoke_in(
        self, connection: sqlite3.Connection, permit_id: str, *, reason: str
    ) -> bool: ...


class _AssignmentRetirer(Protocol):
    def retire_terminal_in(
        self,
        connection: sqlite3.Connection,
        assignment_id: str,
        *,
        issue_id: str,
        reason: str,
    ) -> bool: ...


class _BindingRetirer(Protocol):
    def retire_in(
        self,
        connection: sqlite3.Connection,
        *,
        cell_id: str,
        expected_session_id: str,
        reason: str,
    ) -> bool: ...


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _placeholders(values: Collection[object]) -> str:
    return ", ".join("?" for _ in values)


def project_is_decommissioned(connection: Any, project_key: str) -> bool:
    """True when ``project_key`` has a retired team and NO live team --
    the guard every creator (queue admission, work claims, packets,
    wakes) consults so post-commit creation is a zero-effect refusal."""

    live = connection.execute(
        f"SELECT 1 FROM project_teams WHERE project_key = ? "
        f"AND state IN ({_placeholders(LIVE_TEAM_STATES)}) LIMIT 1",
        (project_key, *LIVE_TEAM_STATES),
    ).fetchone()
    if live is not None:
        return False
    retired = connection.execute(
        "SELECT 1 FROM project_teams WHERE project_key = ? AND state = 'retired' "
        "LIMIT 1",
        (project_key,),
    ).fetchone()
    return retired is not None


def _live_cells(connection: Any, project_key: str) -> list[sqlite3.Row]:
    return connection.execute(
        f"SELECT cell_id, session_id, state, lane_role, profile_alias "
        f"FROM project_cells WHERE project_key = ? "
        f"AND state IN ({_placeholders(LIVE_CELL_STATES)}) "
        "ORDER BY created_at ASC, rowid ASC",
        (project_key, *LIVE_CELL_STATES),
    ).fetchall()


def remaining_work_blockers(
    connection: Any,
    *,
    project_key: str,
    live_sessions: Collection[str],
    live_cells: Collection[str],
) -> tuple[DecommissionBlocker, ...]:
    """Every reason the project still owns work or output, scoped to the
    LIVE identities. Historical residue bound to failed cells (pending
    wakes, maintenance receipts, closed registrations) is evidence, not
    work, and never appears here."""

    blockers: list[DecommissionBlocker] = []

    def add(kind: str, rows: list[sqlite3.Row], column: str, detail: str) -> None:
        for row in rows:
            blockers.append(DecommissionBlocker(kind, str(row[column]), detail))

    add(
        "issue",
        connection.execute(
            f"SELECT issue_id, state FROM admitted_issues WHERE project_key = ? "
            f"AND state NOT IN ({_placeholders(TERMINAL_ISSUE_STATES)})",
            (project_key, *TERMINAL_ISSUE_STATES),
        ).fetchall(),
        "issue_id",
        "admitted issue is not terminal",
    )
    add(
        "claim",
        connection.execute(
            "SELECT claim_id FROM work_claims WHERE project_key = ? "
            "AND state = 'active'",
            (project_key,),
        ).fetchall(),
        "claim_id",
        "active work claim",
    )
    add(
        "lease",
        connection.execute(
            "SELECT lease_id FROM worktree_leases WHERE project_key = ? "
            "AND state != 'reclaimed'",
            (project_key,),
        ).fetchall(),
        "lease_id",
        "worktree lease not reclaimed",
    )
    if live_sessions:
        add(
            "child",
            connection.execute(
                f"SELECT child_id FROM lead_children WHERE state = 'started' "
                f"AND session_id IN ({_placeholders(live_sessions)})",
                tuple(live_sessions),
            ).fetchall(),
            "child_id",
            "background child still started",
        )
        add(
            "wake",
            connection.execute(
                f"SELECT wake_id FROM lead_terminal_wakes WHERE state = 'pending' "
                f"AND session_id IN ({_placeholders(live_sessions)})",
                tuple(live_sessions),
            ).fetchall(),
            "wake_id",
            "pending terminal wake on a live session",
        )
        add(
            "control_operation",
            connection.execute(
                f"SELECT operation_id FROM control_operations "
                f"WHERE state = 'published' "
                f"AND session_id IN ({_placeholders(live_sessions)}) "
                f"AND kind NOT IN ({_placeholders(MAINTENANCE_CONTROL_KINDS)})",
                (*live_sessions, *MAINTENANCE_CONTROL_KINDS),
            ).fetchall(),
            "operation_id",
            "lead-actionable control operation still published",
        )
    if live_cells:
        add(
            "packet",
            connection.execute(
                f"SELECT packet_id FROM subagent_packets "
                f"WHERE cell_id IN ({_placeholders(live_cells)}) "
                f"AND state IN ({_placeholders(PACKET_NONTERMINAL_STATES)})",
                (*live_cells, *PACKET_NONTERMINAL_STATES),
            ).fetchall(),
            "packet_id",
            "subagent packet not terminal",
        )
    add(
        "review",
        connection.execute(
            f"SELECT review_id FROM reviews WHERE project_key = ? "
            f"AND state NOT IN ({_placeholders(REVIEW_TERMINAL_STATES)})",
            (project_key, *REVIEW_TERMINAL_STATES),
        ).fetchall(),
        "review_id",
        "review not terminal",
    )
    add(
        "settlement",
        connection.execute(
            "SELECT settlement_id FROM merge_settlements WHERE project_key = ? "
            "AND state NOT IN ('settled', 'failed')",
            (project_key,),
        ).fetchall(),
        "settlement_id",
        "merge settlement not settled",
    )
    # Reviewer work is PROJECT-owned (bound to the reviewer channel), not
    # session-owned, so these are scoped by ``project_key`` alone, like
    # ``review``/``settlement`` above -- never ``live_sessions``/
    # ``live_cells``. Historical terminal rows (``WAKE_TERMINAL_STATES``,
    # ``submitted_verdicts.state = 'settled'``) never appear here.
    for row in connection.execute(
        f"SELECT event_id, state FROM wake_deliveries WHERE project_key = ? "
        f"AND state IN ({_placeholders(WAKE_NONTERMINAL_STATES)})",
        (project_key, *WAKE_NONTERMINAL_STATES),
    ).fetchall():
        blockers.append(
            DecommissionBlocker(
                "reviewer_wake",
                str(row["event_id"]),
                f"reviewer wake not terminal: {row['state']}",
            )
        )
    for row in connection.execute(
        "SELECT event_id FROM submitted_verdicts WHERE project_key = ? "
        "AND state = 'submitted'",
        (project_key,),
    ).fetchall():
        blockers.append(
            DecommissionBlocker(
                "verdict", str(row["event_id"]), "unresolved submitted verdict"
            )
        )
    add(
        "correction",
        connection.execute(
            "SELECT correction_id FROM lead_corrections WHERE project_key = ? "
            "AND state = 'pending'",
            (project_key,),
        ).fetchall(),
        "correction_id",
        "pending correction",
    )
    add(
        "operator_decision",
        connection.execute(
            "SELECT decision_id FROM operator_decisions WHERE project_key = ? "
            "AND " + GATING_PENDING_DECISION_SQL,
            (project_key,),
        ).fetchall(),
        "decision_id",
        "pending operator decision",
    )
    add(
        "external_effect",
        connection.execute(
            "SELECT effect_id FROM external_effects WHERE state = 'pending' "
            # INFRA-622: an advisory operator notice never blocks.
            "AND adapter != 'operator_notify' "
            "AND (target LIKE ? OR request_json LIKE ?)",
            (f"%{project_key}%", f"%{project_key}%"),
        ).fetchall(),
        "effect_id",
        "pending external effect names the project",
    )
    return tuple(blockers)


def _existing_receipt(connection: Any, project_key: str, generation: int) -> Any:
    return connection.execute(
        "SELECT * FROM project_decommissions WHERE project_key = ? AND generation = ?",
        (project_key, generation),
    ).fetchone()


def _outcome_from_receipt(row: Any, kind: str) -> DecommissionOutcome:
    summary = json.loads(str(row["summary_json"]))
    external = tuple(
        ExternalClose.from_dict(item) for item in json.loads(str(row["external_json"]))
    )
    return DecommissionOutcome(
        kind=kind,  # type: ignore[arg-type]
        decommission_id=str(row["decommission_id"]),
        project_key=str(row["project_key"]),
        generation=int(row["generation"]),
        state=str(row["state"]),
        retired=dict(summary.get("retired", {})),
        preserved=dict(summary.get("preserved", {})),
        external=external,
        evidence=json.loads(str(row["evidence_json"])),
    )


def decommission_status(
    connection: Any, project_key: str
) -> DecommissionOutcome | None:
    row = connection.execute(
        "SELECT * FROM project_decommissions WHERE project_key = ? "
        "ORDER BY generation DESC LIMIT 1",
        (project_key,),
    ).fetchone()
    return None if row is None else _outcome_from_receipt(row, "already_decommissioned")


def decommission_project(
    database: Database,
    *,
    events: EventStore,
    project_key: str,
    expected_generation: int,
    evidence: DecommissionEvidence,
    configured_projects: Collection[str],
    topology_projects: Collection[str],
    permits: _PermitRevoker | None = None,
    assignments: _AssignmentRetirer | None = None,
    bindings: _BindingRetirer | None = None,
    before_commit: Callable[[sqlite3.Connection], None] | None = None,
    now: Callable[[], datetime] | None = None,
    ids: Callable[[], str] | None = None,
) -> DecommissionOutcome:
    """The one transition. See the module docstring for the contract.

    ``configured_projects`` / ``topology_projects`` are the project keys
    the DESIRED configuration still declares (``Settings.projects`` and
    the roles topology assignments); the project must be absent from
    both. ``permits``/``assignments``/``bindings`` are the existing
    fence primitives (``HandoffExecutionPermits``, ``LeadAssignments``,
    ``WorkerBindings``); when omitted, the corresponding rows are fenced
    with the identical CAS SQL and journal events inline. ``before_
    commit`` is a test seam invoked after every write, before commit.
    """

    clock = now or _utc_now
    mint = ids or (lambda: uuid.uuid4().hex)
    for name, value in evidence.as_dict().items():
        if not str(value).strip():
            raise DecommissionRefused(
                "EVIDENCE_REQUIRED", f"decommission evidence {name!r} is blank"
            )
    if project_key in configured_projects or project_key in topology_projects:
        raise DecommissionRefused(
            "CONFIG_PRESENT",
            f"project {project_key!r} is still declared in the desired "
            "configuration; remove its projects.yaml / roles.yaml entries first",
        )
    if evidence.fold_destination == project_key:
        raise DecommissionRefused(
            "FOLD_UNPROVEN", "the fold destination must be a different project"
        )

    stamp = clock().isoformat()
    with database.transaction() as connection:
        receipt = _existing_receipt(connection, project_key, expected_generation)
        if receipt is not None:
            return _outcome_from_receipt(receipt, "already_decommissioned")
        team = connection.execute(
            "SELECT * FROM project_teams WHERE project_key = ? AND generation = ?",
            (project_key, expected_generation),
        ).fetchone()
        if team is None:
            raise DecommissionRefused(
                "GENERATION_MISMATCH",
                f"project {project_key!r} has no team generation {expected_generation}",
            )
        if not is_live_team_state(str(team["state"])):
            raise DecommissionRefused(
                "NOT_LIVE",
                f"team generation {expected_generation} is {team['state']!r}, not live",
            )
        other_live = connection.execute(
            f"SELECT generation FROM project_teams WHERE project_key = ? "
            f"AND generation != ? AND state IN ({_placeholders(LIVE_TEAM_STATES)})",
            (project_key, expected_generation, *LIVE_TEAM_STATES),
        ).fetchone()
        if other_live is not None:
            raise DecommissionRefused(
                "GENERATION_MISMATCH",
                f"another live team generation {other_live['generation']} exists",
            )
        activation = connection.execute(
            "SELECT generation, state FROM runtime_activations WHERE git_sha = ? "
            "AND state IN ('active', 'superseded') ORDER BY generation DESC LIMIT 1",
            (evidence.merge_checkpoint_sha,),
        ).fetchone()
        if activation is None:
            raise DecommissionRefused(
                "CHECKPOINT_UNPROVEN",
                f"no recorded runtime activation carries git sha "
                f"{evidence.merge_checkpoint_sha!r}",
            )
        lease_ids = [
            str(row["lease_id"])
            for row in connection.execute(
                "SELECT lease_id FROM worktree_leases WHERE project_key = ?",
                (project_key,),
            ).fetchall()
        ]
        cleanup = connection.execute(
            f"SELECT event_type, aggregate_id, payload_json FROM events "
            f"WHERE event_id = ? AND event_type IN "
            f"({_placeholders(CLEANUP_RECEIPT_EVENT_TYPES)})",
            (evidence.cleanup_receipt, *CLEANUP_RECEIPT_EVENT_TYPES),
        ).fetchone()
        names_project = cleanup is not None and (
            str(cleanup["aggregate_id"]) in lease_ids
            or project_key in str(cleanup["payload_json"])
        )
        if not names_project:
            raise DecommissionRefused(
                "CLEANUP_UNPROVEN",
                f"cleanup receipt {evidence.cleanup_receipt!r} is not a worktree "
                f"cleanup/reclaim journal entry for project {project_key!r}",
            )
        destination = connection.execute(
            "SELECT generation FROM project_teams WHERE project_key = ? "
            "AND state = 'ready' LIMIT 1",
            (evidence.fold_destination,),
        ).fetchone()
        if destination is None:
            raise DecommissionRefused(
                "FOLD_UNPROVEN",
                f"fold destination {evidence.fold_destination!r} has no ready team",
            )

        cells = _live_cells(connection, project_key)
        live_cells = [str(row["cell_id"]) for row in cells]
        live_sessions = [
            str(row["session_id"]) for row in cells if row["session_id"] is not None
        ]
        if team[TeamColumns.BUILDER_SESSION_ID] is not None:
            fable_session = str(team[TeamColumns.BUILDER_SESSION_ID])
            if fable_session not in live_sessions:
                live_sessions.append(fable_session)
        blockers = remaining_work_blockers(
            connection,
            project_key=project_key,
            live_sessions=live_sessions,
            live_cells=live_cells,
        )
        if blockers:
            raise DecommissionRefused(
                "REMAINING_WORK",
                "; ".join(f"{b.kind} {b.identity}: {b.detail}" for b in blockers[:8])
                + ("" if len(blockers) <= 8 else f" (+{len(blockers) - 8} more)"),
                blockers=blockers,
            )

        retired: dict[str, int] = {
            "cells": 0,
            "worker_bindings": 0,
            "profile_leases": 0,
            "channel_registrations": 0,
            "surface_bindings": 0,
            "permits": 0,
            "assignments": 0,
            "reviewer_channel": 0,
        }
        external: list[ExternalClose] = []
        reason = f"{DECOMMISSION_REASON}:{project_key}:{expected_generation}"

        # 1. Team row: CAS from its exact live state.
        cursor = connection.execute(
            "UPDATE project_teams SET state = 'retired', reason = ?, "
            "retired_at = ?, updated_at = ? "
            "WHERE project_key = ? AND generation = ? AND state = ?",
            (
                json.dumps(
                    {"decommission": True, **evidence.as_dict()}, sort_keys=True
                ),
                stamp,
                stamp,
                project_key,
                expected_generation,
                str(team["state"]),
            ),
        )
        if cursor.rowcount != 1:
            raise DecommissionRefused("CAS_DRIFT", "team row changed underneath")

        # 2. Live cells, their bindings, permits, terminal assignments,
        #    channel registrations, cmux surfaces.
        for cell in cells:
            cell_id = str(cell["cell_id"])
            session_id = None if cell["session_id"] is None else str(cell["session_id"])
            cursor = connection.execute(
                "UPDATE project_cells SET state = ?, updated_at = ? "
                "WHERE cell_id = ? AND state = ? AND project_key = ?",
                (RETIRED_CELL_STATE, stamp, cell_id, str(cell["state"]), project_key),
            )
            if cursor.rowcount != 1:
                raise DecommissionRefused("CAS_DRIFT", f"cell {cell_id} changed")
            retired["cells"] += 1
            events.append(
                connection,
                EventInput(
                    event_type=CELL_DECOMMISSIONED_EVENT,
                    aggregate_type="project_cell",
                    aggregate_id=cell_id,
                    payload={
                        "project_key": project_key,
                        "session_id": session_id,
                        "lane_role": str(cell["lane_role"]),
                        "prior_state": str(cell["state"]),
                        "generation": expected_generation,
                    },
                ),
            )
            if session_id is not None:
                retired["worker_bindings"] += int(
                    _retire_binding(
                        connection,
                        events,
                        bindings,
                        cell_id=cell_id,
                        session_id=session_id,
                        reason=reason,
                        stamp=stamp,
                    )
                )
            for permit in connection.execute(
                "SELECT permit_id FROM handoff_execution_permits "
                "WHERE cell_id = ? AND state = 'active'",
                (cell_id,),
            ).fetchall():
                retired["permits"] += int(
                    _revoke_permit(
                        connection,
                        events,
                        permits,
                        permit_id=str(permit["permit_id"]),
                        reason=reason,
                        stamp=stamp,
                    )
                )
            for packet in connection.execute(
                "SELECT assignment_id, issue_id FROM lead_assignments "
                "WHERE cell_id = ? AND state != 'superseded'",
                (cell_id,),
            ).fetchall():
                retired["assignments"] += int(
                    _retire_assignment(
                        connection,
                        events,
                        assignments,
                        assignment_id=str(packet["assignment_id"]),
                        issue_id=str(packet["issue_id"]),
                        reason=reason,
                        stamp=stamp,
                    )
                )
            if session_id is not None:
                retired["channel_registrations"] += _close_registrations(
                    connection,
                    events,
                    session_id=session_id,
                    reason=reason,
                    stamp=stamp,
                )
                external.append(ExternalClose("channel_launch", session_id, session_id))
            for binding in connection.execute(
                "SELECT binding_id, workspace_uuid, session_id "
                "FROM cmux_surface_bindings WHERE cell_id = ? AND state = 'active'",
                (cell_id,),
            ).fetchall():
                connection.execute(
                    "UPDATE cmux_surface_bindings SET state = 'residual', "
                    "updated_at = ? WHERE binding_id = ? AND state = 'active'",
                    (stamp, str(binding["binding_id"])),
                )
                retired["surface_bindings"] += 1
                events.append(
                    connection,
                    EventInput(
                        event_type="cmux_binding.residual",
                        aggregate_type="cmux_binding",
                        aggregate_id=str(binding["binding_id"]),
                        payload={
                            "reason": f"{reason}:external_close_pending",
                            "cell_id": cell_id,
                            "workspace_uuid": str(binding["workspace_uuid"]),
                        },
                    ),
                )
                external.append(
                    ExternalClose(
                        "cmux_surface",
                        str(binding["binding_id"]),
                        str(binding["workspace_uuid"]),
                    )
                )

        # 3. Profile leases held by the project (every lane).
        leases = connection.execute(
            "SELECT profile_alias, lane_role FROM profile_leases WHERE project_key = ?",
            (project_key,),
        ).fetchall()
        for lease in leases:
            connection.execute(
                "DELETE FROM profile_leases WHERE profile_alias = ? "
                "AND project_key = ?",
                (str(lease["profile_alias"]), project_key),
            )
            retired["profile_leases"] += 1
            events.append(
                connection,
                EventInput(
                    event_type=PROFILE_LEASE_RELEASED_EVENT,
                    aggregate_type="profile_lease",
                    aggregate_id=str(lease["profile_alias"]),
                    payload={
                        "project_key": project_key,
                        "lane_role": str(lease["lane_role"]),
                        "reason": reason,
                    },
                ),
            )

        # 4. Reviewer channel + intended Sol task retirement.
        channel = connection.execute(
            "SELECT thread_id, generation, state FROM reviewer_channels "
            "WHERE project_key = ?",
            (project_key,),
        ).fetchone()
        if channel is not None and str(channel["state"]) != "retired":
            cursor = connection.execute(
                "UPDATE reviewer_channels SET state = 'retired', "
                "replacement_reason = ?, updated_at = ? "
                "WHERE project_key = ? AND thread_id = ? AND state = ?",
                (
                    reason,
                    stamp,
                    project_key,
                    str(channel["thread_id"]),
                    str(channel["state"]),
                ),
            )
            if cursor.rowcount != 1:
                raise DecommissionRefused("CAS_DRIFT", "reviewer channel changed")
            retired["reviewer_channel"] = 1
            retirement_id = mint()
            connection.execute(
                "INSERT INTO sol_task_retirements("
                "retirement_id, project_key, thread_id, task_name, reason, "
                "current_thread_id, current_generation, references_json, "
                "archived_at, recorded_at, state, intended_at) "
                "VALUES (?, ?, ?, NULL, ?, NULL, NULL, ?, NULL, ?, 'intended', ?)",
                (
                    retirement_id,
                    project_key,
                    str(channel["thread_id"]),
                    reason,
                    json.dumps({"decommission": expected_generation}),
                    stamp,
                    stamp,
                ),
            )
            events.append(
                connection,
                EventInput(
                    event_type=REVIEWER_RETIRED_EVENT,
                    aggregate_type="reviewer_channel",
                    aggregate_id=project_key,
                    payload={
                        "thread_id": str(channel["thread_id"]),
                        "generation": int(channel["generation"]),
                        "reason": reason,
                    },
                ),
            )
            events.append(
                connection,
                EventInput(
                    event_type=minted_reviewer_task_event(
                        REVIEWER_TASK_RETIREMENT_INTENDED_EVENT
                    ),
                    aggregate_type=minted_reviewer_task_aggregate(
                        REVIEWER_TASK_RETIREMENT_AGGREGATE
                    ),
                    aggregate_id=retirement_id,
                    payload={
                        "project_key": project_key,
                        "thread_id": str(channel["thread_id"]),
                        "reason": reason,
                    },
                ),
            )
            external.append(
                ExternalClose(
                    minted_reviewer_task_external_close_kind(),
                    retirement_id,
                    str(channel["thread_id"]),
                )
            )

        # 5. Preserved history (counts only; nothing rewritten).
        preserved = {
            "failed_cells": int(
                connection.execute(
                    "SELECT COUNT(*) FROM project_cells WHERE project_key = ? "
                    "AND state = 'failed'",
                    (project_key,),
                ).fetchone()[0]
            ),
            "historical_pending_wakes": int(
                connection.execute(
                    f"SELECT COUNT(*) FROM lead_terminal_wakes WHERE project_key = ? "
                    f"AND state = 'pending' AND session_id NOT IN "
                    f"({_placeholders(live_sessions) or 'NULL'})",
                    (project_key, *live_sessions),
                ).fetchone()[0]
            ),
            "historical_control_operations": int(
                connection.execute(
                    f"SELECT COUNT(*) FROM control_operations WHERE project_key = ? "
                    f"AND state = 'published' AND session_id NOT IN "
                    f"({_placeholders(live_sessions) or 'NULL'})",
                    (project_key, *live_sessions),
                ).fetchone()[0]
            ),
        }

        # 6. The receipt, then the summary event.
        decommission_id = mint()
        state = "committed" if external else "closed"
        summary = {"retired": retired, "preserved": preserved}
        connection.execute(
            "INSERT INTO project_decommissions("
            "decommission_id, project_key, generation, state, evidence_json, "
            "summary_json, external_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                decommission_id,
                project_key,
                expected_generation,
                state,
                json.dumps(
                    {
                        **evidence.as_dict(),
                        "activation_generation": int(activation["generation"]),
                        "cleanup_event_type": str(cleanup["event_type"]),
                    },
                    sort_keys=True,
                ),
                json.dumps(summary, sort_keys=True),
                json.dumps([item.as_dict() for item in external]),
                stamp,
                stamp,
            ),
        )
        events.append(
            connection,
            EventInput(
                event_type=DECOMMISSIONED_EVENT,
                aggregate_type="project_team",
                aggregate_id=f"{project_key}:{expected_generation}",
                payload={
                    "decommission_id": decommission_id,
                    "project_key": project_key,
                    "generation": expected_generation,
                    "fold_destination": evidence.fold_destination,
                    "retired": retired,
                    "preserved": preserved,
                    "external_pending": len(external),
                },
            ),
        )
        if before_commit is not None:
            before_commit(connection)
    return DecommissionOutcome(
        kind="decommissioned",
        decommission_id=decommission_id,
        project_key=project_key,
        generation=expected_generation,
        state=state,
        retired=retired,
        preserved=preserved,
        external=tuple(external),
        evidence=evidence.as_dict(),
    )


def _retire_binding(
    connection: sqlite3.Connection,
    events: EventStore,
    bindings: _BindingRetirer | None,
    *,
    cell_id: str,
    session_id: str,
    reason: str,
    stamp: str,
) -> bool:
    if bindings is not None:
        return bindings.retire_in(
            connection, cell_id=cell_id, expected_session_id=session_id, reason=reason
        )
    row = connection.execute(
        "SELECT binding_id FROM worker_bindings WHERE cell_id = ? "
        "AND session_id = ? AND state = 'active'",
        (cell_id, session_id),
    ).fetchone()
    if row is None:
        return False
    cursor = connection.execute(
        "UPDATE worker_bindings SET state = 'retired', retired_at = ?, "
        "retired_reason = ? WHERE binding_id = ? AND state = 'active'",
        (stamp, reason, str(row["binding_id"])),
    )
    if cursor.rowcount != 1:
        return False
    events.append(
        connection,
        EventInput(
            event_type="worker_binding.retired",
            aggregate_type="worker_binding",
            aggregate_id=str(row["binding_id"]),
            payload={"cell_id": cell_id, "session_id": session_id, "reason": reason},
        ),
    )
    return True


def _revoke_permit(
    connection: sqlite3.Connection,
    events: EventStore,
    permits: _PermitRevoker | None,
    *,
    permit_id: str,
    reason: str,
    stamp: str,
) -> bool:
    if permits is not None:
        return permits.revoke_in(connection, permit_id, reason=reason)
    cursor = connection.execute(
        "UPDATE handoff_execution_permits SET state = 'revoked', revoked_at = ?, "
        "revoke_reason = ? WHERE permit_id = ? AND state = 'active'",
        (stamp, reason, permit_id),
    )
    if cursor.rowcount != 1:
        return False
    events.append(
        connection,
        EventInput(
            event_type="handoff_permit.revoked",
            aggregate_type="handoff_permit",
            aggregate_id=permit_id,
            payload={"reason": reason},
        ),
    )
    return True


def _retire_assignment(
    connection: sqlite3.Connection,
    events: EventStore,
    assignments: _AssignmentRetirer | None,
    *,
    assignment_id: str,
    issue_id: str,
    reason: str,
    stamp: str,
) -> bool:
    if assignments is not None:
        return assignments.retire_terminal_in(
            connection, assignment_id, issue_id=issue_id, reason=reason
        )
    cursor = connection.execute(
        "UPDATE lead_assignments SET state = 'superseded', updated_at = ? "
        "WHERE assignment_id = ? AND issue_id = ? AND state != 'superseded'",
        (stamp, assignment_id, issue_id),
    )
    if cursor.rowcount != 1:
        return False
    events.append(
        connection,
        EventInput(
            event_type="assignment.retired_terminal",
            aggregate_type="lead_assignment",
            aggregate_id=assignment_id,
            payload={"issue_id": issue_id, "reason": reason},
        ),
    )
    return True


def _close_registrations(
    connection: sqlite3.Connection,
    events: EventStore,
    *,
    session_id: str,
    reason: str,
    stamp: str,
) -> int:
    """The same rows, columns, and ``channel.closed`` journal as
    ``ChannelHub.close_session_registrations``, on the caller's
    connection."""

    rows = connection.execute(
        "SELECT registration_id, cell_id, generation FROM channel_registrations "
        "WHERE session_id = ? AND state = 'active'",
        (session_id,),
    ).fetchall()
    if not rows:
        return 0
    connection.execute(
        "UPDATE channel_registrations SET state = 'closed', closed_at = ?, "
        "close_reason = ? WHERE session_id = ? AND state = 'active'",
        (stamp, reason, session_id),
    )
    for row in rows:
        events.append(
            connection,
            EventInput(
                event_type="channel.closed",
                aggregate_type="channel_registration",
                aggregate_id=str(row["registration_id"]),
                payload={
                    "session_id": session_id,
                    "cell_id": str(row["cell_id"]),
                    "generation": int(row["generation"]),
                    "close_reason": reason,
                },
            ),
        )
    return len(rows)




class _WorkspaceCloser(Protocol):
    async def close_workspace(self, workspace_uuid: str) -> None: ...


class _WorkspaceProber(Protocol):
    """The optional positive outcome probe a workspace closer may offer
    (``CmuxCliAdapter.live_workspace_uuids``)."""

    async def live_workspace_uuids(self) -> frozenset[str]: ...


class _ChannelLaunchCleanup(Protocol):
    def cleanup(self, session_id: str) -> None: ...


class ExternalCloseInFlight(RuntimeError):
    """A supported ownership writer tried to commit a new owner onto a
    workspace, Sol thread, or lead session whose destructive external
    close is still executing under a decommission receipt."""


def external_fence_target(kind: str, ref: str) -> str:
    """The ``external_effects.target`` naming one closeable resource.
    Both ``ExternalClose.kind`` spellings for a Sol/reviewer task
    (INFRA-520) fence the SAME resource -- checked through
    :func:`hermes_orchestrator.events.is_reviewer_task_external_close_kind`,
    never a raw literal, so both map to the same ``sol_thread`` prefix --
    unrelated to the sol_task* table/event rename (the underlying
    resource name is out of this slice's scope, see
    docs/infra-400-diagnosis.md section 1.5)."""

    if kind == "cmux_surface":
        prefix = "cmux_workspace"
    elif is_reviewer_task_external_close_kind(kind):
        prefix = "sol_thread"
    elif kind == "channel_launch":
        prefix = "lead_session"
    else:
        raise KeyError(kind)
    return f"{prefix}:{ref}"


def pending_external_close(connection: Any, *, target: str) -> Any:
    """The ``pending`` fence row for ``target``, or ``None``. Read on the
    caller's own connection so an ownership writer sees exactly the
    fence state its transaction serialises against."""

    return connection.execute(
        "SELECT effect_id, request_json FROM external_effects "
        "WHERE adapter = ? AND target = ? AND state = 'pending' LIMIT 1",
        (EXTERNAL_FENCE_ADAPTER, target),
    ).fetchone()


def refuse_if_external_close_pending(
    connection: Any, *, kind: str, ref: str, what: str
) -> None:
    """Raise :class:`ExternalCloseInFlight` when ``ref`` is fenced. Every
    supported ownership writer calls this inside its write transaction,
    immediately before the write that would make ``ref`` live again."""

    target = external_fence_target(kind, ref)
    row = pending_external_close(connection, target=target)
    if row is None:
        return
    try:
        request = json.loads(str(row["request_json"]))
    except ValueError:
        request = {}
    raise ExternalCloseInFlight(
        f"{what} {ref} has a destructive close in flight under decommission "
        f"{request.get('decommission_id', '?')} (effect {row['effect_id']}, "
        f"pid {request.get('pid', '?')})"
    )


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read_items(connection: Any, decommission_id: str) -> list[ExternalClose]:
    row = connection.execute(
        "SELECT external_json FROM project_decommissions WHERE decommission_id = ?",
        (decommission_id,),
    ).fetchone()
    entries = json.loads(str(row["external_json"]))
    return [ExternalClose.from_dict(entry) for entry in entries]


def _find_external_item(
    items: list[ExternalClose], *, kind: str, identity: str
) -> ExternalClose | None:
    for item in items:
        if item.kind == kind and item.identity == identity:
            return item
    return None


def _replace_external_item(
    connection: Any,
    *,
    decommission_id: str,
    items: list[ExternalClose],
    replacement: ExternalClose,
    stamp: str,
) -> None:
    replaced = [
        replacement
        if (item.kind, item.identity) == (replacement.kind, replacement.identity)
        else item
        for item in items
    ]
    connection.execute(
        "UPDATE project_decommissions SET external_json = ?, updated_at = ? "
        "WHERE decommission_id = ?",
        (json.dumps([entry.as_dict() for entry in replaced]), stamp, decommission_id),
    )


def _journal_external(
    connection: Any, events: EventStore, *, decommission_id: str, outcome: ExternalClose
) -> None:
    events.append(
        connection,
        EventInput(
            event_type=(
                EXTERNAL_CLOSED_EVENT
                if outcome.state == "closed"
                else EXTERNAL_UNCERTAIN_EVENT
            ),
            aggregate_type="project_decommission",
            aggregate_id=decommission_id,
            payload=outcome.as_dict(),
        ),
    )


def _reprove_cmux_surface(
    connection: Any, *, project_key: str, identity: str, ref: str
) -> tuple[bool, str]:
    """The binding must still be OUR residual, unclosed binding on that
    workspace, and no other binding may hold that workspace ``active``."""

    row = connection.execute(
        "SELECT project_key, workspace_uuid, state FROM cmux_surface_bindings "
        "WHERE binding_id = ?",
        (identity,),
    ).fetchone()
    if row is None:
        return False, "binding_missing"
    if (
        str(row["state"]) != "residual"
        or str(row["project_key"]) != project_key
        or str(row["workspace_uuid"]) != ref
    ):
        return False, f"binding_state:{row['state']}"
    other = connection.execute(
        "SELECT binding_id FROM cmux_surface_bindings "
        "WHERE workspace_uuid = ? AND state = 'active' AND binding_id != ?",
        (ref, identity),
    ).fetchone()
    if other is not None:
        return False, f"rebound:{other['binding_id']}"
    return True, ""


def _reprove_sol_task(
    connection: Any, *, project_key: str, identity: str, ref: str
) -> tuple[bool, str]:
    """The retirement must still be OUR intended retirement of that
    thread, and no live reviewer channel or project team may still be
    using that thread (any project)."""

    row = connection.execute(
        "SELECT project_key, thread_id, state FROM sol_task_retirements "
        "WHERE retirement_id = ?",
        (identity,),
    ).fetchone()
    if row is None:
        return False, "retirement_missing"
    if (
        str(row["state"]) != "intended"
        or str(row["project_key"]) != project_key
        or str(row["thread_id"]) != ref
    ):
        return False, f"retirement_state:{row['state']}"
    reused_channel = connection.execute(
        "SELECT project_key FROM reviewer_channels "
        "WHERE thread_id = ? AND state != 'retired'",
        (ref,),
    ).fetchone()
    if reused_channel is not None:
        return False, f"reused:{reused_channel['project_key']}"
    live_team = connection.execute(
        "SELECT project_key FROM project_teams "
        f"WHERE {TeamColumns.REVIEWER_THREAD_ID} = ? "
        f"AND state IN ({_placeholders(LIVE_TEAM_STATES)})",
        (ref, *LIVE_TEAM_STATES),
    ).fetchone()
    if live_team is not None:
        return False, f"reused:{live_team['project_key']}"
    return True, ""


def _reprove_channel_launch(connection: Any, *, ref: str) -> tuple[bool, str]:
    """The session must have no live cell and no active registration
    (any project) -- otherwise a new owner is using it."""

    live_cell = connection.execute(
        f"SELECT cell_id FROM project_cells WHERE session_id = ? "
        f"AND state IN ({_placeholders(LIVE_CELL_STATES)})",
        (ref, *LIVE_CELL_STATES),
    ).fetchone()
    if live_cell is not None:
        return False, f"session_reused:{live_cell['cell_id']}"
    active_registration = connection.execute(
        "SELECT registration_id FROM channel_registrations "
        "WHERE session_id = ? AND state = 'active'",
        (ref,),
    ).fetchone()
    if active_registration is not None:
        return False, f"session_reused:{active_registration['registration_id']}"
    return True, ""


def _reprove_external_ownership(
    connection: Any, *, project_key: str, item: ExternalClose
) -> tuple[bool, str]:
    if item.kind == "cmux_surface":
        return _reprove_cmux_surface(
            connection, project_key=project_key, identity=item.identity, ref=item.ref
        )
    if is_reviewer_task_external_close_kind(item.kind):
        return _reprove_sol_task(
            connection, project_key=project_key, identity=item.identity, ref=item.ref
        )
    return _reprove_channel_launch(connection, ref=item.ref)


def _apply_resource_transition(
    connection: Any,
    events: EventStore,
    *,
    project_key: str,
    item: ExternalClose,
    stamp: str,
) -> tuple[bool, str]:
    """The per-resource durable transition a CLOSED step earns, written
    in the same transaction as the receipt settlement and never before
    it (Sol correction 34d01be0 packet 1, test 3).

    Returns whether the exact durable transition happened -- the CAS
    matched exactly one row -- and, on a miss, a ``<field>:<state>``
    detail naming the resource's actual current state (``missing`` when
    the row itself is gone). INFRA-331 (Sol correction 91985f59): a miss
    here means the resource has already left the state the receipt
    assumed -- e.g. an adversarial replay promoted a residual binding
    back to ``active`` while its close was in flight -- so the caller
    must never settle this step ``closed`` on the strength of a CAS that
    did not durably happen."""

    if item.kind == "cmux_surface":
        cursor = connection.execute(
            "UPDATE cmux_surface_bindings SET state = 'closed', updated_at = ? "
            "WHERE binding_id = ? AND state = 'residual'",
            (stamp, item.identity),
        )
        if cursor.rowcount == 1:
            events.append(
                connection,
                EventInput(
                    event_type="cmux_binding.closed",
                    aggregate_type="cmux_binding",
                    aggregate_id=item.identity,
                    payload={
                        "project_key": project_key,
                        "workspace_uuid": item.ref,
                        "reason": DECOMMISSION_REASON,
                    },
                ),
            )
            return True, ""
        row = connection.execute(
            "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
            (item.identity,),
        ).fetchone()
        state = str(row["state"]) if row is not None else "missing"
        return False, f"binding_state:{state}"
    if is_reviewer_task_external_close_kind(item.kind):
        cursor = connection.execute(
            "UPDATE sol_task_retirements SET state = 'archived', archived_at = ? "
            "WHERE retirement_id = ? AND state = 'intended'",
            (stamp, item.identity),
        )
        if cursor.rowcount == 1:
            return True, ""
        row = connection.execute(
            "SELECT state FROM sol_task_retirements WHERE retirement_id = ?",
            (item.identity,),
        ).fetchone()
        state = str(row["state"]) if row is not None else "missing"
        return False, f"retirement_state:{state}"
    return True, ""


def _record_step(
    connection: Any,
    events: EventStore,
    *,
    decommission_id: str,
    project_key: str,
    items: list[ExternalClose],
    outcome: ExternalClose,
    stamp: str,
    effect_state: str | None,
) -> ExternalClose:
    """Write one step's outcome, its journal entry, its fence-row state
    (``completed``/``failed``/left ``pending``) and, when closed, the
    per-resource transition -- all in the caller's transaction.

    INFRA-331 (Sol correction 91985f59): a ``closed`` outcome's
    per-resource transition is applied and CHECKED *before* anything is
    settled. When the awaited effect reported success but the exact
    residual->closed (or intended->archived) CAS did not durably happen
    -- an adversarial replay can promote the binding back to ``active``
    while the close races it -- the outcome recorded here is downgraded
    to ``uncertain`` (never ``closed``), the ``external_effects`` fence
    row stays ``pending`` but is marked no longer in flight, and the
    corrected outcome -- not the caller's original -- is what gets
    written to the receipt item and the journal. Returns whatever outcome
    was actually recorded, so a caller that returns its argument onward
    reflects the correction too."""

    if outcome.state == "closed":
        applied, detail = _apply_resource_transition(
            connection, events, project_key=project_key, item=outcome, stamp=stamp
        )
        if not applied:
            outcome = ExternalClose(
                outcome.kind,
                outcome.identity,
                outcome.ref,
                "uncertain",
                detail,
                effect_id=outcome.effect_id,
            )
            effect_state = None
            # The call/probe finished: keep the resource fence pending,
            # but release its live-call marker so repaired state can retry.
            if outcome.effect_id:
                connection.execute(
                    "UPDATE external_effects SET request_json = json_set("
                    "request_json, '$.in_flight', json('false')), "
                    "response_json = ?, updated_at = ? "
                    "WHERE effect_id = ? AND adapter = ? AND state = 'pending'",
                    (
                        json.dumps({"state": "uncertain", "detail": outcome.detail}),
                        stamp,
                        outcome.effect_id,
                        EXTERNAL_FENCE_ADAPTER,
                    ),
                )
    _replace_external_item(
        connection,
        decommission_id=decommission_id,
        items=items,
        replacement=outcome,
        stamp=stamp,
    )
    if outcome.effect_id and effect_state is not None:
        connection.execute(
            "UPDATE external_effects SET state = ?, response_json = ?, "
            "updated_at = ? WHERE effect_id = ? AND adapter = ?",
            (
                effect_state,
                json.dumps({"state": outcome.state, "detail": outcome.detail}),
                stamp,
                outcome.effect_id,
                EXTERNAL_FENCE_ADAPTER,
            ),
        )
    _journal_external(
        connection, events, decommission_id=decommission_id, outcome=outcome
    )
    return outcome


def _claim_step(
    connection: Any,
    *,
    decommission_id: str,
    project_key: str,
    items: list[ExternalClose],
    current: ExternalClose,
    token: str,
    pid: int,
    stamp: str,
    ids: Callable[[], str],
) -> ExternalClose:
    """CAS the step to an in-flight claim: a ``pending`` fence row on the
    resource (reusing the dead owner's row when taking over, so the fence
    never lapses) plus the claim fields on the receipt item."""

    effect_id = current.effect_id
    request = {
        "decommission_id": decommission_id,
        "project_key": project_key,
        "kind": current.kind,
        "identity": current.identity,
        "ref": current.ref,
        "claim_token": token,
        "pid": pid,
        "claimed_at": stamp,
        "in_flight": True,
    }
    if effect_id:
        cursor = connection.execute(
            "UPDATE external_effects SET request_json = ?, updated_at = ? "
            "WHERE effect_id = ? AND adapter = ? AND state = 'pending'",
            (json.dumps(request), stamp, effect_id, EXTERNAL_FENCE_ADAPTER),
        )
        if cursor.rowcount != 1:
            effect_id = ""
    if not effect_id:
        effect_id = ids()
        connection.execute(
            "INSERT INTO external_effects(effect_id, adapter, operation, target, "
            "state, request_json, response_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'pending', ?, NULL, ?, ?)",
            (
                effect_id,
                EXTERNAL_FENCE_ADAPTER,
                f"close_{current.kind}",
                current.fence_target,
                json.dumps(request),
                stamp,
                stamp,
            ),
        )
    claimed = ExternalClose(
        current.kind,
        current.identity,
        current.ref,
        current.state,
        current.detail,
        claim_token=token,
        claimed_at=stamp,
        pid=pid,
        effect_id=effect_id,
    )
    _replace_external_item(
        connection,
        decommission_id=decommission_id,
        items=items,
        replacement=claimed,
        stamp=stamp,
    )
    return claimed


def _reprove_and_claim(
    database: Database,
    *,
    events: EventStore,
    decommission_id: str,
    project_key: str,
    item: ExternalClose,
    token: str,
    pid: int,
    at: datetime,
    ids: Callable[[], str],
    process_alive: Callable[[int], bool],
    channel_launch_available: bool,
) -> tuple[str, ExternalClose]:
    """One ``BEGIN IMMEDIATE`` immediately before a destructive call.

    Dispositions: ``"claimed"`` (ownership re-proven and the fence row
    written -- proceed to the awaited effect); ``"skip_closed"``;
    ``"skip_in_flight"`` (another replay's claim whose owner process is
    alive, or cannot be proven dead: nothing is written and nothing is
    re-executed); ``"reconcile"`` (a claim whose owner is proven dead:
    the caller must probe the effect's real outcome before anything
    else); ``"recorded"`` (a terminal ``uncertain`` was written here).
    """

    stamp = at.isoformat()
    with database.transaction() as connection:
        items = _read_items(connection, decommission_id)
        current = _find_external_item(items, kind=item.kind, identity=item.identity)
        if current is None or current.state == "closed":
            return "skip_closed", current or item
        fence = pending_external_close(connection, target=current.fence_target)
        request: dict[str, Any] = {}
        if fence is not None:
            try:
                request = dict(json.loads(str(fence["request_json"])))
            except (ValueError, TypeError):
                request = {}
        in_flight = bool(current.claim_token) or bool(request.get("in_flight"))
        if in_flight:
            owner_pid = current.pid or int(request.get("pid", 0) or 0)
            if owner_pid <= 0 or process_alive(owner_pid):
                return "skip_in_flight", current
            # The owner died mid-flight: the caller must probe the real
            # outcome before anything else touches this resource.
            return "reconcile", current
        # No call is executing: either never claimed, or a previous call
        # FINISHED with a failure (fence row kept, ``in_flight`` false).
        # Retrying a finished failure is ordinary recovery; it is
        # re-proven and re-claimed below like a first attempt.
        ok, detail = _reprove_external_ownership(
            connection, project_key=project_key, item=current
        )
        if ok and current.kind == "channel_launch" and not channel_launch_available:
            ok, detail = False, "no channel launcher composed"
        if not ok:
            outcome = ExternalClose(
                current.kind, current.identity, current.ref, "uncertain", detail
            )
            outcome = _record_step(
                connection,
                events,
                decommission_id=decommission_id,
                project_key=project_key,
                items=items,
                outcome=outcome,
                stamp=stamp,
                effect_state=None,
            )
            return "recorded", outcome
        claimed = _claim_step(
            connection,
            decommission_id=decommission_id,
            project_key=project_key,
            items=items,
            current=current,
            token=token,
            pid=pid,
            stamp=stamp,
            ids=ids,
        )
        return "claimed", claimed


async def _probe_effect(
    item: ExternalClose,
    *,
    workspace_closer: object | None,
    task_archived: Callable[[str], Awaitable[bool | None]] | None,
) -> bool | None:
    """Positive reconciliation of a dead owner's effect: ``True`` when the
    effect is proven already applied (resource gone / task archived),
    ``False`` when it is proven not applied, ``None`` when unknown. A
    channel-launch cleanup is a local idempotent file removal, so a dead
    owner's step is always safe to re-run: ``False``."""

    try:
        if item.kind == "cmux_surface":
            probe = getattr(workspace_closer, "live_workspace_uuids", None)
            if probe is None:
                return None
            live = await probe()
            return item.ref not in live
        if is_reviewer_task_external_close_kind(item.kind):
            if task_archived is None:
                return None
            return await task_archived(item.ref)
        return False
    except Exception:  # an unavailable probe is an unknown outcome
        return None


def _takeover_or_settle(
    database: Database,
    *,
    events: EventStore,
    decommission_id: str,
    project_key: str,
    item: ExternalClose,
    applied: bool | None,
    token: str,
    pid: int,
    at: datetime,
    ids: Callable[[], str],
    channel_launch_available: bool,
) -> tuple[str, ExternalClose]:
    """After a dead owner's effect was probed: settle it ``closed`` when
    positively applied (no call), take its claim over when positively
    not applied and ownership still holds, or leave it fenced and
    ``uncertain`` when the outcome is unknown. All under one CAS on the
    dead owner's exact claim."""

    stamp = at.isoformat()
    with database.transaction() as connection:
        items = _read_items(connection, decommission_id)
        current = _find_external_item(items, kind=item.kind, identity=item.identity)
        if current is None or current.state == "closed":
            return "skip_closed", current or item
        if current.claim_token != item.claim_token or current.pid != item.pid:
            return "skip_in_flight", current
        if applied is True:
            outcome = ExternalClose(
                current.kind,
                current.identity,
                current.ref,
                "closed",
                f"reconciled: applied by pid {current.pid}",
                effect_id=current.effect_id,
            )
            outcome = _record_step(
                connection,
                events,
                decommission_id=decommission_id,
                project_key=project_key,
                items=items,
                outcome=outcome,
                stamp=stamp,
                effect_state="completed",
            )
            return "recorded", outcome
        if applied is None:
            outcome = ExternalClose(
                current.kind,
                current.identity,
                current.ref,
                "uncertain",
                f"{EXTERNAL_OUTCOME_UNKNOWN_DETAIL}: owner pid {current.pid} gone",
                claim_token=current.claim_token,
                claimed_at=current.claimed_at,
                pid=current.pid,
                effect_id=current.effect_id,
            )
            outcome = _record_step(
                connection,
                events,
                decommission_id=decommission_id,
                project_key=project_key,
                items=items,
                outcome=outcome,
                stamp=stamp,
                effect_state=None,
            )
            return "recorded", outcome
        ok, detail = _reprove_external_ownership(
            connection, project_key=project_key, item=current
        )
        if ok and current.kind == "channel_launch" and not channel_launch_available:
            ok, detail = False, "no channel launcher composed"
        if not ok:
            outcome = ExternalClose(
                current.kind, current.identity, current.ref, "uncertain", detail
            )
            outcome = _record_step(
                connection,
                events,
                decommission_id=decommission_id,
                project_key=project_key,
                items=items,
                outcome=ExternalClose(
                    outcome.kind,
                    outcome.identity,
                    outcome.ref,
                    outcome.state,
                    outcome.detail,
                    effect_id=current.effect_id,
                ),
                stamp=stamp,
                effect_state="failed",
            )
            return "recorded", outcome
        claimed = _claim_step(
            connection,
            decommission_id=decommission_id,
            project_key=project_key,
            items=items,
            current=current,
            token=token,
            pid=pid,
            stamp=stamp,
            ids=ids,
        )
        return "claimed", claimed


def _settle_claim(
    database: Database,
    *,
    events: EventStore,
    decommission_id: str,
    project_key: str,
    token: str,
    outcome: ExternalClose,
    stamp: str,
) -> bool:
    """Write the awaited effect's outcome ONLY if this replay's claim
    still stands; a taken-over claim journals ``claim_lost`` and writes
    nothing else, so a late completion can never mark a surface closed,
    a retirement archived, or a fence lifted for a resource another
    replay now owns. A ``closed`` outcome completes the fence row and
    applies the per-resource transition here; an ``uncertain`` outcome
    keeps the claim and the fence, because the effect may have happened."""

    with database.transaction() as connection:
        items = _read_items(connection, decommission_id)
        current = _find_external_item(
            items, kind=outcome.kind, identity=outcome.identity
        )
        if current is None or current.claim_token != token:
            events.append(
                connection,
                EventInput(
                    event_type=EXTERNAL_UNCERTAIN_EVENT,
                    aggregate_type="project_decommission",
                    aggregate_id=decommission_id,
                    payload={
                        "kind": outcome.kind,
                        "identity": outcome.identity,
                        "ref": outcome.ref,
                        "state": "uncertain",
                        "detail": EXTERNAL_CLAIM_LOST_DETAIL,
                    },
                ),
            )
            return False
        if outcome.state == "closed":
            settled = ExternalClose(
                current.kind,
                current.identity,
                current.ref,
                "closed",
                outcome.detail,
                effect_id=current.effect_id,
            )
            effect_state: str | None = "completed"
        else:
            # The call FINISHED and raised: nothing is executing any more,
            # so the claim is released for an ordinary retry, but the
            # fence row stays ``pending`` (``in_flight`` false) because
            # the effect may or may not have applied -- no new owner may
            # take the resource until a retry settles it.
            settled = ExternalClose(
                current.kind,
                current.identity,
                current.ref,
                "uncertain",
                outcome.detail,
                effect_id=current.effect_id,
            )
            effect_state = None
            if current.effect_id:
                connection.execute(
                    "UPDATE external_effects SET request_json = json_set("
                    "request_json, '$.in_flight', json('false')), "
                    "response_json = ?, updated_at = ? "
                    "WHERE effect_id = ? AND adapter = ? AND state = 'pending'",
                    (
                        json.dumps({"state": "uncertain", "detail": outcome.detail}),
                        stamp,
                        current.effect_id,
                        EXTERNAL_FENCE_ADAPTER,
                    ),
                )
        _record_step(
            connection,
            events,
            decommission_id=decommission_id,
            project_key=project_key,
            items=items,
            outcome=settled,
            stamp=stamp,
            effect_state=effect_state,
        )
        # INFRA-331 (Sol correction 91985f59): _record_step may have
        # downgraded ``settled`` from closed to uncertain when the
        # residual->closed (or intended->archived) CAS missed -- the
        # receipt item and the fence row it left are already correct;
        # nothing further here needs the corrected value.
        return True


async def close_external(
    database: Database,
    *,
    events: EventStore,
    project_key: str,
    generation: int,
    workspace_closer: _WorkspaceCloser | None,
    archive_task: Callable[[str], Awaitable[object]] | None,
    channel_launch: _ChannelLaunchCleanup | None,
    task_archived: Callable[[str], Awaitable[bool | None]] | None = None,
    now: Callable[[], datetime] | None = None,
    ids: Callable[[], str] | None = None,
    process_alive: Callable[[int], bool] | None = None,
    pid: int | None = None,
) -> DecommissionOutcome:
    """Replay every still-pending external close named by the durable
    receipt, recording each outcome. Safe to call any number of times:
    a ``closed`` entry is skipped; an ``uncertain`` or ``pending`` one is
    re-evaluated. Never called before the decommission transaction
    committed (there is no receipt to read until then).

    A stale receipt is never trusted on its own. Immediately before each
    destructive call one ``BEGIN IMMEDIATE`` re-reads the receipt,
    re-proves the step's exact current ownership on the live rows, and
    claims the step: a ``pending`` ``external_effects`` row on the exact
    resource (the fence every supported ownership writer refuses against
    via :func:`refuse_if_external_close_pending`) plus the claim fields
    on the receipt item, including this process id. The awaited effect
    runs outside any transaction. Afterwards the outcome is written only
    if the claim still stands, together with the fence-row completion
    and the per-resource transition (binding closed, retirement
    archived), so a late completion after a lost claim writes nothing.

    A step already claimed by another replay is skipped while that
    replay's process is alive or cannot be proven dead; elapsed time is
    never authority. A proven-dead owner's step is reconciled by a
    positive probe first: proven applied settles it ``closed`` with no
    call, proven not applied lets this replay take the claim over and
    execute once, and an unknown outcome leaves it ``uncertain`` and
    fenced with nothing re-executed. Rebinding or a missing
    ``channel_launch`` collaborator is recorded ``uncertain`` with no
    external call at all."""

    clock = now or _utc_now
    mint = ids or (lambda: uuid.uuid4().hex)
    alive = process_alive or _pid_alive
    own_pid = os.getpid() if pid is None else pid
    row = _existing_receipt(database, project_key, generation)
    if row is None:
        raise DecommissionRefused(
            "NOT_LIVE", f"no decommission receipt for {project_key!r}/{generation}"
        )
    decommission_id = str(row["decommission_id"])
    external = [
        ExternalClose.from_dict(item) for item in json.loads(str(row["external_json"]))
    ]

    for item in external:
        if item.state == "closed":
            continue
        token = mint()
        disposition, current = _reprove_and_claim(
            database,
            events=events,
            decommission_id=decommission_id,
            project_key=project_key,
            item=item,
            token=token,
            pid=own_pid,
            at=clock(),
            ids=mint,
            process_alive=alive,
            channel_launch_available=channel_launch is not None,
        )
        if disposition == "reconcile":
            applied = await _probe_effect(
                current, workspace_closer=workspace_closer, task_archived=task_archived
            )
            disposition, current = _takeover_or_settle(
                database,
                events=events,
                decommission_id=decommission_id,
                project_key=project_key,
                item=current,
                applied=applied,
                token=token,
                pid=own_pid,
                at=clock(),
                ids=mint,
                channel_launch_available=channel_launch is not None,
            )
        if disposition != "claimed":
            continue

        try:
            if current.kind == "cmux_surface":
                if workspace_closer is None:
                    raise RuntimeError("no cmux control port composed")
                await workspace_closer.close_workspace(current.ref)
            elif is_reviewer_task_external_close_kind(current.kind):
                if archive_task is None:
                    raise RuntimeError("no Sol task archiver composed")
                await archive_task(current.ref)
            elif current.kind == "channel_launch":
                if channel_launch is None:
                    raise RuntimeError("no channel launcher composed")
                channel_launch.cleanup(current.ref)
            outcome = ExternalClose(
                current.kind, current.identity, current.ref, "closed"
            )
        except Exception as error:  # honest partial failure, never a raise
            outcome = ExternalClose(
                current.kind,
                current.identity,
                current.ref,
                "uncertain",
                str(error)[:200],
            )
        _settle_claim(
            database,
            events=events,
            decommission_id=decommission_id,
            project_key=project_key,
            token=token,
            outcome=outcome,
            stamp=clock().isoformat(),
        )

    with database.transaction() as connection:
        final_items = _read_items(connection, decommission_id)
        state = (
            "closed"
            if all(entry.state == "closed" for entry in final_items)
            else "partial"
        )
        connection.execute(
            "UPDATE project_decommissions SET state = ?, updated_at = ? "
            "WHERE decommission_id = ?",
            (state, clock().isoformat(), decommission_id),
        )
    refreshed = _existing_receipt(database, project_key, generation)
    return _outcome_from_receipt(refreshed, "decommissioned")
