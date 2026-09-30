"""INFRA-421: a lost lead surface binding heals itself, or asks once.

Incident (2026-09-21): after a cmux app restart the Builder lead's
binding went ``stale`` -> ``lost`` and stayed ``lost`` for 13 hours
while the lead's Claude session kept running in a live pane. Every
delivery addressed to that binding was refused and nothing said so.
The only repair, ``rehome-lead``, RELAUNCHES the session and kills its
in-process children.

This module is the whole self-heal, and it is deliberately small:

* :func:`lost_lead_bindings` -- one pure read: every live lead cell
  with no ``active`` and no ``residual`` lead binding, whatever state
  and whatever session its newest binding names. It reads that newest
  binding through ``role_reconcile.lead_surface_binding``, the rule
  main's own drift chain already used, so there is ONE detector rather
  than two that disagree (correction a3492c1f packet 2: the first rule
  required the newest binding to be ``lost``/``stale`` and to name the
  cell's own session, and so could not see the live incident it was
  written for -- a newest ``closed`` binding naming a session that was
  gone). The status listing and the tick below share it, so what an
  agent sees is exactly what the daemon acts on.
* :class:`LeadBindingHeal` -- one attempt per cell per maintenance
  tick. The pane is re-proven with EXISTING process-identity proofs,
  in two layers, and a rebind needs BOTH:

  1. ``builder_seats.PriorBuilderSeats.discover`` (INFRA-303): the
     ``<project> lead`` workspace with exactly one surface whose
     cmux-stored resume command names this session, exactly one live
     ``claude`` root for that session, and the sidecar's own managed
     channel config naming this cell and profile.
  2. ``process_identity.surface_owned_pids`` /
     ``surface_owns_process`` (INFRA-319): that single live root must
     be a process cmux itself attributes to THAT pane's own surface --
     the pane's process tree, not a host-wide argv match. Without it a
     workspace that merely keeps the old title and resume metadata
     (its own process long gone, the session resumed elsewhere -- the
     operator's own terminal, say) would satisfy layer 1 alone, and
     the heal would bind deliveries to a pane that runs nothing.

  Exactly one pane through both layers ->
  ``CmuxSurfaceBindings.bind_lead`` mints the next generation at that
  pane: no relaunch, nothing typed, one ``bound`` event. An answer that
  DISPROVES the pane (no pane names this session, several do, or the
  one that does is owned elsewhere) -> ONE non-gating operator decision
  per lost binding, naming ``rehome-lead`` and its cost. A read that
  FAILED -- cmux unreachable, the process table unreadable, or the
  named pane's own liveness scan inconclusive (``outcome ==
  "unknown"``) -> wait, which writes nothing and asks nothing.

  Two rules keep a transient answer from stranding a lead on that
  destructive command (both corrected in a3492c1f packet 3; the
  previous round guarded this with a cross-project workspace
  completeness test, which one unrelated stale residual binding on the
  live host turned into an UNBOUNDED wait that filed no decision at
  all):

  * a failed READ is a wait, never an absence: the pane names this
    session and only its liveness scan could not be completed. An
    absence cmux actually reports is a disproof, and it asks.
  * the one decision bounds how often the QUESTION is asked, not
    healing. Every tick re-proves the pane, including after the
    decision was raised or answered, so a pane that becomes provable
    later still heals by itself -- and the moment it rebinds, the heal
    WITHDRAWS its own question (:meth:`LeadBindingHeal._withdraw`)
    instead of leaving a human asked to relaunch a healthy lead.

Never built here: an automatic relaunch, pane typing, an account
switch, or a new liveness heuristic.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from hermes_orchestrator.builder_seats import PriorBuilderSeat, PriorBuilderSeats
from hermes_orchestrator.cmux import CmuxControlPort, CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import (
    LIVE_SEAT_UNPROVEN,
    CmuxBindingConflict,
    CmuxSurfaceBindings,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.operator_decisions import (
    URGENCY_HIGH,
    DecisionOption,
    DecisionRequest,
    OperatorDecisions,
)
from hermes_orchestrator.process_identity import (
    ProcessSource,
    scan_claude_roots,
    surface_owned_pids,
    surface_owns_process,
)

#: The non-gating decision category (see
#: ``operator_decisions.NON_GATING_DECISION_CATEGORIES``).
LOST_LEAD_BINDING_CATEGORY = "lead_binding_lost"


@dataclass(frozen=True)
class LostLeadBinding:
    binding_id: str
    project_key: str
    cell_id: str
    session_id: str
    profile_alias: str
    lane_role: str
    generation: int
    state: str
    since: str
    #: INFRA-577: the session the lost binding itself names, when it can
    #: differ from ``session_id`` (the cell's or the seat's session).
    bound_session_id: str | None = None
    #: INFRA-577: the reason the binding was recorded ``lost``, if any
    #: (``LIVE_SEAT_UNPROVEN``: a restart found the session running but
    #: could not prove it is the confirmed seat).
    lost_reason: str | None = None

    @property
    def relink_command(self) -> str | None:
        """INFRA-577: ``restore-channel``, which relinks a live seat's
        own ``stale``/``lost`` binding without a respawn, when that can
        apply: the binding names this very session and a restart did not
        already find the running session unprovable. ``None`` otherwise."""

        if (
            self.state not in ("stale", "lost")
            or self.bound_session_id != self.session_id
            or self.lost_reason == LIVE_SEAT_UNPROVEN
        ):
            return None
        return (
            f"hermes-orchestrator restore-channel --project "
            f"{self.project_key} --session {self.session_id}"
        )

    @property
    def clearing_command(self) -> str:
        from hermes_orchestrator.reviewer_seats import REVIEWER_SEAT_CELL_PREFIX

        if self.cell_id.startswith(REVIEWER_SEAT_CELL_PREFIX):
            # INFRA-577: a Reviewer seat is not a Builder cell; the lead
            # heal never rebinds it. restore-channel relinks it when that
            # can apply. Otherwise only the review lane seats one -- and
            # start-lane leaves a LIVE Reviewer seat alone, so a running
            # session is quit first (no command replaces a live one).
            relink = self.relink_command
            if relink is not None:
                return relink
            return (
                f"if session {self.session_id} still runs, quit it first "
                f"(`pgrep -fl -- {self.session_id}`, then `kill <pid>`); then "
                f"hermes-orchestrator start-lane --project {self.project_key} "
                "--lane review"
            )
        return (
            f"hermes-orchestrator rehome-lead --project {self.project_key} "
            f"--session {self.session_id}"
        )

    def as_payload(self, *, now: datetime | None = None) -> dict[str, object]:
        moment = now or datetime.now(UTC)
        try:
            age: int | None = int(
                (moment - datetime.fromisoformat(self.since)).total_seconds()
            )
        except ValueError:
            age = None
        return {
            "binding_id": self.binding_id,
            "project_key": self.project_key,
            "cell_id": self.cell_id,
            "session_id": self.session_id,
            "lane_role": self.lane_role,
            "generation": self.generation,
            "state": self.state,
            "since": self.since,
            "age_seconds": age,
            "effect": (
                "pane and channel deliveries to this lead are refused; "
                "coordinator.instruction packets are still offered at its "
                "Stop boundary"
            ),
            "self_heal": (
                "the daemon rebinds to the live pane on its next tick when "
                "exactly one pane proves this session; a failed read (cmux "
                "or the process table unreadable) waits, and an answer that "
                "disproves the pane raises one "
                f"'{LOST_LEAD_BINDING_CATEGORY}' decision. It keeps "
                "re-proving the pane every tick either way, so a pane that "
                "comes back heals without any command -- and a rebind "
                "withdraws that decision automatically"
            ),
            "clearing_command": self.clearing_command,
            "clearing_command_warning": (
                "rehome-lead RELAUNCHES the session and ends its in-process "
                "sub-agents; run it only when the lead is idle or gone"
            ),
        }


def lost_lead_bindings(database: Database | Any) -> tuple[LostLeadBinding, ...]:
    """Every live lead cell with NO usable lead surface binding: no
    ``active`` one and no ``residual`` one a rotation is staging,
    whatever state and whatever session the newest binding names. A
    pure read.

    Correction a3492c1f (packet 2): this used to require the newest
    binding to be ``lost``/``stale`` AND to name the cell's own
    session, which made the live incident invisible -- cell
    ``fcf9f909``, ``active`` on session ``dd1dd2b4``, had a newest
    generation-6 binding ``closed`` naming a session that is gone
    (``69fde359``) over older ``lost``/``stale`` generations naming its
    own. Nothing listed it, nothing rebound it, no decision was filed
    and ``status`` said nothing, while ``role_reconcile``'s own chain
    reported that exact cell stale. The binding a cell's identity rests
    on is now read through THAT chain's one rule
    (:func:`role_reconcile.lead_surface_binding`), so the heal and the
    drift report can never disagree again.

    The session and profile come from the CELL, never from the dead
    binding: the heal rebinds the seat that is actually running."""

    from hermes_orchestrator.role_reconcile import lead_surface_binding

    lost: list[LostLeadBinding] = []
    cells = database.execute(
        "SELECT cell_id, project_key, session_id, profile_alias, lane_role "
        "FROM project_cells WHERE state = 'active' AND session_id IS NOT NULL "
        "ORDER BY updated_at ASC, cell_id ASC"
    ).fetchall()
    for cell in cells:
        cell_id = str(cell["cell_id"])
        lane_role = str(cell["lane_role"] or "development")
        staged = database.execute(
            "SELECT 1 FROM cmux_surface_bindings WHERE cell_id = ? "
            "AND role = 'lead' AND state IN ('active', 'residual') LIMIT 1",
            (cell_id,),
        ).fetchone()
        if staged is not None:
            # Healthy, or a rotation is staging its replacement seat:
            # either way this heal never competes with it.
            continue
        surface = lead_surface_binding(
            database, cell_id=cell_id, lane_role=lane_role
        )
        if surface is None:
            # Never bound at all: no pane to re-prove and no generation
            # to name. ``role_reconcile`` reports it as
            # ``surface_missing``; activation owns that case, not a heal.
            continue
        profile_alias = cell["profile_alias"] or surface["profile_alias"]
        if profile_alias is None:
            continue
        lost.append(
            LostLeadBinding(
                binding_id=str(surface["binding_id"]),
                project_key=str(surface["project_key"] or cell["project_key"]),
                cell_id=cell_id,
                session_id=str(cell["session_id"]),
                profile_alias=str(profile_alias),
                lane_role=lane_role,
                generation=int(surface["generation"]),
                state=str(surface["state"]),
                since=str(surface["updated_at"]),
                bound_session_id=_bound_session(surface),
                lost_reason=_lost_reason(database, surface),
            )
        )
    return tuple(sorted(lost, key=lambda entry: (entry.since, entry.binding_id)))


def _bound_session(surface: Any) -> str | None:
    return None if surface["session_id"] is None else str(surface["session_id"])


def _lost_reason(database: Database | Any, surface: Any) -> str | None:
    """The reason the newest ``cmux_binding.lost`` event of this binding
    records, when the binding is ``lost``; ``None`` otherwise."""

    if str(surface["state"]) != "lost":
        return None
    row = database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'cmux_binding.lost' "
        "AND aggregate_type = 'cmux_binding' AND aggregate_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (str(surface["binding_id"]),),
    ).fetchone()
    if row is None:
        return None
    reason = json.loads(str(row["payload_json"])).get("reason")
    return None if reason is None else str(reason)


def lost_reviewer_seat_bindings(
    database: Database | Any,
) -> tuple[LostLeadBinding, ...]:
    """INFRA-577: every Reviewer seat -- an active ``worker_bindings`` row
    of a ``reviewer-seat:<project>`` cell, which has no ``project_cells``
    row and so is invisible to :func:`lost_lead_bindings` -- whose lead
    surface binding (the same :func:`role_reconcile.lead_surface_binding`
    rule, review lane) is neither ``active`` nor ``residual``. A pure
    read; the session comes from the seat's worker binding. Never fed
    to :class:`LeadBindingHeal`, which heals Builder cells only."""

    from hermes_orchestrator.reviewer_seats import REVIEWER_SEAT_CELL_PREFIX
    from hermes_orchestrator.role_reconcile import lead_surface_binding

    lost: list[LostLeadBinding] = []
    seats = database.execute(
        "SELECT cell_id, session_id, profile_alias FROM worker_bindings "
        "WHERE state = 'active' AND substr(cell_id, 1, ?) = ? "
        "ORDER BY cell_id ASC",
        (len(REVIEWER_SEAT_CELL_PREFIX), REVIEWER_SEAT_CELL_PREFIX),
    ).fetchall()
    for seat in seats:
        cell_id = str(seat["cell_id"])
        staged = database.execute(
            "SELECT 1 FROM cmux_surface_bindings WHERE cell_id = ? "
            "AND role = 'lead' AND state IN ('active', 'residual') LIMIT 1",
            (cell_id,),
        ).fetchone()
        if staged is not None:
            continue
        surface = lead_surface_binding(
            database, cell_id=cell_id, lane_role="review"
        )
        if surface is None:
            continue
        lost.append(
            LostLeadBinding(
                binding_id=str(surface["binding_id"]),
                project_key=str(
                    surface["project_key"]
                    or cell_id[len(REVIEWER_SEAT_CELL_PREFIX) :]
                ),
                cell_id=cell_id,
                session_id=str(seat["session_id"]),
                profile_alias=str(seat["profile_alias"]),
                lane_role="review",
                generation=int(surface["generation"]),
                state=str(surface["state"]),
                since=str(surface["updated_at"]),
                bound_session_id=_bound_session(surface),
                lost_reason=_lost_reason(database, surface),
            )
        )
    return tuple(lost)


@dataclass(frozen=True)
class HealOutcome:
    binding_id: str
    #: ``rebound`` | ``decision_raised`` | ``decision_pending`` | ``waiting``
    outcome: str
    detail: str = ""


class LeadBindingHeal:
    def __init__(
        self,
        *,
        database: Database,
        bindings: CmuxSurfaceBindings,
        seats: PriorBuilderSeats,
        decisions: OperatorDecisions,
        port: CmuxControlPort,
        processes: ProcessSource | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._bindings = bindings
        self._seats = seats
        self._decisions = decisions
        self._port = port
        self._processes = processes
        self._now = now or (lambda: datetime.now(UTC))

    async def tick(self) -> tuple[HealOutcome, ...]:
        outcomes: list[HealOutcome] = []
        for lost in lost_lead_bindings(self._database):
            outcomes.append(await self._heal(lost))
        return tuple(outcomes)

    async def _heal(self, lost: LostLeadBinding) -> HealOutcome:
        # Every tick re-proves the pane, including after the one
        # decision was raised: the bound is on how often the question
        # is ASKED (``_raise``), never on healing. A binding that
        # becomes provable later still heals by itself, so a transient
        # cmux answer can never strand a lead on the destructive
        # ``rehome-lead``.
        try:
            seats = await self._seats.discover(lost.project_key)
        except Exception as error:
            # cmux unreachable proves nothing either way: wait.
            return HealOutcome(lost.binding_id, "waiting", type(error).__name__)
        naming = [seat for seat in seats if seat.session_id == lost.session_id]
        proven = [seat for seat in naming if self._proves(seat, lost)]
        if len(naming) == 1 and len(proven) == 1:
            seat = proven[0]
            owns, why = await self._pane_runs_the_session(seat)
            if owns is None:
                # The pane's own process accounting could not be read:
                # that proves nothing either way, so wait rather than
                # bind on layer 1 alone or spend the one decision.
                return HealOutcome(lost.binding_id, "waiting", why)
            if not owns:
                return self._raise(lost, why)
            try:
                rebound = self._bindings.bind_lead(
                    project_key=lost.project_key,
                    cell_id=lost.cell_id,
                    session_id=lost.session_id,
                    profile_alias=lost.profile_alias,
                    ref=CmuxSurfaceRef(
                        workspace_uuid=seat.workspace_uuid,
                        surface_uuid=seat.surface_uuid,
                    ),
                    lane_role=lost.lane_role,
                )
            except (CmuxBindingConflict, sqlite3.IntegrityError) as error:
                # A rotation can stage and promote a REPLACEMENT session
                # for this cell between the read above and this write.
                # Two active bindings for one cell are impossible either
                # way (``cmux_bindings_single_active_lead``, migration
                # 0129, is a unique partial index on (cell_id,
                # lane_role) WHERE role='lead' AND state='active'), so
                # the loser is refused here. When the winner is a live
                # active binding the cell is already healthy: wait, do
                # not spend the one decision on a race the rotation won.
                if self._bindings.active_lead(lost.cell_id) is not None:
                    return HealOutcome(
                        lost.binding_id, "waiting", "another active lead binding won"
                    )
                return self._raise(lost, f"the proven pane is owned elsewhere: {error}")
            if self._was_classic(lost):
                # The same seat, the same session: the classic-TUI
                # evidence the intake transport requires follows it.
                self._bindings.record_classic(rebound.binding_id, lost.session_id)
            # The question, if it was ever asked, is now moot: the lead
            # is bound again and its own facts told the operator to
            # reject a stale one. The harness withdraws it itself.
            self._withdraw(lost, rebound.binding_id)
            return HealOutcome(lost.binding_id, "rebound", rebound.binding_id)
        if not naming:
            detail = "no live lead pane names this session"
        elif len(naming) > 1:
            detail = f"{len(naming)} live panes name this session"
        elif naming[0].outcome == "unknown":
            # A read that FAILED proves nothing either way. The pane is
            # listed and names this session; only its liveness scan
            # could not be completed (``process_scan_failed``, an
            # unreadable resume command). A transient answer must never
            # be grounds to spend the one decision, and the next tick
            # re-proves it.
            return HealOutcome(
                lost.binding_id,
                "waiting",
                "the pane's liveness is unreadable "
                f"({naming[0].reason or 'unknown'})",
            )
        else:
            detail = f"the pane could not be proven ({naming[0].reason or 'identity'})"
        return self._raise(lost, detail)

    @staticmethod
    def _proves(seat: PriorBuilderSeat, lost: LostLeadBinding) -> bool:
        """Layer 1: the discovery answer itself proves this session, this
        cell and this profile -- ``outcome == "live"`` is exactly one
        live ``claude`` root (``ambiguous``/``absent``/``unknown`` all
        refuse), and ``cell_id``/``profile_alias`` come from the
        surviving sidecar's OWN managed channel config, so another
        project's lead, a Reviewer seat or a differently-profiled seat
        can never satisfy it."""

        return (
            seat.live
            and seat.outcome == "live"
            and seat.cell_id == lost.cell_id
            and seat.profile_alias == lost.profile_alias
        )

    async def _pane_runs_the_session(
        self, seat: PriorBuilderSeat
    ) -> tuple[bool | None, str]:
        """Layer 2 (INFRA-319): whether cmux itself attributes this
        session's single live ``claude`` root to THIS pane's surface.

        ``True`` proven, ``False`` disproven (raise the decision),
        ``None`` unreadable (wait). Pure read: no pane input, no
        close, no respawn."""

        try:
            surfaces = await self._port.workspace_processes(seat.workspace_uuid)
        except Exception as error:
            return None, (
                "the pane's process accounting is unreadable "
                f"({type(error).__name__})"
            )
        owned = surface_owned_pids(surfaces, surface_uuid=seat.surface_uuid)
        if not owned:
            return False, "cmux attributes no live process to the candidate pane"
        try:
            roots = scan_claude_roots(seat.session_id, processes=self._processes)
        except Exception as error:
            return None, f"the process table is unreadable ({type(error).__name__})"
        if len(roots) != 1:
            return False, f"{len(roots)} live claude roots name this session"
        if not surface_owns_process(roots[0], owned):
            return False, (
                "the live session process is not in the candidate pane's "
                "own process tree"
            )
        return True, ""

    def _was_classic(self, lost: LostLeadBinding) -> bool:
        row = self._database.execute(
            "SELECT 1 FROM cmux_classic_seats k JOIN cmux_surface_bindings b "
            "ON b.binding_id = k.binding_id WHERE b.cell_id = ? "
            "AND k.session_id = ? LIMIT 1",
            (lost.cell_id, lost.session_id),
        ).fetchone()
        return row is not None

    def _request_key(self, lost: LostLeadBinding) -> str:
        return f"{LOST_LEAD_BINDING_CATEGORY}:{lost.binding_id}"

    def _withdraw(self, lost: LostLeadBinding, binding_id: str) -> None:
        """Withdraw this heal's own pending question, now that the lead
        is bound again (correction a3492c1f packet 3c).

        The request's own facts already told the operator to reject a
        question ``status`` no longer lists, so leaving it ``pending``
        only asked a human to do what the harness can prove. Narrow by
        construction: ``OperatorDecisions.withdraw_request`` takes this
        exact request key, touches a ``pending`` row of this
        non-gating category only, and records the harness as the
        actor."""

        self._decisions.withdraw_request(
            request_key=self._request_key(lost),
            category=LOST_LEAD_BINDING_CATEGORY,
            answer=(
                f"withdrawn by the harness: binding {lost.binding_id} "
                f"({lost.state} since {lost.since}) rebound automatically at "
                f"{binding_id}; no relaunch is needed"
            ),
        )

    def _decided(self, lost: LostLeadBinding) -> bool:
        row = self._database.execute(
            "SELECT 1 FROM operator_decisions WHERE request_key = ? LIMIT 1",
            (self._request_key(lost),),
        ).fetchone()
        return row is not None

    def _raise(self, lost: LostLeadBinding, detail: str) -> HealOutcome:
        if self._decided(lost):
            # One decision per lost binding, ever -- pending or already
            # answered. This bound limits journal noise, NOT healing:
            # the heal above keeps re-proving the pane every tick and
            # rebinds the moment it can.
            return HealOutcome(lost.binding_id, "decision_pending", detail)
        request = DecisionRequest(
            issue_id=f"lead-binding:{lost.project_key}",
            project_key=lost.project_key,
            cell_id=lost.cell_id,
            session_id=lost.session_id,
            requesting_role="harness",
            question=(
                f"The {lost.project_key} {lost.lane_role} lead's pane binding "
                f"is {lost.state} and could not be re-proven automatically "
                f"({detail}). Relaunch the lead with `{lost.clearing_command}`?"
            ),
            authority_reason=(
                "the only supported repair relaunches the session and ends "
                "its in-process sub-agents, so it is never automatic"
            ),
            facts=(
                f"binding {lost.binding_id} generation {lost.generation} "
                f"{lost.state} since {lost.since}",
                f"session {lost.session_id} cell {lost.cell_id}",
                detail,
                "pane and channel deliveries to this lead are refused until "
                "a binding is active; coordinator.instruction packets still "
                "reach it at its Stop boundary",
                "the heal keeps re-proving this pane every tick and "
                "WITHDRAWS this question itself the moment it rebinds, so "
                "a question still pending here has not healed yet; check "
                "`status` anyway -- when lead_bindings_lost no longer lists "
                "this binding, reject it rather than relaunching a healthy "
                "lead",
            ),
            options=(
                DecisionOption(
                    label=f"Approve: run `{lost.clearing_command}`",
                    tradeoffs=(
                        "restores deliveries; RELAUNCHES the session and "
                        "kills its in-process sub-agents"
                    ),
                ),
                DecisionOption(
                    label="Reject: leave the lead running unbound",
                    tradeoffs=(
                        "its children finish; it only receives "
                        "coordinator.instruction packets until re-homed"
                    ),
                ),
            ),
            recommendation=(
                "Send the lead a coordinator instruction (lead-instruct) to "
                "finish or checkpoint its children, then run rehome-lead."
            ),
            delay_impact="deliveries to this lead stay refused",
            paused_scope=f"cell:{lost.cell_id}",
            urgency=URGENCY_HIGH,
            category=LOST_LEAD_BINDING_CATEGORY,
            request_key=self._request_key(lost),
        )
        _decision, created = self._decisions.raise_request(request)
        return HealOutcome(
            lost.binding_id,
            "decision_raised" if created else "decision_pending",
            detail,
        )
