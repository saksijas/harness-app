"""INFRA-302 (reopened): the FAILED-LAUNCH RESEAT owner-scoped repair.

A FAILED-LAUNCH RESEAT recovers a current project cell whose FIRST
assignment was never acknowledged and which holds no child, packet,
Candidate, or Review work, when its seat's profile has gone durably
Fable-capped. It is deliberately NOT a handoff: the handoff/permit
machinery (``cells.ProjectCellService.prepare_takeover`` /
``rotate`` / ``_finalize_transfer``) protects TRANSFERRED
IMPLEMENTATION CUSTODY -- this seat never had any. Live incident
INFRA-323 (operator correction 2026-09-13): a brand-new Builder cell
was launched on a profile that turned out to be capped for a week,
before it ever started real work.

This module is the durable authority the transition runs under --
staged replacement seat recognition, the atomic ownership transfer,
the assignment successor, and the post-confirmation retirement all
key on the ``failed_launch_reseats`` row (migration 0096) alone, so
every phase is replayable from it and no synthetic handoff, permit,
or raw custody edit is ever needed.

Sol correction f43f4cad (reviewed commit 4f7cb16): every durable
authorization predicate -- live cell/session/lane, the exactly-one
active worker binding at the recorded generation, the single
published first assignment, an unreleased matching replay hold, zero
custody, the claim/lease identities, the incumbent's durable cap, the
replacement's continued eligibility (unleased, unclaimed by another
live reseat, fresh ``available`` capacity), and the host-wide rotation
exclusion -- lives in exactly ONE place, :meth:`FailedLaunchReseat.
_prove_authorized`. ``_stage_fresh`` calls it to discover and record
those identities; every retry re-calls it, with the row's own
recorded identities as ``expected``, before ever re-asking
``seater.stage``; and the transfer transaction calls it AGAIN, first,
before ``cells.transfer_failed_launch_in`` -- because the seat-stage
call is awaited, and only a live re-proof taken after that await (or
after a prior call left the row staged for an arbitrary retry window)
is trustworthy. Any drift refuses ``IDENTITY_DRIFT:<field>`` (or the
predicate's own reason code) with the incumbent's ownership and the
staged replacement's publication untouched.

``FailedLaunchReseat.run`` advances as far as it safely can on every
call and reports the phase reached:

* ``staged`` -- the row is durably staged and the replacement's cmux
  seat has been asked for (or already has); the seat may not yet be
  proven (``SEAT_NOT_PROVEN`` in ``detail``), or the seat call itself
  may have failed -- either way a rerun retries.
* ``transferred`` / ``awaiting_ack`` -- ownership has moved, the
  predecessor packet is superseded, and its successor is published,
  but the successor is not yet acknowledged by the replacement.
* ``retirement_pending`` -- the successor is acknowledged and
  ownership has moved, but the incumbent's workspace close is not yet
  confirmed (``close_retired`` returned ``False``, mirroring the real
  ``CmuxLeadSeater`` port); the row stays ``transferred`` and a rerun
  retries the close.
* ``completed`` -- the successor was acknowledged and the incumbent
  has been retired.
* ``already_completed`` -- a prior call already finished this reseat
  (or a concurrent call's completion CAS won the race), zero writes.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol
from uuid import UUID

from hermes_orchestrator import lane_intent
from hermes_orchestrator.cells import (
    DEVELOPMENT_LANE,
    LeadRunner,
    ProjectCell,
    ProjectCellService,
    RotationBlocked,
)
from hermes_orchestrator.cmux_surfaces import (
    CmuxBinding,
    CmuxSurfaceBindings,
    classic_resume_command,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_assignments import LeadAssignment, LeadAssignments
from hermes_orchestrator.system_winddown import execution_allowed, system_hold
from hermes_orchestrator.target_contract import composed_packet_complete
from hermes_orchestrator.writer_roles import (
    BUILDER_WRITER,
    canonical_writer_role,
)


class ReseatRefused(Exception):
    """A durable predicate failed before any write in the refusing call.

    Pattern: ``assignment_supersede.SupersedeRefused``. The caller's
    transaction (if any was open) rolls back with zero effect.
    """

    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(f"{reason_code}: {detail}")
        self.reason_code = reason_code
        self.detail = detail


@dataclass(frozen=True, slots=True)
class ReseatOutcome:
    """The phase one :meth:`FailedLaunchReseat.run` call reached."""

    kind: Literal[
        "staged",
        "transferred",
        "awaiting_ack",
        "retirement_pending",
        "completed",
        "already_completed",
    ]
    reseat_id: str
    cell_id: str
    incumbent_session_id: str
    replacement_session_id: str
    replacement_profile_alias: str
    successor_assignment_id: str | None
    detail: str


class ReplacementSelector(Protocol):
    """Satisfied by :class:`hermes_orchestrator.profiles.ProfilePool`."""

    last_refusal: str | None

    def eligible_replacements(
        self,
        project_key: str,
        exclude_alias: str,
        *,
        lane_role: str = DEVELOPMENT_LANE,
        own_reservations: frozenset[str] = frozenset(),
    ) -> tuple[str, ...]: ...

    def durable_cap_refusal(
        self, alias: str, now: datetime | None = None
    ) -> str | None: ...


class ReseatSeater(Protocol):
    """Satisfied by :class:`hermes_orchestrator.cmux_surfaces.CmuxLeadSeater`."""

    async def stage(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        issue_id: str | None = None,
        classic_command: str | None = None,
        lane_role: str = DEVELOPMENT_LANE,
    ) -> CmuxBinding | None: ...

    async def close_retired(self, retired: CmuxBinding) -> bool: ...

    async def relabel_promoted(self, promoted: CmuxBinding) -> None:
        """INFRA-281 pre-submit critique: declared here, next
        to ``close_retired``, only so this protocol stays a faithful
        structural subset of ``lead_rotation.SeatEnsurer`` (which
        requires it) -- a failed-launch reseat never itself promotes a
        staged visible-takeover replacement, so nothing here calls it;
        the default body is a genuine no-op."""


def _identity_drift(field: str, detail: str) -> ReseatRefused:
    return ReseatRefused(f"IDENTITY_DRIFT:{field}", detail)


def _custody_present(what: str, detail: str) -> ReseatRefused:
    return ReseatRefused(f"CUSTODY_PRESENT:{what}", detail)


@dataclass(frozen=True, slots=True)
class _Recorded:
    """A live row's own recorded identities: what ``_prove_authorized``
    re-proves against on every retry and inside the transfer
    transaction, so drift refuses instead of being silently adopted."""

    incumbent_profile_alias: str
    incumbent_generation: int
    assignment_id: str
    work_claim_id: str | None
    worktree_lease_id: str | None
    replacement_profile_alias: str
    # INFRA-328 (Sol correction 0b2b8c29, packet C04): failed-incumbent-
    # only extras. ``profile_alias`` is retained for parity with the
    # packet fields above, but is never itself separately re-compared
    # -- it is transitively pinned already: the packet's live profile
    # is checked absolutely against the incumbent's live bound profile
    # on every call, and that live bound profile is itself already
    # drift-checked against ``incumbent_profile_alias`` above.
    # ``seat_generation``/``package_hash`` (the packet's OWN recorded
    # columns, distinct from ``incumbent_generation``/the seat's bound
    # package) ARE separately re-compared, since a packet column can
    # drift independent of the cell/binding identity. ``failed_
    # session_id`` is non-``None`` only when this row was proven under
    # the strict failed-incumbent predicate -- it pins that
    # classification so it can never silently soften on a later call.
    profile_alias: str
    seat_generation: int | None
    package_hash: str | None
    failed_session_id: str | None


@dataclass(frozen=True, slots=True)
class _Proof:
    """Every identity :meth:`FailedLaunchReseat._prove_authorized`
    re-proved live, on the caller's own connection -- fresh enough to
    stage, retry, or transfer against."""

    project_key: str
    issue_id: str
    cell_state: str
    lane_role: str
    incumbent_failed: bool
    incumbent_profile_alias: str
    incumbent_generation: int
    assignment_id: str
    work_claim_id: str | None
    worktree_lease_id: str | None
    package_hash: str | None
    # INFRA-328 (Sol correction 0b2b8c29): the packet's OWN recorded
    # seat generation, carried through so ``_stage_fresh`` can journal
    # it into the durable ``failed_launch_reseat.staged`` event payload
    # for a FAILED incumbent -- no schema column exists for it, exactly
    # like ``incumbent_failed`` itself.
    assignment_seat_generation: int | None
    capped_until: str | None
    replacement_profile_alias: str
    replacement_observation_id: int


class FailedLaunchReseat:
    """Run (and resume) one FAILED-LAUNCH RESEAT, keyed on its durable row."""

    def __init__(
        self,
        database: Database,
        *,
        events: EventStore,
        cells: ProjectCellService,
        profiles: ReplacementSelector,
        assignments: LeadAssignments,
        seater: ReseatSeater,
        bindings: CmuxSurfaceBindings,
        runner: LeadRunner | None = None,
        now: Callable[[], datetime] | None = None,
        replacement_session_ids: Callable[[], UUID] | None = None,
        reseat_ids: Callable[[], str] | None = None,
    ) -> None:
        self._database = database
        self._events = events
        self._cells = cells
        self._profiles = profiles
        self._assignments = assignments
        self._seater = seater
        self._bindings = bindings
        self._runner = runner
        self._now = now or (lambda: datetime.now(UTC))
        self._replacement_session_ids = replacement_session_ids or uuid.uuid4
        self._reseat_ids = reseat_ids or (lambda: uuid.uuid4().hex)
        self._last_seat_failure: str | None = None

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    async def run(
        self,
        *,
        cell_id: str,
        incumbent_session_id: str,
        replacement_alias: str | None = None,
    ) -> ReseatOutcome:
        row = self._read_row(cell_id)
        if row is not None and str(row["state"]) == "completed":
            return self._row_outcome(
                "already_completed",
                row,
                detail=f"reseat {row['reseat_id']} already completed",
            )

        live = (
            row
            if row is not None and str(row["state"]) in ("staged", "transferred")
            else None
        )
        if live is not None:
            if str(live["incumbent_session_id"]) != incumbent_session_id:
                raise _identity_drift(
                    "incumbent_session",
                    f"reseat {live['reseat_id']!r} names incumbent "
                    f"{live['incumbent_session_id']!r}, not "
                    f"{incumbent_session_id!r}",
                )
            row = live
        else:
            row = self._stage_fresh(cell_id, incumbent_session_id, replacement_alias)

        if str(row["state"]) == "staged":
            # Re-prove every predicate, fresh, before EVERY seat-stage
            # attempt -- a resumed call may follow an arbitrarily long
            # staged window (P4/P3: a started child, a drifted claim or
            # lease, a replacement gone ineligible, or an intervening
            # rotation must all refuse here rather than be silently
            # carried into a transfer).
            recorded = self._recorded_from_row(row)
            with self._database.transaction() as connection:
                self._prove_authorized(
                    connection,
                    cell_id=cell_id,
                    incumbent_session_id=incumbent_session_id,
                    expected=recorded,
                    reseat_id=str(row["reseat_id"]),
                )
            binding = await self._call_seat_stage(row)
            if binding is None:
                return self._row_outcome(
                    "staged",
                    row,
                    detail=(
                        "the replacement's cmux seat could not be staged; "
                        "a rerun will retry"
                        + (
                            f" ({self._last_seat_failure})"
                            if self._last_seat_failure
                            else ""
                        )
                    ),
                )
            self._persist_staged_binding_id(row, binding.binding_id)
            row = self._read_row(cell_id)
            assert row is not None
            proven = self._bindings.lead_seat_for(
                cell_id, str(row["replacement_session_id"])
            )
            if (
                proven is None
                or proven.binding_id != str(row["staged_binding_id"])
                or proven.profile_alias != str(row["replacement_profile_alias"])
            ):
                return self._row_outcome(
                    "staged",
                    row,
                    detail=(
                        "SEAT_NOT_PROVEN: the staged replacement seat is not "
                        "yet recognized as this cell's replacement"
                    ),
                )
            row = self._transfer(row)

        if str(row["state"]) == "transferred":
            return await self._confirm(row)

        raise AssertionError(f"unreachable failed_launch_reseat state {row['state']!r}")

    # ------------------------------------------------------------------
    # Durable row helpers
    # ------------------------------------------------------------------

    def _read_row(self, cell_id: str) -> sqlite3.Row | None:
        return self._database.execute(
            "SELECT * FROM failed_launch_reseats WHERE cell_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (cell_id,),
        ).fetchone()

    def _staged_event_payload(self, reseat_id: str) -> dict[str, object] | None:
        """The durable ``failed_launch_reseat.staged`` event's own
        payload for this row -- the only durable carrier for the
        fields below (no schema column exists for any of them).
        ``None`` for a reseat with no such event (never happens for a
        real row, but keeps every reader below total)."""

        row = self._database.execute(
            "SELECT payload_json FROM events WHERE aggregate_type = "
            "'failed_launch_reseat' AND aggregate_id = ? "
            "AND event_type = 'failed_launch_reseat.staged' "
            "ORDER BY sequence DESC LIMIT 1",
            (reseat_id,),
        ).fetchone()
        if row is None:
            return None
        payload = json.loads(str(row["payload_json"]))
        return payload if isinstance(payload, dict) else None

    def _incumbent_failed_for_reseat(self, reseat_id: str) -> bool:
        """INFRA-328: whether this reseat's incumbent was already
        ``failed`` at staging time. ``False`` for any row staged before
        this packet landed, which never wrote the field -- exactly the
        historical, live-incumbent behavior."""

        payload = self._staged_event_payload(reseat_id)
        if payload is None:
            return False
        return bool(payload.get("incumbent_failed", False))

    def _failed_identity_from_reseat(self, reseat_id: str) -> dict[str, object] | None:
        """INFRA-328 (Sol correction 0b2b8c29, packet C04): the failed-
        incumbent-only identity extras the staged event recorded -- the
        packet's own ``seat_generation`` at proof time and the
        incumbent session proven failed -- read back exactly like
        :meth:`_incumbent_failed_for_reseat` reads ``incumbent_failed``.
        ``None`` for any row staged before this packet landed, or
        staged for a live (non-failed) incumbent -- neither ever wrote
        it, so :meth:`_prove_authorized`'s drift-from-staged checks
        simply do not run for either, exactly the historical behavior."""

        payload = self._staged_event_payload(reseat_id)
        if payload is None:
            return None
        identity = payload.get("failed_identity")
        return identity if isinstance(identity, dict) else None

    def _row_outcome(
        self, kind: str, row: sqlite3.Row, *, detail: str
    ) -> ReseatOutcome:
        if self._incumbent_failed_for_reseat(str(row["reseat_id"])):
            detail = f"{detail} (incumbent_failed=true)"
        return ReseatOutcome(
            kind=kind,  # type: ignore[arg-type]
            reseat_id=str(row["reseat_id"]),
            cell_id=str(row["cell_id"]),
            incumbent_session_id=str(row["incumbent_session_id"]),
            replacement_session_id=str(row["replacement_session_id"]),
            replacement_profile_alias=str(row["replacement_profile_alias"]),
            successor_assignment_id=(
                None
                if row["successor_assignment_id"] is None
                else str(row["successor_assignment_id"])
            ),
            detail=detail,
        )

    def _recorded_from_row(self, row: sqlite3.Row) -> _Recorded:
        failed_identity = self._failed_identity_from_reseat(str(row["reseat_id"]))
        return _Recorded(
            incumbent_profile_alias=str(row["incumbent_profile_alias"]),
            incumbent_generation=int(row["incumbent_generation"]),
            assignment_id=str(row["assignment_id"]),
            work_claim_id=(
                None if row["work_claim_id"] is None else str(row["work_claim_id"])
            ),
            worktree_lease_id=(
                None
                if row["worktree_lease_id"] is None
                else str(row["worktree_lease_id"])
            ),
            replacement_profile_alias=str(row["replacement_profile_alias"]),
            # INFRA-328: ``profile_alias`` mirrors the incumbent's own
            # recorded profile (see ``_Recorded``'s docstring for why no
            # separate comparison is needed); ``package_hash`` is the
            # ORIGINAL predecessor packet's package -- this row's own
            # ``package_hash`` column, valid while 'staged' and at the
            # very start of ``_transfer`` (before its UPDATE repurposes
            # the column for the SUCCESSOR's package).
            profile_alias=str(row["incumbent_profile_alias"]),
            seat_generation=(
                None
                if failed_identity is None
                or failed_identity.get("seat_generation") is None
                else int(failed_identity["seat_generation"])  # type: ignore[arg-type]
            ),
            package_hash=(
                None if row["package_hash"] is None else str(row["package_hash"])
            ),
            failed_session_id=(
                None
                if failed_identity is None
                or failed_identity.get("session_id") is None
                else str(failed_identity["session_id"])  # type: ignore[arg-type]
            ),
        )

    def _persist_staged_binding_id(self, row: sqlite3.Row, binding_id: str) -> None:
        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE failed_launch_reseats SET staged_binding_id = ?, "
                "updated_at = ? WHERE reseat_id = ? AND state = 'staged'",
                (binding_id, stamp, str(row["reseat_id"])),
            )

    def _packages_managed(self) -> bool:
        """Whether the wired ``cells`` collaborator binds seat packages
        at all -- the same fact ``_transfer``'s frozen-package preflight
        needs, and ``_prove_authorized``'s failed-incumbent package
        proof (P1 correction 0b2b8c29) needs too, from one shared
        source of truth. "package-managed" is the cells owner's public
        read-only property when exposed, falling back to the private
        attribute for a not-yet-upgraded ``ProjectCellService`` double."""

        return bool(
            getattr(
                self._cells,
                "packages_managed",
                getattr(self._cells, "_packages", None) is not None,
            )
        )

    # ------------------------------------------------------------------
    # The ONE shared authorization predicate
    # ------------------------------------------------------------------

    def _prove_authorized(
        self,
        connection: sqlite3.Connection,
        *,
        cell_id: str,
        incumbent_session_id: str,
        expected: _Recorded | None,
        reseat_id: str | None = None,
        replacement_alias: str | None = None,
        now_dt: datetime | None = None,
    ) -> _Proof:
        """Re-prove every live authorization predicate on ``connection``
        and return the exact identities to record or transfer against.

        ``expected is None`` -- :meth:`_stage_fresh`'s discovery call:
        no reseat row exists yet, so the replacement is SELECTED here
        (``REPLACEMENT_AMBIGUOUS`` / ``REPLACEMENT_MISMATCH`` included)
        and every discovered identity is simply returned.

        ``expected`` given -- every retry before re-calling
        ``seater.stage``, and the FIRST thing inside the transfer
        transaction: the row's own recorded incumbent profile/
        generation, assignment id, claim, lease, and replacement
        profile are re-discovered live and compared field-by-field;
        any difference refuses ``IDENTITY_DRIFT:<field>`` instead of
        silently adopting the new identity. ``reseat_id`` names the
        row itself so the "no OTHER live reseat" check excludes it.

        The custody, incumbent-cap, replacement-eligibility, and
        host-wide rotation predicates run identically either way --
        there is exactly one copy of this logic, never a diverging
        duplicate between fresh staging and a resumed retry.
        """

        now_dt = now_dt or self._now()

        cell = connection.execute(
            "SELECT project_key, state, session_id, profile_alias, lane_role "
            "FROM project_cells WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()
        if (
            cell is None
            or str(cell["state"]) not in ("starting", "active", "failed")
            or str(cell["lane_role"]) != DEVELOPMENT_LANE
        ):
            raise _identity_drift(
                "cell", f"cell {cell_id!r} is not a live development cell"
            )
        if (
            cell["session_id"] is None
            or str(cell["session_id"]) != incumbent_session_id
        ):
            raise ReseatRefused(
                "SESSION_MISMATCH",
                f"cell {cell_id!r} is bound to {cell['session_id']!r}, "
                f"not {incumbent_session_id!r}",
            )
        project_key = str(cell["project_key"])
        incumbent_profile = str(cell["profile_alias"])
        cell_state = str(cell["state"])
        lane_role = str(cell["lane_role"])
        # INFRA-328: a FAILED incumbent (start-failed before it ever
        # confirmed) is acceptable ONLY under the extra proof this
        # branch adds below -- a live ("starting"/"active") incumbent
        # keeps every rule exactly as it already was.
        incumbent_failed = cell_state == "failed"
        if (
            expected is not None
            and incumbent_profile != expected.incumbent_profile_alias
        ):
            raise _identity_drift(
                "cell",
                f"cell {cell_id!r} no longer names the staged reseat's "
                "incumbent identity",
            )

        start_failed_reason: str | None = None
        if incumbent_failed:
            # INFRA-328: the cell must have failed BEFORE it ever
            # confirmed -- durable proof is its own
            # ``project_cell.start_failed`` event, never an inference
            # from the cell's current column values alone. The
            # recorded ``reason`` (``subscription_limit`` for a
            # provider-capacity start failure, ``unconfirmed`` for the
            # ordinary retry-amplification case) feeds the capacity
            # predicate below.
            start_failed_row = connection.execute(
                "SELECT payload_json FROM events WHERE aggregate_type = "
                "'project_cell' AND aggregate_id = ? "
                "AND event_type = 'project_cell.start_failed' "
                "ORDER BY sequence DESC LIMIT 1",
                (cell_id,),
            ).fetchone()
            if start_failed_row is None:
                raise ReseatRefused(
                    "INCUMBENT_NOT_START_FAILED",
                    f"cell {cell_id!r} is failed but carries no durable "
                    "project_cell.start_failed event proving it failed "
                    "before it ever confirmed",
                )
            payload = json.loads(str(start_failed_row["payload_json"]))
            start_failed_reason = (
                None if payload.get("reason") is None else str(payload["reason"])
            )

        if incumbent_failed:
            # INFRA-328: the incumbent never acquired process custody,
            # so its worker binding may be ``active`` (a reconciler
            # has not retired it yet) OR already ``retired`` (the
            # ordinary post-failure/reconciler path) -- either is
            # accepted and its generation recorded either way. A
            # DIFFERENT session holding the cell's one active binding
            # is never this incumbent's own binding and always refuses.
            binding = connection.execute(
                "SELECT generation, profile_alias, state FROM "
                "worker_bindings WHERE cell_id = ? AND session_id = ? "
                "ORDER BY generation DESC LIMIT 1",
                (cell_id, incumbent_session_id),
            ).fetchone()
            if (
                binding is None
                or str(binding["profile_alias"]) != incumbent_profile
                or str(binding["state"]) not in ("active", "retired")
            ):
                raise _identity_drift(
                    "binding",
                    f"cell {cell_id!r} has no active-or-retired worker "
                    f"binding for session {incumbent_session_id!r} at "
                    f"profile {incumbent_profile!r}",
                )
            other_active = connection.execute(
                "SELECT 1 FROM worker_bindings WHERE cell_id = ? "
                "AND state = 'active' AND session_id != ?",
                (cell_id, incumbent_session_id),
            ).fetchone()
            if other_active is not None:
                raise _identity_drift(
                    "binding",
                    f"cell {cell_id!r} has a different session's active "
                    "worker binding",
                )
        else:
            binding = connection.execute(
                "SELECT generation, profile_alias FROM worker_bindings "
                "WHERE cell_id = ? AND state = 'active' AND session_id = ?",
                (cell_id, incumbent_session_id),
            ).fetchone()
            if binding is None or str(binding["profile_alias"]) != incumbent_profile:
                raise _identity_drift(
                    "binding",
                    f"cell {cell_id!r} has no active worker binding for "
                    f"session {incumbent_session_id!r} at profile "
                    f"{incumbent_profile!r}",
                )
        incumbent_generation = int(binding["generation"])
        if (
            expected is not None
            and incumbent_generation != expected.incumbent_generation
        ):
            raise _identity_drift(
                "binding",
                f"cell {cell_id!r} no longer carries the staged reseat's "
                "incumbent worker binding",
            )

        assignments = connection.execute(
            "SELECT * FROM lead_assignments WHERE cell_id = ? "
            "AND session_id = ? AND state != 'superseded'",
            (cell_id, incumbent_session_id),
        ).fetchall()
        if not assignments:
            raise ReseatRefused(
                "NO_FIRST_ASSIGNMENT",
                f"cell {cell_id!r} has no live assignment for session "
                f"{incumbent_session_id!r}",
            )
        if len(assignments) > 1:
            raise ReseatRefused(
                "MULTIPLE_ASSIGNMENTS",
                f"cell {cell_id!r} carries more than one live assignment "
                f"for session {incumbent_session_id!r}",
            )
        assignment = assignments[0]
        if str(assignment["state"]) != "published":
            raise ReseatRefused(
                "ASSIGNMENT_ACKNOWLEDGED",
                f"assignment {assignment['assignment_id']!r} is "
                f"{assignment['state']!r}, not published",
            )
        assignment_id = str(assignment["assignment_id"])
        if expected is not None and assignment_id != expected.assignment_id:
            raise _identity_drift(
                "assignment",
                f"cell {cell_id!r}'s live first assignment no longer "
                f"matches the staged reseat's {expected.assignment_id!r}",
            )
        issue_id = str(assignment["issue_id"])
        work_claim_id = assignment["work_claim_id"]
        worktree_lease_id = assignment["worktree_lease_id"]
        package_hash = assignment["package_hash"]
        # INFRA-328 (Sol correction 0b2b8c29, packet C04): the packet's
        # OWN recorded profile/generation/package -- never read before
        # this correction -- extracted here, unconditionally, so a
        # failed incumbent's strict proof below (and ``_stage_fresh``'s
        # durable record of it) always sees the exact live packet
        # columns rather than an inference.
        assignment_profile_alias = str(assignment["profile_alias"])
        assignment_seat_generation = (
            None
            if assignment["seat_generation"] is None
            else int(assignment["seat_generation"])
        )
        assignment_package_hash = (
            None if package_hash is None else str(package_hash)
        )

        hold = connection.execute(
            "SELECT * FROM assignment_replay_holds WHERE assignment_id = ?",
            (assignment_id,),
        ).fetchone()
        if hold is not None and (
            hold["released_at"] is not None
            or str(hold["project_key"]) != project_key
            or str(hold["issue_id"]) != issue_id
            or str(hold["session_id"]) != incumbent_session_id
        ):
            raise _identity_drift(
                "hold",
                f"replay hold on {assignment_id!r} does not name this "
                "live, unreleased assignment",
            )

        if lane_intent._active_children(
            self._database, cell_id, incumbent_session_id
        ):
            raise _custody_present(
                "children",
                f"cell {cell_id!r} has an active managed child or a "
                "reserved subagent packet",
            )
        if (
            connection.execute(
                "SELECT 1 FROM candidate_provenance WHERE project_key = ? "
                "AND issue_id = ? LIMIT 1",
                (project_key, issue_id),
            ).fetchone()
            is not None
        ):
            raise _custody_present(
                "candidate", f"issue {issue_id!r} already has a recorded candidate"
            )
        if (
            connection.execute(
                "SELECT 1 FROM reviews WHERE issue_id = ? LIMIT 1", (issue_id,)
            ).fetchone()
            is not None
        ):
            raise _custody_present(
                "review", f"issue {issue_id!r} already has a recorded review"
            )
        if (
            connection.execute(
                "SELECT 1 FROM lead_terminal_wakes WHERE issue_id = ? LIMIT 1",
                (issue_id,),
            ).fetchone()
            is not None
        ):
            raise _custody_present(
                "wake", f"issue {issue_id!r} already has a recorded wake"
            )

        if incumbent_failed:
            # INFRA-328: "zero custody" above is issue/session-scoped
            # (children, packet, Candidate, Review, wake); a failed
            # incumbent must ALSO prove zero PROCESS custody -- no
            # ledger evidence a process for this exact incumbent
            # session is (or still looks) alive. Both checks are
            # scoped to the incumbent's OWN session, never "any session
            # for this cell", so a replacement's own staged seat (which
            # legitimately becomes this cell's active lead binding, and
            # may record its own ``managed_launches``/
            # ``channel_registrations`` rows, once staging succeeds)
            # never trips them on a retry or at transfer.
            #
            # * a ``managed_launches`` row for the incumbent's own
            #   (cell, session) whose session still carries an ACTIVE
            #   ``channel_registrations`` row -- a launch was attempted
            #   AND its channel is still live, i.e. a process really is
            #   (or still claims to be) running.
            # * an ACTIVE ``cmux_surface_bindings`` lead seat bound to
            #   the incumbent's own session -- a visible workspace is
            #   still up for it.
            if (
                connection.execute(
                    "SELECT 1 FROM managed_launches ml "
                    "JOIN channel_registrations cr "
                    "ON cr.session_id = ml.session_id "
                    "AND cr.state = 'active' "
                    "WHERE ml.cell_id = ? AND ml.session_id = ? LIMIT 1",
                    (cell_id, incumbent_session_id),
                ).fetchone()
                is not None
            ):
                raise _custody_present(
                    "process",
                    f"cell {cell_id!r}'s incumbent session "
                    f"{incumbent_session_id!r} still has an active "
                    "channel registration for a recorded managed launch",
                )
            if (
                connection.execute(
                    "SELECT 1 FROM cmux_surface_bindings WHERE cell_id = ? "
                    "AND role = 'lead' AND state = 'active' "
                    "AND session_id = ? LIMIT 1",
                    (cell_id, incumbent_session_id),
                ).fetchone()
                is not None
            ):
                raise _custody_present(
                    "process",
                    f"cell {cell_id!r}'s incumbent session "
                    f"{incumbent_session_id!r} still holds an active "
                    "lead cmux seat",
                )

            # Sol correction 0b2b8c29 (reviewed commit cb06f21, packet
            # C04): the new failed-incumbent-only EXACT-IDENTITY
            # contract. A live incumbent keeps every rule exactly as it
            # already was -- claim/lease are validated only when
            # non-NULL (below), and its packet's own profile/
            # generation/package are never compared here at all. A
            # FAILED incumbent's never-launched packet is required to
            # carry the FULL composed identity instead: non-NULL claim
            # and lease pointers (the ordinary claim/lease validity
            # checks below still run on top of this), a profile
            # matching the incumbent's own bound profile, a seat
            # generation matching the incumbent's own proven worker-
            # binding generation, and -- when this service binds seat
            # packages at all -- a package matching exactly what
            # ``seat_package_bindings`` bound for (cell, that
            # generation), never a NULL package. Every one of these is
            # an ABSOLUTE check against what is proven live on THIS
            # call -- staging, every retry, and the first statement of
            # the transfer transaction all call this same method, so
            # there is no separate "was it true when staged" gap to
            # exploit. ``expected.seat_generation``/``package_hash``
            # ALSO catch the packet's own columns drifting away from
            # what was proven at staging even when the fresh absolute
            # check alone would not (a legacy row is unaffected: see
            # ``_failed_identity_from_reseat``).
            if work_claim_id is None:
                raise _identity_drift(
                    "claim",
                    f"cell {cell_id!r}'s failed incumbent's first "
                    "assignment names no work claim; a failed "
                    "incumbent's packet must carry its exact original "
                    "claim",
                )
            if worktree_lease_id is None:
                raise _identity_drift(
                    "lease",
                    f"cell {cell_id!r}'s failed incumbent's first "
                    "assignment names no worktree lease; a failed "
                    "incumbent's packet must carry its exact original "
                    "lease",
                )
            if assignment_profile_alias != incumbent_profile:
                raise _identity_drift(
                    "profile",
                    f"cell {cell_id!r}'s failed incumbent's first "
                    f"assignment names profile "
                    f"{assignment_profile_alias!r}, not its own bound "
                    f"profile {incumbent_profile!r}",
                )
            # Sol correction a7fdf5ae (reviewed commit f34b268): a
            # NULL ``assignment_seat_generation`` used to be treated as
            # "nothing to compare" and pass unconditionally -- exactly
            # the gap Sol probed. ``seat_generation`` is only ever
            # written onto a packet by a package-managed dispatch (see
            # ``ProjectCellService``'s own publish call: ``seat_
            # generation=None if bound is None else bound.generation``)
            # -- an ordinary, non-package-managed cell's packet legally
            # carries no generation at all, exactly like its package
            # hash, and that shape is preserved unchanged below. But
            # when THIS service manages packages, a live failed
            # incumbent's packet is expected to carry the exact
            # generation its dispatch bound, mirroring the package-hash
            # proof immediately below -- so a package-managed packet's
            # MISSING generation is now proof of evidence loss, not an
            # innocent legacy shape, and refuses outright rather than
            # being recovered from anything else live (the currently
            # selected worker binding's own generation, or the
            # successor's recomposed packet at transfer -- either would
            # let the exact drift Sol probed silently pass by re-
            # deriving a number from elsewhere and comparing it to
            # itself). A durable ``assignment.published`` event for
            # this exact assignment id does carry its original ``seat_
            # generation`` in its payload, but this predicate
            # deliberately does not read it back as a substitute: this
            # packet's own live ``seat_generation`` column is the one
            # and only fact this method re-proves on every call
            # (staging, every retry, and the transfer transaction's
            # first statement alike, per the module docstring), and
            # falling back to history here would mean a corrupted or
            # truncated live column could still be "recovered" into a
            # pass -- exactly the fail-open gap this correction closes.
            # So, once package-managed: no evidence, no reseat.
            if assignment_seat_generation is not None:
                if assignment_seat_generation != incumbent_generation:
                    raise _identity_drift(
                        "generation",
                        f"cell {cell_id!r}'s failed incumbent's first "
                        "assignment was composed against seat generation "
                        f"{assignment_seat_generation}, not its own bound "
                        f"generation {incumbent_generation}",
                    )
            elif self._packages_managed():
                raise _identity_drift(
                    "generation",
                    f"cell {cell_id!r} is package-managed but its "
                    "failed incumbent's first assignment names no seat "
                    "generation; a failed incumbent's packet must "
                    "carry its exact original generation",
                )
            bound_package_row = connection.execute(
                "SELECT content_hash FROM seat_package_bindings "
                "WHERE seat_id = ? AND generation = ?",
                (cell_id, incumbent_generation),
            ).fetchone()
            bound_package_hash = (
                None
                if bound_package_row is None
                else str(bound_package_row["content_hash"])
            )
            if assignment_package_hash is not None:
                if assignment_package_hash != bound_package_hash:
                    raise _identity_drift(
                        "package",
                        f"cell {cell_id!r}'s failed incumbent's first "
                        f"assignment names package "
                        f"{assignment_package_hash!r}, not the package "
                        f"bound to its own seat generation "
                        f"{incumbent_generation}",
                    )
            elif self._packages_managed():
                raise _identity_drift(
                    "package",
                    f"cell {cell_id!r} is package-managed but its "
                    "failed incumbent's first assignment names no "
                    "package",
                )
            if expected is not None and expected.failed_session_id is not None:
                if expected.seat_generation != assignment_seat_generation:
                    raise _identity_drift(
                        "generation",
                        f"cell {cell_id!r}'s failed incumbent's first "
                        "assignment's seat generation drifted from the "
                        f"staged reseat's {expected.seat_generation!r}",
                    )
                if expected.package_hash != assignment_package_hash:
                    raise _identity_drift(
                        "package",
                        f"cell {cell_id!r}'s failed incumbent's first "
                        "assignment's package drifted from the staged "
                        f"reseat's {expected.package_hash!r}",
                    )
        elif expected is not None and expected.failed_session_id is not None:
            # This row was proven and staged as a FAILED incumbent --
            # that classification must never silently soften to the
            # weaker live-incumbent rules just because the cell's state
            # column changed underfoot between staging and this call.
            raise _identity_drift(
                "cell",
                f"reseat for cell {cell_id!r} was staged as a failed "
                "incumbent but the incumbent is no longer failed",
            )

        recorded_claim = (
            None if work_claim_id is None else str(work_claim_id)
        )
        if expected is not None and recorded_claim != expected.work_claim_id:
            raise _identity_drift(
                "claim",
                f"cell {cell_id!r}'s live first assignment no longer "
                f"names the staged reseat's work claim "
                f"{expected.work_claim_id!r}",
            )
        if work_claim_id is not None:
            claim = connection.execute(
                "SELECT cell_id, project_key, issue_id, role, state "
                "FROM work_claims WHERE claim_id = ?",
                (str(work_claim_id),),
            ).fetchone()
            if (
                claim is None
                or str(claim["state"]) != "active"
                or str(claim["cell_id"]) != cell_id
                or str(claim["project_key"]) != project_key
                or str(claim["issue_id"]) != issue_id
                or str(claim["role"]) != DEVELOPMENT_LANE
            ):
                raise _identity_drift(
                    "claim",
                    f"work claim {work_claim_id!r} is not an active "
                    f"development claim on cell {cell_id!r} for "
                    f"{project_key!r}/{issue_id!r}",
                )

        recorded_lease = (
            None if worktree_lease_id is None else str(worktree_lease_id)
        )
        if expected is not None and recorded_lease != expected.worktree_lease_id:
            raise _identity_drift(
                "lease",
                f"cell {cell_id!r}'s live first assignment no longer "
                f"names the staged reseat's worktree lease "
                f"{expected.worktree_lease_id!r}",
            )
        if worktree_lease_id is not None:
            lease = connection.execute(
                "SELECT project_key, issue_id, state, writer_role, "
                "cleanup_owner FROM worktree_leases WHERE lease_id = ?",
                (str(worktree_lease_id),),
            ).fetchone()
            if (
                lease is None
                or str(lease["state"]) == "reclaimed"
                or str(lease["project_key"]) != project_key
                or str(lease["issue_id"]) != issue_id
                or canonical_writer_role(lease["writer_role"]) != BUILDER_WRITER
                or lease["cleanup_owner"] is not None
            ):
                raise _identity_drift(
                    "lease",
                    f"worktree lease {worktree_lease_id!r} is not a live "
                    f"fable lease for {project_key!r}/{issue_id!r}",
                )

        cap_refusal = self._profiles.durable_cap_refusal(incumbent_profile, now_dt)
        # INFRA-328: a failed incumbent additionally proves capacity
        # through the start-failure ITSELF -- the provider refused the
        # launch with ``subscription_limit`` before it ever confirmed,
        # which is exactly as durable a capacity proof as a
        # subsequently-recorded ``durable_cap_refusal`` (a fresh probe
        # may not have run yet). Either proof is accepted; neither
        # loosens the live-incumbent rule, which still requires
        # ``durable_cap_refusal`` alone.
        if cap_refusal is None and not (
            incumbent_failed and start_failed_reason == "subscription_limit"
        ):
            raise ReseatRefused(
                "INCUMBENT_NOT_CAPPED",
                f"profile {incumbent_profile!r} is not durably capped",
            )
        # INFRA-382 (critique F4a): scoped to the base ``"fable"``
        # dimension, exactly like every other reader of this table.
        # The lane added a second dimension (``"fable:session"``,
        # ``profiles.capacity_model_for_limit_kind``); unfiltered, the
        # reported outage horizon could be a session cap clearing in
        # an hour while the real, durable outage is the weekly one.
        cap_row = connection.execute(
            "SELECT resets_at FROM profile_capacity_observations "
            "WHERE profile_alias = ? AND state = 'capped' "
            "AND model = 'fable' "
            "ORDER BY observed_at DESC, observation_id DESC LIMIT 1",
            (incumbent_profile,),
        ).fetchone()
        capped_until = None if cap_row is None else cap_row["resets_at"]

        if expected is None:
            candidates = self._profiles.eligible_replacements(
                project_key, incumbent_profile, lane_role=DEVELOPMENT_LANE
            )
            filtered: list[str] = []
            for alias in candidates:
                leased = connection.execute(
                    "SELECT 1 FROM profile_leases WHERE profile_alias = ?",
                    (alias,),
                ).fetchone()
                if leased is not None:
                    continue
                reseated = connection.execute(
                    "SELECT 1 FROM failed_launch_reseats "
                    "WHERE replacement_profile_alias = ? "
                    "AND state IN ('staged', 'transferred')",
                    (alias,),
                ).fetchone()
                if reseated is not None:
                    continue
                filtered.append(alias)

            if not filtered:
                refusal = self._profiles.last_refusal
                detail = f"no eligible replacement profile for {project_key!r}"
                if refusal:
                    detail = f"{detail}: {refusal}"
                raise ReseatRefused("REPLACEMENT_INELIGIBLE", detail)
            if len(filtered) > 1:
                raise ReseatRefused(
                    "REPLACEMENT_AMBIGUOUS",
                    "more than one eligible replacement: " + ", ".join(filtered),
                )
            replacement_profile = filtered[0]
            if (
                replacement_alias is not None
                and replacement_alias != replacement_profile
            ):
                raise ReseatRefused(
                    "REPLACEMENT_MISMATCH",
                    f"requested replacement {replacement_alias!r} is not "
                    f"the unique eligible candidate {replacement_profile!r}",
                )
        else:
            replacement_profile = expected.replacement_profile_alias
            # This reseat's OWN live row reserves the alias (the pool's
            # reservation port sees it too); it must not refuse itself.
            # "No OTHER live reseat names it" is proven separately below.
            candidates = self._profiles.eligible_replacements(
                project_key,
                incumbent_profile,
                lane_role=DEVELOPMENT_LANE,
                own_reservations=frozenset({replacement_profile}),
            )
            if replacement_profile not in candidates:
                refusal = self._profiles.last_refusal
                detail = (
                    f"replacement {replacement_profile!r} is no longer "
                    f"eligible for {project_key!r}"
                )
                if refusal:
                    detail = f"{detail}: {refusal}"
                raise ReseatRefused("REPLACEMENT_INELIGIBLE", detail)
            leased = connection.execute(
                "SELECT 1 FROM profile_leases WHERE profile_alias = ?",
                (replacement_profile,),
            ).fetchone()
            if leased is not None:
                raise ReseatRefused(
                    "REPLACEMENT_INELIGIBLE",
                    f"replacement {replacement_profile!r} has since been "
                    "leased elsewhere",
                )
            other_reseat = connection.execute(
                "SELECT 1 FROM failed_launch_reseats "
                "WHERE replacement_profile_alias = ? "
                "AND state IN ('staged', 'transferred') AND reseat_id != ?",
                (replacement_profile, reseat_id),
            ).fetchone()
            if other_reseat is not None:
                raise ReseatRefused(
                    "REPLACEMENT_INELIGIBLE",
                    f"replacement {replacement_profile!r} is now named by "
                    "another live reseat",
                )

        # INFRA-382 (critique F3): scoped to the base ``"fable"``
        # dimension. ``AccountSwitch._bind`` now writes an
        # ``available`` ``"fable:session"`` row for a switch SOURCE
        # alias; unfiltered, that row -- which says nothing whatever
        # about weekly-Fable capacity -- would satisfy this gate.
        observation = connection.execute(
            "SELECT observation_id FROM profile_capacity_observations "
            "WHERE profile_alias = ? AND state = 'available' "
            "AND model = 'fable' "
            "ORDER BY observed_at DESC, observation_id DESC LIMIT 1",
            (replacement_profile,),
        ).fetchone()
        if observation is None:
            raise ReseatRefused(
                "REPLACEMENT_INELIGIBLE",
                f"replacement {replacement_profile!r} carries no fresh "
                "available capacity observation",
            )
        replacement_observation_id = int(observation["observation_id"])

        # Sol f43f4cad follow-up: a merely QUEUED, unowned rotation row
        # (including one durably parked at ``waiting_for_capacity`` /
        # ``waiting_for_reseat``, whose ``waiting_since`` is re-stamped
        # forever but proves nothing) never refuses the reseat -- the
        # rotation side's own admission path
        # (``LeadRotation._enter_rotation_queue`` /
        # ``_live_reseat_exists_in``) already defers ANY fresh rotation
        # claim while THIS reseat row is live, so no overlap is possible
        # either way. Only a rotation that actually holds the live
        # claim/recovery slot right now is busy.
        from hermes_orchestrator.lead_rotation import live_rotation_owner_in

        owner_cell_id = live_rotation_owner_in(connection, now=now_dt)
        if owner_cell_id is not None:
            raise ReseatRefused(
                "ROTATION_BUSY",
                f"cell {owner_cell_id!r} holds a live rotation ownership "
                "claim; reseats never run beside an owned rotation",
            )

        return _Proof(
            project_key=project_key,
            issue_id=issue_id,
            cell_state=cell_state,
            lane_role=lane_role,
            incumbent_failed=incumbent_failed,
            incumbent_profile_alias=incumbent_profile,
            incumbent_generation=incumbent_generation,
            assignment_id=assignment_id,
            work_claim_id=recorded_claim,
            worktree_lease_id=recorded_lease,
            package_hash=assignment_package_hash,
            assignment_seat_generation=assignment_seat_generation,
            capped_until=capped_until,
            replacement_profile_alias=replacement_profile,
            replacement_observation_id=replacement_observation_id,
        )

    # ------------------------------------------------------------------
    # PHASE 1 -- stage
    # ------------------------------------------------------------------

    def _stage_fresh(
        self,
        cell_id: str,
        incumbent_session_id: str,
        replacement_alias: str | None,
    ) -> sqlite3.Row:
        reseat_id = self._reseat_ids()
        replacement_session = self._replacement_session_ids()
        now_dt = self._now()
        stamp = now_dt.isoformat()
        with self._database.transaction() as connection:
            # INFRA-330: a NEW replacement seat is about to be staged --
            # refuse, zero-write, before any of it, on the SAME
            # connection that proves identity below, so a concurrent
            # resume commit is ordered against this check.
            if not execution_allowed(connection):
                raise ReseatRefused("SYSTEM_HELD", system_hold(connection) or "")
            proof = self._prove_authorized(
                connection,
                cell_id=cell_id,
                incumbent_session_id=incumbent_session_id,
                expected=None,
                replacement_alias=replacement_alias,
                now_dt=now_dt,
            )
            try:
                connection.execute(
                    "INSERT INTO failed_launch_reseats("
                    "reseat_id, project_key, cell_id, issue_id, lane_role, "
                    "incumbent_session_id, incumbent_profile_alias, "
                    "incumbent_generation, replacement_session_id, "
                    "replacement_profile_alias, assignment_id, "
                    "successor_assignment_id, work_claim_id, "
                    "worktree_lease_id, package_hash, capped_until, "
                    "replacement_observation_id, staged_binding_id, state, "
                    "created_at, updated_at, transferred_at, completed_at, "
                    "abandon_reason) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, "
                    "?, NULL, 'staged', ?, ?, NULL, NULL, NULL)",
                    (
                        reseat_id,
                        proof.project_key,
                        cell_id,
                        proof.issue_id,
                        DEVELOPMENT_LANE,
                        incumbent_session_id,
                        proof.incumbent_profile_alias,
                        proof.incumbent_generation,
                        str(replacement_session),
                        proof.replacement_profile_alias,
                        proof.assignment_id,
                        proof.work_claim_id,
                        proof.worktree_lease_id,
                        proof.package_hash,
                        proof.capped_until,
                        proof.replacement_observation_id,
                        stamp,
                        stamp,
                    ),
                )
            except sqlite3.IntegrityError as error:
                # INFRA-328: two concurrent callers can both pass
                # ``_prove_authorized`` (neither has committed yet) and
                # race this INSERT -- the loser trips one of migration
                # 0096's partial unique indexes (one live reseat per
                # cell, one live reseat per replacement profile) rather
                # than corrupting or duplicating a row. Reported as an
                # ordinary clean refusal, never a raw driver exception.
                raise ReseatRefused(
                    "RESEAT_ALREADY_LIVE",
                    f"a live reseat already claims cell {cell_id!r} or "
                    f"replacement {proof.replacement_profile_alias!r}: "
                    f"{error}",
                ) from error
            self._events.append(
                connection,
                EventInput(
                    event_type="failed_launch_reseat.staged",
                    aggregate_type="failed_launch_reseat",
                    aggregate_id=reseat_id,
                    payload={
                        "cell_id": cell_id,
                        "project_key": proof.project_key,
                        "issue_id": proof.issue_id,
                        "incumbent_session_id": incumbent_session_id,
                        "incumbent_profile_alias": proof.incumbent_profile_alias,
                        "replacement_session_id": str(replacement_session),
                        "replacement_profile_alias": proof.replacement_profile_alias,
                        "assignment_id": proof.assignment_id,
                        # INFRA-328: no schema column carries this --
                        # the staged event's own payload is the durable
                        # record of "was the incumbent already failed",
                        # read back by ``_incumbent_failed_for_reseat``
                        # for Phase 3's retire-session skip and for
                        # every outcome's ``detail``.
                        "incumbent_failed": proof.incumbent_failed,
                        # INFRA-328 (Sol correction 0b2b8c29, packet
                        # C04): the failed-incumbent-only strict-
                        # identity extras -- the packet's own recorded
                        # seat generation, and the incumbent session
                        # that pins "this row was proven under the
                        # strict predicate" -- read back by
                        # ``_failed_identity_from_reseat`` for every
                        # retry's and the transfer's drift-from-staged
                        # re-proof. Omitted entirely for a live
                        # incumbent, exactly like ``incumbent_failed``
                        # itself would be omitted for a row staged
                        # before this packet landed.
                        **(
                            {
                                "failed_identity": {
                                    "session_id": incumbent_session_id,
                                    "seat_generation": (
                                        proof.assignment_seat_generation
                                    ),
                                }
                            }
                            if proof.incumbent_failed
                            else {}
                        ),
                    },
                ),
            )
        row = self._read_row(cell_id)
        assert row is not None
        return row

    async def _call_seat_stage(self, row: sqlite3.Row) -> CmuxBinding | None:
        """Stage the replacement's visible seat through the ordinary seat
        owner. A refused seat is a report, not a crash: the row stays
        ``staged`` and a rerun retries; the failure text is kept on
        ``_last_seat_failure`` so the outcome names it."""

        self._last_seat_failure = None
        classic_command = classic_resume_command(
            str(row["replacement_session_id"]), resume=False
        )
        try:
            # Sol f43f4cad P1 (real composition): the seat owner's staged
            # launch resolves its command and launch package from the
            # package FROZEN for this exact (cell, replacement session) at
            # preflight time and refuses ``ReplacementPackageDrift`` when
            # nothing was frozen while a live resolution names one. A
            # rotation freezes through ``LeadRotation``'s preflight; the
            # reseat has no handoff preflight of its own, so it runs the
            # SAME seat-owner preflight here -- composing and validating
            # the exact managed command and freezing the replacement's
            # package identity -- before staging. Idempotent on retry (an
            # identical frozen row is left as is). Test doubles without a
            # preflight simply stage.
            preflight = getattr(self._seater, "preflight_resume_command", None)
            if preflight is not None:
                preflight(
                    project_key=str(row["project_key"]),
                    cell_id=str(row["cell_id"]),
                    session_id=str(row["replacement_session_id"]),
                    profile_alias=str(row["replacement_profile_alias"]),
                    classic_command=classic_command,
                    lane_role=str(row["lane_role"]),
                )
            return await self._seater.stage(
                project_key=str(row["project_key"]),
                cell_id=str(row["cell_id"]),
                session_id=str(row["replacement_session_id"]),
                profile_alias=str(row["replacement_profile_alias"]),
                issue_id=str(row["issue_id"]),
                classic_command=classic_command,
                lane_role=str(row["lane_role"]),
            )
        except Exception as error:
            self._last_seat_failure = f"{type(error).__name__}: {error}"
            return None

    # ------------------------------------------------------------------
    # PHASE 2 -- transfer
    # ------------------------------------------------------------------

    def _transfer(self, row: sqlite3.Row) -> sqlite3.Row:
        cell_id = str(row["cell_id"])
        incumbent_session_id = str(row["incumbent_session_id"])
        replacement_session = UUID(str(row["replacement_session_id"]))
        reseat_id = str(row["reseat_id"])
        stamp = self._now().isoformat()
        successor: LeadAssignment | None = None
        recorded = self._recorded_from_row(row)

        with self._database.transaction() as connection:
            # Sol correction f43f4cad (P4): re-prove EVERYTHING, on this
            # connection, before touching custody -- the seat-stage call
            # just awaited was an arbitrary-length gap, and a resumed
            # ``staged`` row may have sat for an arbitrary retry window
            # before reaching here.
            proof = self._prove_authorized(
                connection,
                cell_id=cell_id,
                incumbent_session_id=incumbent_session_id,
                expected=recorded,
                reseat_id=reseat_id,
            )
            assignment_id = proof.assignment_id
            replacement_profile = proof.replacement_profile_alias

            current = ProjectCell(
                cell_id=cell_id,
                project_key=proof.project_key,
                state=proof.cell_state,
                profile_alias=proof.incumbent_profile_alias,
                session_id=UUID(incumbent_session_id),
                lane_role=proof.lane_role,
            )

            package_managed = self._packages_managed()

            try:
                worker_binding, replacement_package_hash = (
                    self._cells.transfer_failed_launch_in(
                        connection,
                        current,
                        replacement_session=replacement_session,
                        replacement_profile=replacement_profile,
                        staged_binding_id=str(row["staged_binding_id"]),
                        reason=f"failed_launch_reseat:{reseat_id}",
                    )
                )
            except RotationBlocked as error:
                raise ReseatRefused("TRANSFER_REFUSED", str(error)) from error

            if replacement_package_hash is None and package_managed:
                raise ReseatRefused(
                    "SUCCESSOR_INCOMPLETE",
                    f"cell {cell_id!r} is package-managed but the "
                    "replacement's staged launch froze no package to bind",
                )

            cas_ok = self._assignments.supersede_published_in(
                connection,
                assignment_id,
                session_id=incumbent_session_id,
                reason=f"failed_launch_reseat:{reseat_id}",
            )
            if not cas_ok:
                raise ReseatRefused(
                    "CAS_DRIFT",
                    f"assignment {assignment_id!r} changed underfoot before "
                    "it could be superseded by the reseat",
                )

            predecessor = connection.execute(
                "SELECT * FROM lead_assignments WHERE assignment_id = ?",
                (assignment_id,),
            ).fetchone()
            assert predecessor is not None
            successor = self._assignments.publish_in(
                connection,
                project_key=current.project_key,
                issue_id=str(predecessor["issue_id"]),
                cell_id=cell_id,
                session_id=str(replacement_session),
                profile_alias=replacement_profile,
                instruction_id=str(predecessor["instruction_id"]),
                queue_transition=str(predecessor["queue_transition"]),
                package_hash=replacement_package_hash,
                assignment_kind=str(predecessor["assignment_kind"]),
                instruction_body=(
                    None
                    if predecessor["instruction_body"] is None
                    else str(predecessor["instruction_body"])
                ),
                worktree_lease_id=(
                    None
                    if predecessor["worktree_lease_id"] is None
                    else str(predecessor["worktree_lease_id"])
                ),
                seat_generation=worker_binding.generation,
                work_claim_id=(
                    None
                    if predecessor["work_claim_id"] is None
                    else str(predecessor["work_claim_id"])
                ),
            )
            if successor is None:
                raise ReseatRefused(
                    "CAS_DRIFT",
                    f"publishing the reseat successor for {assignment_id!r} "
                    "found no room -- a concurrent publish won the race",
                )

            require_package = package_managed
            require_lease = successor.worktree_lease_id is not None
            complete = (
                successor.profile_alias == replacement_profile
                and successor.session_id == str(replacement_session)
                and successor.seat_generation == worker_binding.generation
                and composed_packet_complete(
                    successor,
                    package_hash=replacement_package_hash,
                    lease_id=successor.worktree_lease_id,
                    generation=worker_binding.generation,
                    claim_id=successor.work_claim_id,
                    require_package=require_package,
                    require_lease=require_lease,
                )
            )
            if not complete:
                raise ReseatRefused(
                    "SUCCESSOR_INCOMPLETE",
                    f"recomposed successor {successor.assignment_id!r} would "
                    "not pass the supported intake acknowledgment guard",
                )

            connection.execute(
                "UPDATE assignment_replay_holds SET released_at = ?, "
                "release_reason = ?, successor_assignment_id = ? "
                "WHERE assignment_id = ? AND released_at IS NULL",
                (
                    stamp,
                    f"failed_launch_reseat:{reseat_id}",
                    successor.assignment_id,
                    assignment_id,
                ),
            )
            connection.execute(
                "UPDATE failed_launch_reseats SET state = 'transferred', "
                "successor_assignment_id = ?, package_hash = ?, "
                "updated_at = ?, transferred_at = ? "
                "WHERE reseat_id = ? AND state = 'staged'",
                (
                    successor.assignment_id,
                    replacement_package_hash,
                    stamp,
                    stamp,
                    reseat_id,
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="failed_launch_reseat.transferred",
                    aggregate_type="failed_launch_reseat",
                    aggregate_id=reseat_id,
                    payload={
                        "cell_id": cell_id,
                        "incumbent_session_id": incumbent_session_id,
                        "replacement_session_id": str(replacement_session),
                        "replacement_profile_alias": replacement_profile,
                        "successor_assignment_id": successor.assignment_id,
                    },
                ),
            )
            self._events.append(
                connection,
                EventInput(
                    event_type="assignment.superseded_by_reseat",
                    aggregate_type="lead_assignment",
                    aggregate_id=assignment_id,
                    payload={
                        "successor_assignment_id": successor.assignment_id,
                        "reseat_id": reseat_id,
                    },
                ),
            )

        assert successor is not None
        self._assignments.notify_committed(successor)
        set_cooldown = getattr(self._profiles, "set_cooldown", None)
        if callable(set_cooldown) and row["capped_until"] is not None:
            with suppress(Exception):
                set_cooldown(
                    str(row["incumbent_profile_alias"]),
                    datetime.fromisoformat(str(row["capped_until"])),
                )
        transferred_row = self._read_row(cell_id)
        assert transferred_row is not None
        return transferred_row

    # ------------------------------------------------------------------
    # PHASE 3 -- confirm + retire
    # ------------------------------------------------------------------

    def _incumbent_binding(
        self, cell_id: str, session_id: str
    ) -> CmuxBinding | None:
        row = self._database.execute(
            "SELECT binding_id FROM cmux_surface_bindings WHERE cell_id = ? "
            "AND session_id = ? AND role = 'lead' ORDER BY rowid DESC LIMIT 1",
            (cell_id, session_id),
        ).fetchone()
        if row is None:
            return None
        return self._bindings.get(str(row["binding_id"]))

    async def _confirm(self, row: sqlite3.Row) -> ReseatOutcome:
        successor_id = row["successor_assignment_id"]
        assert successor_id is not None
        successor = self._database.execute(
            "SELECT state FROM lead_assignments WHERE assignment_id = ?",
            (str(successor_id),),
        ).fetchone()
        if successor is None or str(successor["state"]) != "acknowledged":
            return self._row_outcome(
                "awaiting_ack",
                row,
                detail=f"successor {successor_id!r} is not yet acknowledged",
            )

        incumbent_session_id = str(row["incumbent_session_id"])
        # Order (documented, per design): the external calls run first --
        # both idempotent in themselves -- and only once they complete
        # without raising (and the close is CONFIRMED, see below) does
        # the durable row CAS to 'completed'. An interruption (either
        # call raising, or an unconfirmed close) leaves the row
        # 'transferred' and a rerun simply repeats the idempotent calls
        # before CASing.
        #
        # INFRA-328: a FAILED incumbent never acquired process custody
        # -- there is no runner-managed process to retire, so
        # ``retire_session`` must never be called for it (the
        # incumbent's own cmux lead binding is absent or already closed
        # too, so ``_incumbent_binding``/``already_closed`` below are
        # already a no-op for it without any further change). Phase 3
        # completes as soon as the successor is acknowledged.
        incumbent_failed = self._incumbent_failed_for_reseat(
            str(row["reseat_id"])
        )
        if self._runner is not None and not incumbent_failed:
            await self._runner.retire_session(UUID(incumbent_session_id))

        incumbent_binding = self._incumbent_binding(
            str(row["cell_id"]), incumbent_session_id
        )
        # Sol correction f43f4cad (P5): the real ``CmuxLeadSeater.
        # close_retired`` catches ``CmuxError`` and returns ``False`` --
        # it never raises. Authoritative proof the workspace is already
        # closed (or was never bound at all) short-circuits the call
        # entirely; otherwise ``False`` reports a retryable outcome
        # instead of being silently treated as success.
        already_closed = (
            incumbent_binding is None or incumbent_binding.state == "closed"
        )
        if not already_closed:
            confirmed = await self._seater.close_retired(incumbent_binding)
            if not confirmed:
                return self._row_outcome(
                    "retirement_pending",
                    row,
                    detail=(
                        "incumbent workspace close for "
                        f"{incumbent_binding.binding_id!r} is not yet "
                        "confirmed; a rerun will retry retirement"
                    ),
                )

        stamp = self._now().isoformat()
        completed_now = False
        with self._database.transaction() as connection:
            # The completion CAS is the SINGLE writer of
            # ``project_cell.incumbent_retired``: a concurrent completion
            # that already won leaves this UPDATE affecting zero rows,
            # and nothing is journaled a second time.
            cursor = connection.execute(
                "UPDATE failed_launch_reseats SET state = 'completed', "
                "completed_at = ?, updated_at = ? "
                "WHERE reseat_id = ? AND state = 'transferred'",
                (stamp, stamp, str(row["reseat_id"])),
            )
            completed_now = cursor.rowcount > 0
            if completed_now:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="project_cell.incumbent_retired",
                        aggregate_type="project_cell",
                        aggregate_id=str(row["cell_id"]),
                        payload={
                            "incumbent_session_id": incumbent_session_id,
                            "reseat_id": str(row["reseat_id"]),
                        },
                    ),
                )

        completed_row = self._read_row(str(row["cell_id"]))
        assert completed_row is not None
        if completed_now:
            return self._row_outcome(
                "completed",
                completed_row,
                detail="reseat completed; incumbent retired",
            )
        return self._row_outcome(
            "already_completed",
            completed_row,
            detail=f"reseat {row['reseat_id']} already completed",
        )
