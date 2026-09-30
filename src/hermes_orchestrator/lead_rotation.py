"""One first-class idempotent lead-rotation transition (INFRA-197).

:class:`LeadRotation` is a thin orchestration over EXISTING durable
primitives — it reimplements none of their logic:

- :class:`~hermes_orchestrator.cells.ProjectCellService` owns the
  replacement session's acknowledgement turn and the transactional
  lease/cell transfer (``rotate``).
- :class:`~hermes_orchestrator.handoffs.HandoffService` owns the
  handoff document and its acknowledgement state.
- :class:`~hermes_orchestrator.cmux_surfaces.CmuxSurfaceBindings` and
  :class:`~hermes_orchestrator.cmux_surfaces.CmuxLeadSeater` own the
  visible managed classic seat.

Every invocation derives its phase from durable rows alone — never from
in-memory phase flags — so a crash between any two of these primitives'
own transactions resumes correctly on the next call rather than
repeating already-durable work. A seat is not reported ``complete``
until the replacement session's active ``channel_registrations`` row
is durably observed (a bounded, injectable-sleep wait) — a rotation
whose seat came up without its harness-control channel is reported
blocked, never a false success, and rerunning once the registration
lands completes idempotently.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import uuid
from collections.abc import Awaitable, Callable, Iterable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from hermes_orchestrator.account_switch import (
    OpenAccountSwitch,
    open_switch_identity_in,
)
from hermes_orchestrator.cells import (
    EXPIRED_TAKEOVER_MESSAGE,
    NO_REPLACEMENT_PROFILE_MESSAGE,
    ProjectCell,
    ProjectCellService,
    RotationBlocked,
    RotationKind,
)
from hermes_orchestrator.cmux_surfaces import (
    CmuxBinding,
    CmuxSurfaceBindings,
    classic_resume_command,
    takeover_close_hold,
)
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.handoff_permits import HandoffExecutionPermits
from hermes_orchestrator.handoffs import (
    HandoffRecord,
    HandoffService,
    HandoffStale,
    refresh_handoff_head,
    require_current_head,
)
from hermes_orchestrator.lead_wakes import (
    LeadTerminalWakes,
    TerminalWake,
    TerminalWakeInput,
)
from hermes_orchestrator.managed_launches import (
    active_lead_binding_matches_in,
    associate_seat_pid,
    lead_seat_row,
    newest_launch,
)
from hermes_orchestrator.operator_decisions import (
    ROTATION_ABANDON_REQUIRED_CATEGORY,
    URGENCY_HIGH,
    DecisionOption,
    DecisionRequest,
    OperatorDecisions,
)
from hermes_orchestrator.process_identity import (
    surface_owned_pids,
    surface_owns_process,
)
from hermes_orchestrator.seat_packages import TEMPLATE_UNRESOLVED
from hermes_orchestrator.system_winddown import system_hold
from hermes_orchestrator.worktrees import WIP_MESSAGE_TEMPLATE

# Mirrors cells._ACTIVE_CELL_STATES: the lifecycle states in which a
# project cell is understood to hold a live, addressable lead — never
# reimplemented here, just read back the same way dispatch() does.
_LIVE_CELL_STATES = ("starting", "active", "handoff_required", "paused")

# Sol f43f4cad finding P3: the states in which a ``failed_launch_reseats``
# row still owns the host-wide recovery slot -- mirrors the reseat
# module's own ``('staged', 'transferred')`` live-state check
# (``failed_launch_reseats_live_cell`` / ``_live_replacement``) so both
# sides of the no-overlap rule agree on what "live" means. A rotation
# never admits or executes while one of these rows exists; a
# ``completed`` or ``abandoned`` row is not live and never defers.
_LIVE_RESEAT_STATES = ("staged", "transferred")

# Sentinel refusal ``_claim_attempt`` returns when a live reseat was
# found inside the SAME claim transaction, right before a fresh
# transfer would otherwise execute (Sol f43f4cad finding P3, item 2).
# Distinguished from the ordinary "already claimed" refusal text so the
# caller can report phase ``"waiting_for_reseat"`` instead of ``"claim"``.
def remove_cell_from_queue_in(connection: sqlite3.Connection, cell_id: str) -> None:
    """The owned primitive for removing ``cell_id``'s ``rotation_queue``
    row from a CALLER's own transaction -- e.g.
    ``account_switch.AccountSwitch``'s ``bind`` phase (INFRA-370), which
    never issues a raw ``DELETE`` against a table this module owns.
    Idempotent: a cell with no queue row is a no-op."""

    connection.execute("DELETE FROM rotation_queue WHERE cell_id = ?", (cell_id,))


def _live_account_switch_refusal(switch: OpenAccountSwitch) -> str:
    """INFRA-370: mirrors ``_LIVE_RESEAT_REFUSAL``'s shape for a cell
    whose in-flight ``AccountSwitch`` owns it instead -- naming the
    EXACT switch identity (Sol correction da84180a packet 2)."""

    return (
        f"rotation deferred: account switch {switch.switch_id} (INFRA-370) "
        f"owns cell {switch.cell_id!r} (session {switch.session_id}, worker "
        f"generation {switch.worker_generation}, {switch.source_alias!r} -> "
        f"{switch.destination_alias!r}); nothing was transferred or launched "
        "and the daemon retries once the switch completes or is abandoned"
    )


_LIVE_RESEAT_REFUSAL = (
    "rotation deferred: a failed-launch reseat owns the host-wide "
    "recovery slot; nothing was transferred or launched and the "
    "daemon retries once the reseat completes or is abandoned"
)

# INFRA-579: ``_claim_attempt(abandon=True)`` sentinels, decided INSIDE the
# claim transaction (never on a pre-read) so a completion or transfer that
# commits between ``abandon``'s pre-checks and its claim is refused rather
# than abandoned: no open owner (the attempt closed, e.g. it completed),
# and the replacement already being the cell's incumbent.
_ABANDON_NO_OPEN_OWNER = "abandon: no open rotation owner"
_ABANDON_REPLACEMENT_IS_INCUMBENT = "abandon: replacement is the incumbent"

# Mirrors ``LeadRotation.__init__``'s own ``registration_wait_seconds``
# default. ``live_rotation_owner_in`` is a free function with no
# ``LeadRotation`` instance to read a configured value from, so a
# caller that never wired one up gets the same liveness bound a
# default-configured instance would apply; a caller wired to an
# instance with a NON-default ``registration_wait_seconds`` should pass
# that instance's own ``registration_wait_seconds + 300`` as ``bound``
# to stay exact.
_DEFAULT_REGISTRATION_WAIT_SECONDS = 60.0

_RESUMABLE_HANDOFF_STATES = ("submitted", "acknowledged")

# admitted_issues.state values understood as "implementation still
# ongoing" — mirrors the exact filter ``_inflight_issue`` already
# applies below. The staleness gate's issue criterion (see
# ``_stale_submitted_handoff_evidence``) applies ONLY when the
# handoff's own recorded status names an issue that WAS in one of
# these states at submission time — a handoff correctly recording a
# completed issue (a cell can carry several issue lanes; "issue X is
# done, next action: dispatch the next admitted issue" is a legitimate
# fresh handoff) or one with no parseable status is never penalized for
# that (INFRA-184 correction: the prior "most recently updated
# admitted_issues row" heuristic falsely staled exactly this shape, and
# also a newly admitted sibling issue could poison the lookup).
_IN_PROGRESS_ISSUE_STATES = ("in_development", "review")

# ``handoffs.derived_handoff_document`` writes ``status`` as
# ``"issue {issue_id} is {issue_state}; branch ... "`` — the only place
# the issue identity/state recorded AT SUBMISSION survives on the
# document. Matched, never reimplemented, by the staleness gate below.
_STATUS_ISSUE_PATTERN = re.compile(r"^issue (\S+) is (\S+);")

# Margin added to ``registration_wait_seconds`` to form the rotation
# claim-EXPIRY bound (see ``LeadRotation._claim_attempt``). Sol 04d013b0
# finding 4: expiry is measured from the NEWEST renewal appended by the
# claim's current owner (or from the ownership event itself while no
# renewal exists), never from the original claim's wall-clock age alone
# — a live owner heartbeats through every long-running stretch (the
# in-transfer heartbeat task brackets the unbounded acknowledgement
# runner stream at ``_RENEWAL_INTERVAL_SECONDS``), so the bound only
# has to outlast one renewal gap plus scheduling slack, and five
# minutes over the registration wait is conservative for that.
_CLAIM_AGE_MARGIN_SECONDS = 300.0

# How often the in-transfer heartbeat task renews the journaled claim
# while ``cells.rotate`` runs. The replacement acknowledgement runner
# stream inside ``cells.rotate`` has no upper bound and offers
# LeadRotation no seam to renew from within a turn, so the heartbeat
# runs CONCURRENTLY with the awaited transfer — appends only ever
# interleave between transactions (every ``database.transaction()``
# block is synchronous), and the cadence keeps a live slow owner's
# newest renewal far inside the expiry bound.
_RENEWAL_INTERVAL_SECONDS = 60.0

# The events that carry ownership of one handoff's open rotation
# attempt: the write-ahead claim itself and any takeover of an expired
# claim. The NEWEST of these is the current owner.
_OWNERSHIP_EVENT_TYPES = ("lead_rotation.attempt", "lead_rotation.takeover")
_OWNERSHIP_PLACEHOLDERS = ",".join("?" for _ in _OWNERSHIP_EVENT_TYPES)

# INFRA-579 S6: the events that CLOSE an open attempt. ``completed`` is
# the ordinary close (a transfer, or an early checkpoint ``blocked``
# close); ``abandoned`` is the operator's ``rotate-lead --abandon`` close
# of an attempt whose replacement never registered. Every "is this
# attempt still open" read correlates on either, so an abandoned attempt
# stops holding the claim, the continuation, and the queue head. Inlined
# as a literal SQL list so no caller's positional parameters move.
_ABANDONED_EVENT = "lead_rotation.abandoned"
_CLOSING_EVENT_SQL = "('lead_rotation.completed', 'lead_rotation.abandoned')"

# INFRA-579 S6 bounded relaunch: a replacement session whose channel
# registration stays pending across this many journaled pending markers
# is retired and a fresh replacement is launched (journaling
# ``_REPLACEMENT_ABANDONED_EVENT`` first). At most
# ``_MAX_REPLACEMENTS_PER_ATTEMPT`` replacement sessions are ever tried
# for one rotation; past that the report is ``abandon_required`` and
# only ``rotate-lead --abandon`` moves the cell on.
_REPLACEMENT_ABANDONED_EVENT = "lead_rotation.replacement_abandoned"
_MAX_PENDING_PER_REPLACEMENT = 3
_MAX_REPLACEMENTS_PER_ATTEMPT = 2

# INFRA-302: the host-wide ``rotation_queue`` FIFO admits one cell -- the
# head row -- into the claim/transfer/seat path at a time. The daemon
# re-drives a head waiting for capacity no more often than this.
CAPACITY_RETRY_SECONDS = 300.0

# Sol 52d15493 (INFRA-198): a consumed newest handoff no longer ends in
# a terminal operator instruction. The rotation itself files the fresh
# durable handoff request through the EXISTING request channel
# (``cells.request_checkpoint`` -> ``handoff_requests`` row +
# ``project_cell.handoff_required`` evidence + the deduplicated
# ``handoff_required`` terminal wake) and journals this cell-scoped
# awaiting marker. The marker is the durable discriminator between a
# rotation-requested handoff and every ordinary handoff request: only a
# submission that CAS-closes an open awaiting marker (with
# ``_AWAITING_RESUMED_EVENT``) may re-drive the rotation, so ordinary
# stall/red-pressure handoffs never trigger a rotation by accident.
_AWAITING_EVENT = "lead_rotation.awaiting_handoff"
_AWAITING_RESUMED_EVENT = "lead_rotation.awaiting_resumed"

# INFRA-269: journaled with each non-terminal bounded
# ``channel_registration``/``channel_trust`` report. A completion that
# later closes the same attempt is owed to the foreground caller that
# received the pending report, so every rerun re-delivers it
# (``LeadRotation._automatic_completion``) instead of consuming the
# handoff a second time.
_PENDING_EVENT = "lead_rotation.pending"

# Merger correction ec3302f2 packet 7 / 9c9f9386 packet 4: journaled
# once per OWNER whenever an invocation returns a non-terminal,
# retryable report that is NOT one of the bounded ``_PENDING_EVENT``
# waits above -- today, only a plain seat-activation failure
# (``_seat``'s own "seat" phase). Unlike ``_PENDING_EVENT`` it carries
# no "continuing automatically, no rerun required" promise
# (``_automatic_completion`` deliberately never looks at it) -- an
# explicit retry is genuinely required. Both markers are the owner's
# durable yield: ``_claim_attempt`` treats an owner whose newest
# liveness proof is older than its yield as expired at once, so the
# next resumption takes the claim over atomically (exactly one of any
# number of concurrent resumers) instead of waiting out the liveness
# bound -- and never proceeds without a claim of its own.
_YIELDED_EVENT = "lead_rotation.yielded"

# The only handoff-document content the incumbent is asked to provide
# when the rotation requests a fresh handoff; every other field is
# mechanically derived from durable rows and the worktree probe (see
# ``handoffs.derived_handoff_document``).
NON_DERIVABLE_HANDOFF_CONTENT = (
    "decisions, caveats/blockers, risks, and the exact next action"
)


def live_cell_project_key(database: Database, cell_id: str) -> str | None:
    """Read the durable project key for ``cell_id`` without requiring an
    active cmux lead binding.

    ``rotate-lead`` used to demand ``active_lead(cell_id)`` before it
    would even construct :class:`LeadRotation`, so a lost or
    never-registered classic seat refused the command outright — even
    when the durable cell and its acknowledged handoff already named
    the exact replacement to reseat (Sol a06cbce0). Project identity
    only needs to survive long enough to look up ``settings.projects``;
    :meth:`LeadRotation.rotate` re-derives every other fact itself from
    ``project_cells`` and ``handoffs``. Returns ``None`` when the cell
    does not exist or is not in a live state, so the caller can fail
    closed exactly as it already does for a missing binding.
    """

    row = database.execute(
        "SELECT project_key, state FROM project_cells WHERE cell_id = ?",
        (cell_id,),
    ).fetchone()
    if row is None or str(row["state"]) not in _LIVE_CELL_STATES:
        return None
    return str(row["project_key"])


class SeatBindingRetired(RuntimeError):
    """The exact cmux seat binding a rotation was handed is no longer the
    active lead for its cell and replacement session (reviewer correction
    60fa01a0): retired, replaced, or re-roled during a bounded wait. Raised
    inside the completion transaction before any completion is journaled."""


class SeatEnsurer(Protocol):
    """The standard managed classic seat path used by lead rotation."""

    async def ensure(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        classic_command: str | None = None,
    ) -> object | None: ...

    async def stage(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        classic_command: str | None = None,
    ) -> object | None: ...

    async def close_retired(self, retired: CmuxBinding) -> bool: ...

    async def relabel_promoted(self, promoted: CmuxBinding) -> None: ...

    async def retire_failed_seat(
        self, *, cell_id: str, session_id: str, reason: str
    ) -> bool: ...


@dataclass(frozen=True, slots=True)
class WorktreeState:
    """The project worktree facts the rotation precondition gate needs."""

    branch: str
    head: str
    origin_head: str
    dirty: bool
    # Whether ``head`` is a PROVEN ancestor of the fetched integration
    # head (``origin/HEAD``, as last fetched into local
    # remote-tracking refs). Only ever consulted by the zero-work
    # exception below — never part of the strict
    # ``head != origin_head`` comparison itself. Fails closed to
    # False: absence of proof, a missing ``origin/HEAD``, or a broken
    # git probe must never read as an ancestor relationship.
    head_is_integration_ancestor: bool = False
    # The subject line of ``head``'s commit message (``git log -1
    # --format=%s``), or ``""`` when it could not be read. Consulted
    # ONLY by the clean-WIP-retry recovery shape below, to recognize a
    # locally committed checkpoint whose push crashed — never part of
    # the strict ``head != origin_head`` comparison itself.
    head_message: str = ""


@dataclass(frozen=True, slots=True)
class RotationReport:
    """The outcome of one :meth:`LeadRotation.rotate` invocation."""

    ok: bool
    phase: str
    cell_id: str
    handoff_id: str | None = None
    replacement_session: str | None = None
    profile: str | None = None
    binding_id: str | None = None
    failure: str | None = None
    # Set only on the non-terminal ``awaiting_handoff`` report: the
    # durable ``handoff_requests`` row asking the incumbent for the
    # fresh handoff this rotation resumes on (Sol 52d15493).
    request_id: str | None = None
    # INFRA-222: the exact worktree the replacement launched (or
    # resumed) into -- ``cells.rotation_cwd``'s answer for this cell,
    # not necessarily the lane's shared ``project.lead_cwd`` -- and the
    # cell's CURRENT ``worker_bindings`` generation once seating is
    # attempted. Both ``None`` on a report issued before seating (a
    # precondition/claim/transfer refusal never reaches a cwd or a
    # binding).
    cwd: str | None = None
    binding_generation: int | None = None
    # INFRA-263: the exact-replacement-seat channel-trust outcome, set
    # only once seating has been attempted. ``"rebound"`` -- an
    # already-proven anchor was carried forward to this seat's exact
    # identity (unchanged content); ``"captured"`` -- the replacement
    # anchor was captured from the operator's visible confirmation of
    # real content drift; ``"confirmation_required"`` -- the anchor is
    # still not pinned to this exact seat at the deadline, in which
    # case ``trust_receipt`` names the newest ``channel.approval_
    # required`` receipt an operator must resolve. ``None`` before
    # seating or when provenance could not be determined.
    trust: str | None = None
    trust_receipt: str | None = None
    # INFRA-269: True only on the non-terminal bounded returns
    # (``phase="channel_registration"`` or ``phase="channel_trust"``) --
    # this same rotation continues from durable state (a
    # ``lead_rotation.pending`` marker is journaled alongside it) and a
    # rerun RESUMES it rather than starting a new one. ``False``
    # everywhere else, including every terminal report.
    pending: bool = False
    # INFRA-281 (S4, decision D3): set only on a completion report --
    # ``_completion_report``'s terminal ``phase="complete"`` return and
    # ``_already_completed_report``'s replay -- both DERIVED from
    # durable state rather than a new journal event, so a replayed
    # rotate-lead re-derives the identical answer from the same rows.
    #
    # ``successor_acknowledged``: ``handoffs.state == "acknowledged"``.
    # Today that is True on every complete report: the successor does
    # not write it -- ``ProjectCellService.prepare_takeover`` itself
    # acknowledges the handoff with the INCUMBENT's recorded next
    # action while preparing the takeover, so it does not prove
    # the successor acted (pending operator decision, correction
    # eebec598 packet 1; kept unchanged until then).
    #
    # ``incumbent_close_pending``: whether a taken-over incumbent's own
    # cmux pane/session close has not completed -- true exactly while a
    # genuinely retired lead binding for this cell is still 'residual'
    # (``close_retired`` promotes it to 'closed' only once cmux confirms
    # the close; a crash or transient cmux denial between the transfer
    # commit and that close leaves it residual, and every later
    # completion report for this cell retries the close and re-derives
    # this answer).
    #
    # ``incumbent_close_hold``: why that close is still pending, or
    # ``None`` when it is not -- derived from the retired binding's
    # latest ``cmux_binding`` reason (``cmux_surfaces.
    # takeover_close_hold``): ``"draft_pending"`` (the retiring pane
    # shows a staged operator draft), ``"draft_unverified"`` (its
    # screen could not be read, so a draft cannot be ruled out), or
    # ``"close_failed"`` (cmux has not confirmed the close). Only an
    # operator clears a draft hold -- agents cannot type into panes --
    # by submitting or clearing the draft and rerunning rotate-lead;
    # this candidate has no override.
    successor_acknowledged: bool = False
    incumbent_close_pending: bool = False
    incumbent_close_hold: str | None = None
    # INFRA-579: the registered refusal code (``refusals.REFUSALS``) a
    # refused report names, so ``rotate-lead --json`` carries its
    # ``refusal: {code, meaning, clear}``; ``None`` on every other report.
    code: str | None = None


def _rotation_refused(
    code: str,
    *,
    cell_id: str,
    handoff_id: str | None,
    phase: str,
    failure: str,
    replacement_session: str | None = None,
    profile: str | None = None,
) -> RotationReport:
    """A refused :class:`RotationReport` naming its registered ``code``
    (INFRA-579 S6/S7)."""

    return RotationReport(
        ok=False,
        phase=phase,
        cell_id=cell_id,
        handoff_id=handoff_id,
        replacement_session=replacement_session,
        profile=profile,
        failure=failure,
        code=code,
    )



def _refusal_code(error: BaseException) -> str | None:
    """The registered refusal ``code`` an exception (or any exception in
    its ``__cause__`` chain) carries -- INFRA-579 S7's
    ``ReplacementTemplateRefused`` surfaces through ``prepare_takeover``'s
    ``RotationBlocked`` wrapper this way."""

    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        code = getattr(current, "code", None)
        if isinstance(code, str):
            return code
        current = current.__cause__
    return None


class LeadRotation:
    """Compose the existing rotation primitives into one durable transition."""

    def __init__(
        self,
        *,
        database: Database,
        handoffs: HandoffService,
        cells: ProjectCellService,
        bindings: CmuxSurfaceBindings,
        seater: SeatEnsurer,
        worktree_state: Callable[[str], WorktreeState],
        registration_wait_seconds: float = 60.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        renewal_interval_seconds: float = _RENEWAL_INTERVAL_SECONDS,
        handoff_command: str = "hermes-orchestrator submit-handoff",
        # Live defect (2026-09-04): a provider-capped incumbent (its
        # subscription's monthly spend limit hit mid-turn) can no longer
        # commit its own dirty implementation, so the ordinary clean-
        # worktree precondition below refuses forever. This is called
        # as ``checkpoint(cell_id, incumbent_session)`` when (and only
        # when) the dirty incumbent is durably proven provider-capped
        # (see ``_incumbent_provider_capped``); it must perform a
        # MECHANICAL WIP checkpoint of that seat's bound lane -- a git
        # add/commit/push, no model turn involved -- and either return a
        # truthy checkpoint description or raise. No new rotation
        # protocol: the existing dirty-worktree gate is simply given one
        # durable, narrowly-scoped way to resolve itself before
        # refusing.
        #
        # Sol D2 (INFRA-180 packet rework): the callable MUST fail
        # closed -- raise -- unless, at the moment it runs, the cell row
        # still binds ``incumbent_session`` AND the seat's lane lease is
        # Fable-owned (``writer_role == "fable"``) and live. Without that
        # proof a writer transfer racing this same checkpoint could push
        # a Sol-owned or newly rebound lane while the event is journaled
        # against the old incumbent. LeadRotation treats ANY exception
        # from this callable identically -- the existing "could not be
        # checkpointed mechanically" precondition refusal -- so the
        # fail-closed proof needs no new protocol on this side either.
        capped_lane_checkpoint: Callable[[str, str], object] | None = None,
        seat_root_probe: Callable[[str], object | None] | None = None,
        # INFRA-319 (Sol correction C09 round 3): cmux's own per-surface
        # process attribution for a workspace (production wires the
        # seater's ``surface_processes`` over ``CmuxControlPort.
        # workspace_processes``). A scanned root becomes the launch's
        # incarnation ONLY when this attributes it to the exact surface
        # the managed launch created; without it no root is ever
        # promoted into launch provenance.
        seat_surface_processes: (
            Callable[[str], Awaitable[Iterable[object]]] | None
        ) = None,
    ) -> None:
        self._database = database
        self._events = EventStore(database)
        self._wakes = LeadTerminalWakes(database=database, events=self._events)
        self._handoffs = handoffs
        self._cells = cells
        self._bindings = bindings
        self._seater = seater
        self._worktree_state = worktree_state
        self._registration_wait_seconds = registration_wait_seconds
        self._sleep = sleep
        self._renewal_interval_seconds = renewal_interval_seconds
        self._handoff_command = handoff_command
        self._capped_lane_checkpoint = capped_lane_checkpoint
        # INFRA-263 (reopened): the causal seat-pid probe -- production
        # wires ``process_identity.live_claude_root`` -- run once the
        # replacement is seated and BEFORE the registration/trust waits,
        # so the managed launch record names the actual replacement pid
        # that supported ``channel-reconnect`` needs. ``None`` (a legacy
        # or test composition) skips the association step entirely.
        self._seat_root_probe = seat_root_probe
        self._seat_surface_processes = seat_surface_processes

    def rotation_kind(self, cell_id: str) -> RotationKind:
        """INFRA-457: the rotation kind (``"session"`` or ``"account"``)
        a fresh :meth:`rotate` for this cell would select right now, from
        the same durable ``project_cell.handoff_required`` evidence
        ``prepare_takeover`` itself reads. Read-only -- a thin passthrough
        to :meth:`ProjectCellService.rotation_kind` -- so ``rotate-lead
        --json`` can report which branch it is about to take without
        duplicating the derivation or affecting the rotation."""

        return self._cells.rotation_kind(cell_id)

    async def rotate(
        self, cell_id: str, *, rearm_delivered_handoff: bool = False
    ) -> RotationReport:
        """Advance one cell's lead rotation exactly as far as durable
        state allows, resuming idempotently from wherever a prior run
        (or this same run, replayed) left off — up to, but not through,
        a completed rotation's own terminal report (Sol correction
        3c1651df; see the ``transfer_already_committed`` branch below)."""

        row = self._cell_row(cell_id)
        if row is None:
            return self._blocked(
                cell_id, None, phase="precondition",
                failure=f"cell {cell_id!r} does not exist",
            )
        state = str(row["state"])
        if state not in _LIVE_CELL_STATES:
            return self._blocked(
                cell_id, None, phase="precondition",
                failure=f"cell {cell_id!r} is not active (state={state!r})",
            )
        session_raw = row["session_id"]
        if session_raw is None:
            return self._blocked(
                cell_id, None, phase="precondition",
                failure=f"cell {cell_id!r} has no incumbent session",
            )
        project_key = str(row["project_key"])
        incumbent_session = str(session_raw)
        incumbent_profile = (
            str(row["profile_alias"]) if row["profile_alias"] is not None else None
        )
        # INFRA-222: the exact worktree this cell's replacement belongs
        # in -- its own leased issue lane when one is open, the lane
        # cwd otherwise (``cells.rotation_cwd``) -- derived ONCE here
        # from the durable row already in hand, then threaded through
        # every path below (recovery re-seat, the fresh-transfer probe,
        # and the completion report) so all three agree on one answer.
        current_cell = ProjectCell(
            cell_id=cell_id,
            project_key=project_key,
            state=state,
            profile_alias=incumbent_profile or "",
            session_id=uuid.UUID(incumbent_session),
            lane_role=str(row["lane_role"]),
        )
        replacement_cwd = str(self._cells.rotation_cwd(current_cell))

        handoff_id = self._newest_handoff_id(cell_id)
        if handoff_id is None:
            return self._blocked(
                cell_id, None, phase="precondition",
                failure="no handoff has been submitted for this cell",
            )
        handoff = self._handoffs.get(handoff_id)
        if handoff.state not in _RESUMABLE_HANDOFF_STATES:
            return self._blocked(
                cell_id, handoff_id, phase="precondition",
                failure=(
                    f"the newest handoff for this cell is {handoff.state!r}, "
                    "not submitted"
                ),
            )

        replacement_from_handoff = (
            str(handoff.replacement_session_id)
            if handoff.replacement_session_id is not None
            else None
        )
        transfer_already_committed = (
            handoff.state == "acknowledged"
            and replacement_from_handoff is not None
            and replacement_from_handoff == incumbent_session
        )
        # A retry owed an already-delivered automatic completion is a
        # pure read (INFRA-269): answer it before touching the queue so
        # a post-completion rerun journals nothing. Merger correction
        # ec3302f2 packet 8: a rotation that durably completed but
        # crashed before its queue item was released is recognized by
        # that still-present item naming THIS handoff; the item is
        # released here (exactly once, keyed on the handoff, so a newer
        # item for the same cell is never touched) and the completed
        # outcome re-delivered with no other effect.
        if (
            transfer_already_committed
            and not self._attempt_open(handoff_id)
            and (
                self._automatic_completion(handoff_id, incumbent_session)
                or (
                    self._completed_transfer(handoff_id, incumbent_session)
                    and self._queued_for(cell_id, handoff_id)
                )
            )
        ):
            self._leave_rotation_queue(cell_id, handoff_id)
            return await self._already_completed_report(
                cell_id=cell_id,
                handoff_id=handoff_id,
                incumbent_session=incumbent_session,
                incumbent_profile=incumbent_profile,
                cwd=replacement_cwd,
            )

        # INFRA-579 S6: a rotation the operator abandoned
        # (``rotate-lead --abandon``) is closed for good. Its handoff
        # stays the newest row -- still ``acknowledged`` with the retired
        # replacement's identities -- so without this refusal the branch
        # below would re-claim it and re-stage that same retired session.
        # Zero-write: refused before the queue. A new rotation starts
        # from ``request-rotation`` and a fresh handoff.
        if (
            not self._attempt_open(handoff_id)
            and self._newest_closer(handoff_id) == _ABANDONED_EVENT
        ):
            return self._blocked(
                cell_id,
                handoff_id,
                phase="precondition",
                failure=(
                    f"the rotation for handoff {handoff_id!r} was abandoned "
                    "(rotate-lead --abandon); nothing was transferred or "
                    "launched. Start a new rotation with "
                    f"request-rotation --cell {cell_id} and a fresh "
                    "submit-handoff"
                ),
            )

        # INFRA-330: refuse to admit a NEW rotation attempt into the
        # host-wide FIFO -- the step that leads to staging and seating a
        # replacement -- while the system is durably wound down, off,
        # blocked, or resuming. The already-completed report above is
        # still delivered and its queue item still released while held
        # (that retires durable state; it launches nothing), but nothing
        # from here on ever proceeds. Zero-write: nothing has been
        # queued, staged, or transferred yet.
        hold = system_hold(self._database)
        if hold is not None:
            return self._blocked(cell_id, handoff_id, phase="system_held", failure=hold)

        # INFRA-302: enter the host-wide rotation FIFO (deduplicated by
        # cell) and proceed only as its head. Every path below -- the
        # recovery re-seat, the capped-lane checkpoint, the fresh
        # transfer and the profile selection inside it -- runs only for
        # the one admitted cell, so a second project can never observe
        # the head's subscription as free.
        head, bound_handoff, deferred_for_reseat = self._enter_rotation_queue(
            cell_id, handoff_id
        )
        if deferred_for_reseat:
            # Sol f43f4cad finding P3: a live failed-launch reseat owns
            # the host-wide recovery slot. No queue row was inserted for
            # this cell -- the reseat's own admission check reads
            # ``rotation_queue`` for emptiness, so leaving no row here
            # is what lets it finish instead of refusing forever.
            # Nothing was transferred or launched; the daemon re-enters
            # the queue fresh on its next tick.
            return self._blocked(
                cell_id,
                handoff_id,
                phase="waiting_for_reseat",
                failure=_LIVE_RESEAT_REFUSAL,
            )
        if head != cell_id:
            return self._blocked(
                cell_id, handoff_id, phase="queued",
                failure=(
                    f"rotation queued behind cell {head!r}: one host-wide "
                    "rotation runs at a time; nothing was transferred or "
                    "launched and the daemon drains the queue in order"
                ),
            )
        if bound_handoff != handoff_id:
            # Merger correction 28fdca75 packet 3: cell-id equality alone
            # never admits a rotation. The head item is still bound to an
            # OLDER handoff whose attempt is live-owned (rebinding was
            # refused), so a rotation for this newer handoff is a
            # duplicate against that owner: refused at phase "claim",
            # side-effect free -- no staging, no permit revocation, no
            # release -- until the owner finishes, yields or expires.
            return self._blocked(
                cell_id,
                handoff_id,
                phase="claim",
                failure=(
                    f"rotation for handoff {handoff_id!r} refused: the cell's "
                    f"queue item is owned by the live rotation of handoff "
                    f"{bound_handoff!r}; nothing was transferred or launched"
                ),
            )
        report = await self._rotate_at_head(
            cell_id=cell_id,
            handoff_id=handoff_id,
            handoff=handoff,
            project_key=project_key,
            incumbent_session=incumbent_session,
            incumbent_profile=incumbent_profile,
            current_cell=current_cell,
            replacement_cwd=replacement_cwd,
            rearm_delivered_handoff=rearm_delivered_handoff,
        )
        self._settle_queue_item(cell_id, handoff_id, report)
        return report

    def _settle_queue_item(
        self, cell_id: str, handoff_id: str, report: RotationReport
    ) -> None:
        """Release or retain the head item for ``report`` (Merger
        correction ec3302f2 packet 7).

        Only a proven terminal disposition releases the item, and only
        when no other invocation still owns the worker. A ``complete``
        report already released it atomically with its completion
        journal. A duplicate refused at ``claim`` is side-effect free.
        A pending report, a capacity wait, and every retryable failure
        (a refused/failed transfer or acknowledgement, a seat that
        could not be activated, a completion journaled elsewhere)
        retain the same item in the same order -- stamped so the daemon
        paces its retry -- and no second rotation can begin while it is
        the head.
        """

        if report.pending or report.phase in ("complete", "claim"):
            return
        if report.phase in ("waiting_for_capacity", "waiting_for_reseat"):
            # Sol f43f4cad finding P3: a reseat staged inside the claim
            # window defers exactly like a capacity wait -- the head
            # item is retained and re-stamped, never released, so the
            # daemon retries it without the rotation losing its place.
            self._mark_retry(cell_id)
            return
        if report.phase in (
            "transfer",
            "seat",
            "seat_pid",
            "channel_registration",
            "channel_trust",
            "completed_elsewhere",
        ):
            self._mark_retry(cell_id)
            return
        if self._attempt_open(handoff_id):
            # Another invocation owns the worker for this very item; a
            # bystander's refusal never releases it.
            return
        self._leave_rotation_queue(cell_id, handoff_id)

    async def _rotate_at_head(
        self,
        *,
        cell_id: str,
        handoff_id: str,
        handoff: HandoffRecord,
        project_key: str,
        incumbent_session: str,
        incumbent_profile: str | None,
        current_cell: ProjectCell,
        replacement_cwd: str,
        rearm_delivered_handoff: bool,
    ) -> RotationReport:
        """The rotation body proper, run only by the queue head."""

        replacement_from_handoff = (
            str(handoff.replacement_session_id)
            if handoff.replacement_session_id is not None
            else None
        )
        transfer_already_committed = (
            handoff.state == "acknowledged"
            and replacement_from_handoff is not None
            and replacement_from_handoff == incumbent_session
        )
        staged_replacement = (
            replacement_from_handoff
            if handoff.state == "acknowledged"
            and replacement_from_handoff is not None
            and replacement_from_handoff != incumbent_session
            else None
        )
        if staged_replacement is not None and self._replacement_was_abandoned(
            handoff_id, staged_replacement
        ):
            # INFRA-579 S6 convergence: a bounded relaunch journaled this
            # replacement abandoned but crashed before the fresh handoff
            # superseded this one. Finish that SAME relaunch (every step
            # is idempotent) under the claim, never re-stage the session.
            refusal, claim_token = self._claim_attempt(
                cell_id, handoff_id, check_reseat=False
            )
            if refusal is not None:
                return self._blocked(
                    cell_id, handoff_id, phase="claim", failure=refusal
                )
            return await self._relaunch_replacement(
                cell_id=cell_id,
                handoff_id=handoff_id,
                handoff=handoff,
                replacement_session=staged_replacement,
                claim_token=claim_token,
            )
        stop = (
            self._relaunch_stop(cell_id, handoff_id, staged_replacement)
            if staged_replacement is not None and self._attempt_open(handoff_id)
            else None
        )
        if stop == "registered" and await self._seat_pid_matches_now(
            cell_id, str(staged_replacement)
        ):
            # INFRA-579 round 4: the registered replacement's pid now
            # matches its surface (a read-only probe said so). Fall
            # through to the claimed path, which associates it and
            # completes the rotation (withdrawing the decision).
            stop = None
        if stop is not None:
            # INFRA-579 S6: the bounded relaunch is spent -- this
            # rotation's last replacement also never registered, or it
            # registered but its pid never matched its surface (never
            # relaunched). Stop the takeover/pending loop: refused before
            # any claim, so every later tick writes nothing until the
            # operator runs ``rotate-lead --abandon`` (or the replacement
            # registers, or its pid matches, late).
            return self._abandon_required(
                cell_id,
                handoff_id,
                replacement_session=str(staged_replacement),
                profile=handoff.replacement_profile_alias,
                registered=stop == "registered",
            )
        if (
            handoff.state == "acknowledged"
            and replacement_from_handoff is not None
            and replacement_from_handoff != incumbent_session
            and handoff.replacement_profile_alias is not None
            and self._attempt_open(handoff_id)
        ):
            # INFRA-302 visible takeover in flight: the replacement is
            # durably selected (acknowledged identities + permit) and
            # its visible seat may already be staged beside the
            # incumbent, but the transfer has not committed. Resume the
            # staged seat's proofs and commit the transfer once they
            # hold; the incumbent still owns the cell until then.
            #
            # Merger correction 9c9f9386 packet 4: EVERY resumption takes
            # the same exclusive claim the pre-acknowledgement window
            # takes, before any staging, launch, trust or transfer
            # effect. A fresh invocation arriving while the owner is
            # live and mid-flight is a duplicate racing its seat effects
            # and is refused side-effect free at phase "claim"; an owner
            # that already yielded control (its journaled pending or
            # yielded marker, see ``_claim_attempt``) or expired is taken
            # over atomically, so of any number of concurrent resumers
            # exactly one drives the staged seat and the commit.
            refusal, claim_token = self._claim_attempt(cell_id, handoff_id)
            if refusal is not None:
                return self._blocked(
                    cell_id, handoff_id, phase="claim", failure=refusal
                )
            # Reviewer correction packet 8 (staged authority expiry):
            # re-derive the replacement's identities through
            # ``prepare_takeover`` under the claim just taken, on EVERY
            # resumption -- a still-live first-turn permit returns the
            # SAME acknowledged identities unchanged (the common,
            # cheap case); an expired one is renewed in place there, or
            # the stale staged seat is left for the residual sweep and
            # a fresh handoff filed here instead of ever staging
            # another workspace under authority that can no longer
            # pass proof.
            try:
                resumed_session, resumed_profile = self._cells.prepare_takeover(
                    cell_id, handoff_id
                )
            except RotationBlocked as error:
                self._close_claimed_attempt(cell_id, handoff_id)
                if str(error).startswith(EXPIRED_TAKEOVER_MESSAGE):
                    return self._request_fresh_handoff(
                        cell_id=cell_id,
                        consumed_handoff_id=handoff_id,
                        project_key=project_key,
                        incumbent_session=incumbent_session,
                        incumbent_profile=incumbent_profile,
                        worktree=self._worktree_state(project_key),
                        rearm_delivered=rearm_delivered_handoff,
                    )
                return self._blocked(
                    cell_id, handoff_id, phase="transfer", failure=str(error)
                )
            return await self._seat(
                cell_id=cell_id,
                handoff_id=handoff_id,
                project_key=project_key,
                replacement_session=str(resumed_session),
                profile_alias=resumed_profile,
                claim_token=claim_token,
                cwd=replacement_cwd,
                resume=False,
                commit_transfer=True,
            )
        if transfer_already_committed and self._attempt_open(handoff_id):
            # The writer transfer and its clean-worktree precondition already
            # committed. Recovery now owns only seating the recorded session;
            # re-deriving an issue worktree can neither make that safer nor
            # undo it, and coordinator cells legitimately have several lanes.
            #
            # Merger correction 28fdca75 packet 3: post-transfer seating,
            # retirement and completion are owned effects too. The resume
            # takes the exclusive claim first: a duplicate arriving while
            # the owner is still live (stalled in close_retired, say) is
            # refused at phase "claim" with zero effects; a yielded or
            # expired owner is taken over atomically.
            refusal, claim_token = self._claim_attempt(cell_id, handoff_id)
            if refusal is not None:
                return self._blocked(
                    cell_id, handoff_id, phase="claim", failure=refusal
                )
            return await self._seat(
                cell_id=cell_id,
                handoff_id=handoff_id,
                project_key=project_key,
                replacement_session=incumbent_session,
                profile_alias=incumbent_profile,
                claim_token=claim_token,
                cwd=replacement_cwd,
            )

        # INFRA-269: after a bounded pending return, the daemon's
        # continuation can close this attempt on its own; the rows then
        # look exactly like an already-consumed handoff (``_attempt_open``
        # is False). A rerun is a retry of that rotation, not a new
        # request: re-deliver the completed outcome with zero state
        # changes instead of filing a fresh handoff request.
        if transfer_already_committed and self._automatic_completion(
            handoff_id, incumbent_session
        ):
            return await self._already_completed_report(
                cell_id=cell_id,
                handoff_id=handoff_id,
                incumbent_session=incumbent_session,
                incumbent_profile=incumbent_profile,
                cwd=replacement_cwd,
            )

        # Sol D2 (INFRA-180 packet rework): a checkpoint mutation is
        # taken by EITHER shape below only from behind this cell's
        # exclusive rotation claim -- acquired HERE, before the
        # checkpoint callable ever runs, so two concurrent rotations can
        # never both mutate the incumbent's git lane. ``held_claim``
        # threads the acquired token through to the final ``else``
        # branch below (reused there rather than re-acquired, which
        # would otherwise see its own open attempt and refuse itself);
        # every return between this point and that reuse must close the
        # attempt it opened (see ``_close_claimed_attempt``) so a
        # blocked/awaiting report never leaves the next rotation refused
        # at phase "claim" until the claim ages out.
        held_claim: str | None = None
        worktree = self._worktree_state(project_key)
        if worktree.dirty:
            if (
                self._capped_lane_checkpoint is not None
                and self._incumbent_provider_capped(cell_id, incumbent_session)
            ):
                refusal, claim_token = self._claim_attempt(cell_id, handoff_id)
                if refusal is not None:
                    return self._blocked(
                        cell_id, handoff_id, phase="claim", failure=refusal
                    )
                held_claim = claim_token
                try:
                    checkpoint = self._capped_lane_checkpoint(
                        cell_id, incumbent_session
                    )
                except Exception as error:  # mechanical checkpoint refused
                    self._close_claimed_attempt(cell_id, handoff_id)
                    return self._blocked(
                        cell_id,
                        handoff_id,
                        phase="precondition",
                        failure=(
                            "provider-capped lane could not be checkpointed "
                            f"mechanically: {type(error).__name__}: {error}"
                        ),
                    )
                self._record_capped_lane_checkpoint(
                    cell_id=cell_id,
                    handoff_id=handoff_id,
                    incumbent_session=incumbent_session,
                    checkpoint=checkpoint,
                )
                # Re-measure: the checkpoint is the only thing that can
                # have changed the worktree since the read above.
                worktree = self._worktree_state(project_key)
            if worktree.dirty:
                if held_claim is not None:
                    self._close_claimed_attempt(cell_id, handoff_id)
                return self._blocked(
                    cell_id,
                    handoff_id,
                    phase="precondition",
                    failure=(
                        "project worktree has uncommitted changes; "
                        "rotation refused"
                    ),
                )
        # Sol correction (INFRA-180 packet C2): ``WorktreeCustodian.
        # checkpoint`` commits BEFORE it pushes. If that push crashes,
        # the next rotation sees a CLEAN tree (the commit already
        # landed) and would otherwise fall straight through to the
        # generic HEAD/origin refusal below, forever -- the
        # custodian's own repeat-safe retry (recognize the existing
        # WIP commit, re-push, re-record, never a second commit) is
        # reachable only through the same checkpoint callable, and
        # nothing else calls it. Recognized ONLY by the EXACT shape a
        # crashed checkpoint leaves behind -- a capped incumbent, a
        # checkpoint callable configured, and HEAD's own commit
        # message equal to THIS seat's WIP template -- so an
        # unrelated clean unpushed commit (any other message, no cap,
        # or no callable) falls through unchanged to the strict
        # refusal below.
        elif (
            worktree.head
            and worktree.head != worktree.origin_head
            and self._capped_lane_checkpoint is not None
            and self._incumbent_provider_capped(cell_id, incumbent_session)
            and worktree.head_message.strip()
            == WIP_MESSAGE_TEMPLATE.format(
                issue=self._cells._resolve_owned_issue(current_cell)
            )
        ):
            refusal, claim_token = self._claim_attempt(cell_id, handoff_id)
            if refusal is not None:
                return self._blocked(
                    cell_id, handoff_id, phase="claim", failure=refusal
                )
            held_claim = claim_token
            try:
                checkpoint = self._capped_lane_checkpoint(
                    cell_id, incumbent_session
                )
            except Exception as error:  # mechanical checkpoint refused
                self._close_claimed_attempt(cell_id, handoff_id)
                return self._blocked(
                    cell_id,
                    handoff_id,
                    phase="precondition",
                    failure=(
                        "provider-capped lane could not be checkpointed "
                        f"mechanically: {type(error).__name__}: {error}"
                    ),
                )
            self._record_capped_lane_checkpoint(
                cell_id=cell_id,
                handoff_id=handoff_id,
                incumbent_session=incumbent_session,
                checkpoint=checkpoint,
                shape="clean_wip_retry",
            )
            # Re-measure: the retry's push is the only thing that can
            # have changed the worktree since the read above.
            worktree = self._worktree_state(project_key)
        # ``origin_head == ""`` means the leased issue branch has no
        # remote counterpart (rev-parse of the remote-tracking ref
        # failed) — a clean zero-work seat can never push one into
        # existence just to satisfy this gate. When that is so AND HEAD
        # is a proven ancestor of the fetched integration head, zero
        # implementation delta is proven and the handoff needs no
        # remote checkpoint: local implementation commits are never
        # ancestors of ``origin/HEAD``, so an ancestor HEAD can only be
        # the (possibly older, still-reachable) integration head itself
        # — equality is just the trivial ancestor case. Any remote
        # issue branch (``origin_head != ""``) or any unproven/absent
        # ancestor relationship keeps today's strict refusal verbatim —
        # and a broken git probe still refuses because ``head`` itself
        # resolves to "".
        zero_work = (
            worktree.origin_head == ""
            and worktree.head != ""
            and worktree.head_is_integration_ancestor
        )
        if worktree.head != worktree.origin_head and not zero_work:
            if held_claim is not None:
                self._close_claimed_attempt(cell_id, handoff_id)
            return self._blocked(
                cell_id, handoff_id, phase="precondition",
                failure=(
                    "project HEAD does not match the pushed origin branch "
                    "head; push before rotating"
                ),
            )

        # Sol INFRA-192: a submitted-but-never-consumed handoff can still
        # be STALE — its mechanically derived facts (branch/HEAD) or the
        # issue it presumes is still in flight can predate reality (the
        # issue already merged, or the worktree moved on). Never
        # acknowledged merely for having gone unconsumed: route into the
        # SAME fresh-handoff request path the already-consumed handoff
        # uses, before any claim/transfer/ack work is attempted.
        if handoff.state == "submitted":
            stale_evidence = self._stale_submitted_handoff_evidence(
                handoff, project_key, worktree
            )
            if stale_evidence is not None:
                if held_claim is not None:
                    self._close_claimed_attempt(cell_id, handoff_id)
                return self._request_fresh_handoff(
                    cell_id=cell_id,
                    consumed_handoff_id=handoff_id,
                    project_key=project_key,
                    incumbent_session=incumbent_session,
                    incumbent_profile=incumbent_profile,
                    worktree=worktree,
                    stale_evidence=stale_evidence,
                    rearm_delivered=rearm_delivered_handoff,
                )

        if transfer_already_committed:
            # cells.rotate()'s transactional transfer already committed
            # on a prior pass: the durable cell session/profile ARE this
            # handoff's replacement. The cell/handoff rows alone cannot
            # say WHICH pass produced that shape — an in-flight rotation
            # resuming after a crash or a registration wait looks
            # byte-identical to an old, fully reported rotation whose
            # handoff merely remains the newest row (Sol correction
            # 3c1651df: the live defect — a stale acknowledged handoff
            # returned ok=true for a brand-new rotate-lead request while
            # nothing rotated). The attempt journal is the durable
            # discriminator: every rotation journals
            # ``lead_rotation.attempt`` (write-ahead, before the
            # transfer) and closes it with ``lead_rotation.completed``
            # alongside the one ``complete`` report. An OPEN attempt for
            # this handoff means the in-flight rotation may resume
            # through the seat/registration phases below; no open
            # attempt means the handoff was already consumed (or predates
            # the attempt journal) and can never satisfy a new request.
            # It still never satisfies THIS request — but instead of a
            # terminal operator instruction, the rotation itself files
            # the fresh durable handoff request with the incumbent and
            # journals its awaiting marker, so the one Harness-owned
            # rotate invocation resumes automatically on the submission
            # (Sol 52d15493).
            if held_claim is not None:
                self._close_claimed_attempt(cell_id, handoff_id)
            return self._request_fresh_handoff(
                cell_id=cell_id,
                consumed_handoff_id=handoff_id,
                project_key=project_key,
                incumbent_session=incumbent_session,
                incumbent_profile=incumbent_profile,
                worktree=worktree,
                rearm_delivered=rearm_delivered_handoff,
            )
        else:
            # Sol 524a38ed finding 3: the claim is acquired atomically,
            # BEFORE cells.rotate or any runner/seat launch, so two
            # concurrent rotate-lead processes can never both transfer.
            # Sol D2 (INFRA-180 packet rework): a checkpoint shape above
            # may already have acquired -- and must keep -- this SAME
            # claim; re-acquiring it here would see our own still-open
            # attempt and refuse ourselves, so an early-held token is
            # reused verbatim instead.
            if held_claim is None:
                # Sol f43f4cad finding P3, item 2: re-read the reseat
                # table inside this SAME claim transaction, right
                # before a brand-new transfer would execute -- a
                # reseat could have staged in the window between this
                # cell's admission (``_enter_rotation_queue``) and this
                # claim. The queue row this cell already holds as head
                # is left exactly as-is (retried, not released), so it
                # keeps its FIFO position for the next tick.
                refusal, claim_token = self._claim_attempt(
                    cell_id, handoff_id, check_reseat=True
                )
                if refusal == _LIVE_RESEAT_REFUSAL:
                    self._mark_retry(cell_id)
                    return self._blocked(
                        cell_id,
                        handoff_id,
                        phase="waiting_for_reseat",
                        failure=refusal,
                    )
                if refusal is not None:
                    return self._blocked(
                        cell_id, handoff_id, phase="claim", failure=refusal
                    )
            else:
                claim_token = held_claim
            assert claim_token is not None
            # INFRA-222 (the live 2026-09-01 rotation defect): the
            # acknowledgement turn below can run arbitrarily long, and
            # this handoff's recorded branch/HEAD were derived whenever
            # it was submitted -- possibly well before now. Re-probe the
            # LEASED worktree (the same path the replacement is about to
            # launch into) immediately before spending that turn on it.
            # Every handoff's branch/head are themselves mechanically
            # derived in the first place (``derived_handoff_document``
            # never takes them from the incumbent's own account), so a
            # HEAD that merely advanced is refreshed and persisted here
            # rather than refused; only a branch mismatch or a failed
            # probe (fail-closed to "" by the worktree probe) can never
            # be repaired this way and refuses outright.
            lease_probe = self._worktree_state(replacement_cwd)
            try:
                require_current_head(
                    handoff.document, branch=lease_probe.branch, head=lease_probe.head
                )
            except HandoffStale as stale:
                if (
                    not lease_probe.branch
                    or not lease_probe.head
                    or lease_probe.branch != handoff.document.branch
                ):
                    # INFRA-269: a pre-transfer refusal from behind the
                    # claim; close the attempt so a rerun is not refused
                    # at phase "claim" until the claim ages out.
                    self._close_claimed_attempt(cell_id, handoff_id)
                    return self._blocked(
                        cell_id,
                        handoff_id,
                        phase="transfer",
                        failure=(
                            f"leased worktree {replacement_cwd} failed "
                            f"currency verification for handoff "
                            f"{handoff_id!r}: {stale}; submit a fresh "
                            "handoff for this cell and retry rotate-lead"
                        ),
                    )
                refreshed_document = refresh_handoff_head(
                    handoff.document,
                    branch=lease_probe.branch,
                    head=lease_probe.head,
                )
                handoff = self._handoffs.refresh(handoff_id, refreshed_document)
            # Sol 04d013b0 finding 4: the acknowledgement runner stream
            # inside cells.rotate has no upper bound and no seam for
            # LeadRotation to renew from within, so a concurrent
            # heartbeat task brackets the whole awaited transfer —
            # renewals interleave only between transactions, and a live
            # slow owner is never mistaken for a dead one.
            heartbeat = asyncio.ensure_future(
                self._renew_periodically(cell_id, handoff_id, claim_token)
            )
            try:
                preflight = self._resume_command_preflight(project_key, cell_id)
                # INFRA-302 operator correction: select and durably bind
                # the replacement WITHOUT a headless turn; the visible
                # seat staged below is its first and only surface, and
                # the transfer commits only after that seat is proven.
                staged_session, staged_profile = self._cells.prepare_takeover(
                    cell_id, handoff_id, preflight=preflight
                )
            except RotationBlocked as error:
                # INFRA-269: ``cells.rotate`` raises only before its
                # transfer commits, so this claimed attempt closes too.
                self._close_claimed_attempt(cell_id, handoff_id)
                if str(error).startswith(NO_REPLACEMENT_PROFILE_MESSAGE):
                    # INFRA-302: no globally free profile with fresh
                    # capacity. Nothing launched; the head item stays
                    # queued and the daemon retries it when a profile
                    # later proves eligible.
                    self._mark_retry(cell_id)
                    return self._blocked(
                        cell_id,
                        handoff_id,
                        phase="waiting_for_capacity",
                        failure=str(error),
                    )
                if _refusal_code(error) == TEMPLATE_UNRESOLVED:
                    # INFRA-579 S7: the replacement's CURRENT role template
                    # does not resolve. Nothing was reserved or launched
                    # (the preflight runs before the permit); the attempt
                    # closed above and the head item is retried, so the
                    # rotation yields until the template is fixed.
                    return _rotation_refused(
                        TEMPLATE_UNRESOLVED,
                        cell_id=cell_id,
                        handoff_id=handoff_id,
                        phase="transfer",
                        failure=str(error),
                    )
                return self._blocked(
                    cell_id, handoff_id, phase="transfer", failure=str(error)
                )
            finally:
                heartbeat.cancel()
                with suppress(asyncio.CancelledError):
                    await heartbeat
            # Renewal at the phase transition: the replacement is
            # durably selected; its visible seat is staged next.
            self._renew(cell_id, handoff_id, claim_token, phase="staged")
            return await self._seat(
                cell_id=cell_id,
                handoff_id=handoff_id,
                project_key=project_key,
                replacement_session=str(staged_session),
                profile_alias=staged_profile,
                claim_token=claim_token,
                cwd=replacement_cwd,
                resume=False,
                commit_transfer=True,
            )

    async def resume_on_submission(
        self, handoff: HandoffRecord
    ) -> RotationReport | None:
        """Continue an awaiting rotation the moment its fresh handoff is
        durably submitted (Sol 52d15493).

        The event-driven continuation the handoff submission path drives
        through :meth:`HandoffService.subscribe`'s post-commit signal:
        when the submitted handoff's cell holds an OPEN awaiting marker
        (journaled by the consumed-handoff branch of :meth:`rotate`),
        exactly one caller CAS-closes it and re-drives the SAME durable
        rotation — the fresh submitted handoff is now the cell's newest,
        so the ordinary claim/transfer/seat phases run and change both
        the profile and the session. Returns ``None`` for every ordinary
        submission (no awaiting rotation, or a raced resumer already
        claimed it): the continuation machinery never fires outside a
        rotation-requested handoff.
        """

        if handoff.state != "submitted":
            return None
        if not self._claim_awaiting_resumption(
            handoff.cell_id, handoff.handoff_id
        ):
            return None
        return await self.rotate(handoff.cell_id)

    def _request_fresh_handoff(
        self,
        *,
        cell_id: str,
        consumed_handoff_id: str,
        project_key: str,
        incumbent_session: str,
        incumbent_profile: str | None,
        worktree: WorktreeState,
        stale_evidence: dict[str, str] | None = None,
        rearm_delivered: bool = False,
    ) -> RotationReport:
        """File the fresh durable handoff request and report awaiting.

        Reuses the EXISTING request channel end to end — nothing new is
        invented: ``cells.request_checkpoint`` marks the cell
        ``handoff_required``, journals the ``project_cell.
        handoff_required`` evidence, and persists the ``handoff_requests``
        row; the deduplicated ``handoff_required`` terminal wake (bound
        to that same evidence identity, exactly as the cells direct path
        binds it) rides the existing outbox/intake delivery to wake the
        incumbent. The request reason carries every mechanically derived
        handoff fact, so the incumbent is asked ONLY for the
        non-derivable content. Idempotent: a repeat call while the cell
        already awaits re-reports the same request without duplicating
        the row, the wake, or the awaiting marker.

        ``stale_evidence`` is set only by the staleness gate in
        :meth:`rotate` (INFRA-192): a submitted-but-never-consumed
        handoff whose mechanical facts disagree with durable/worktree
        reality. Its compact dict is folded into the SAME durably
        journaled reason (rather than a new mechanism), so the evidence
        that justified refusing the handoff survives on the
        ``handoff_requests`` row and the terminal wake.
        """

        issue_id, issue_state = self._inflight_issue(project_key)
        kind = (
            "lead_rotation:stale_handoff_detected"
            if stale_evidence is not None
            else "lead_rotation:fresh_handoff_required"
        )
        reason = (
            f"{kind} "
            f"consumed={consumed_handoff_id} cell={cell_id} "
            f"project={project_key} session={incumbent_session} "
            f"profile={incumbent_profile} issue={issue_id} "
            f"issue_state={issue_state} branch={worktree.branch} "
            f"head={worktree.head}; "
        )
        if stale_evidence is not None:
            evidence = " ".join(f"{k}={v}" for k, v in stale_evidence.items())
            reason += f"stale_evidence: {evidence}; "
        reason += (
            "every mechanical handoff field is "
            "derived from durable state — provide only "
            f"{NON_DERIVABLE_HANDOFF_CONTENT} "
            f"({self._handoff_command}); the rotation resumes "
            "automatically on the durable submission"
        )
        filed = self._cells.request_checkpoint(cell_id, reason)
        request_id = self._newest_handoff_request_id(cell_id)
        if request_id is None:
            # Nothing was filed and nothing is pending (e.g. a paused
            # cell the request channel refuses): fail closed exactly as
            # before rather than reporting an awaiting state no durable
            # row backs.
            if stale_evidence is not None:
                context = (
                    f"handoff {consumed_handoff_id!r} is stale relative to "
                    "durable state and cannot satisfy this rotation"
                )
            else:
                context = (
                    f"handoff {consumed_handoff_id!r} already completed a "
                    "rotation onto the current incumbent "
                    f"({incumbent_profile!r} / {incumbent_session})"
                )
            return self._blocked(
                cell_id,
                consumed_handoff_id,
                phase="precondition",
                failure=(
                    f"{context} and a "
                    "fresh handoff request could not be filed "
                    f"(request_checkpoint refused, filed={filed}); submit "
                    "a fresh handoff for this cell, then retry rotate-lead"
                ),
            )
        wake = self._commit_handoff_request_wake(
            cell_id=cell_id,
            project_key=project_key,
            issue_id=issue_id,
            incumbent_session=incumbent_session,
            incumbent_profile=incumbent_profile,
            reason=reason,
        )
        if rearm_delivered and wake is not None:
            latest = self._database.execute(
                "SELECT wake_id FROM lead_terminal_wakes WHERE cell_id = ? "
                "AND session_id = ? AND kind = 'handoff_required' "
                "AND (wake_id = ? OR turn_key LIKE ?) "
                "ORDER BY rowid DESC LIMIT 1",
                (
                    cell_id,
                    incumbent_session,
                    wake.wake_id,
                    f"handoff-retry:{request_id}:%",
                ),
            ).fetchone()
            source = self._wakes.get(str(latest["wake_id"])) if latest else wake
            if source.state == "delivered":
                self._wakes.commit(
                    TerminalWakeInput(
                        project_key=project_key,
                        issue_id=issue_id,
                        cell_id=cell_id,
                        session_id=uuid.UUID(incumbent_session),
                        profile_alias=incumbent_profile or "unknown",
                        turn_key=(
                            f"handoff-retry:{request_id}:{source.wake_id}"
                        ),
                        kind="handoff_required",
                        reason=reason,
                    )
                )
        self._journal_awaiting(cell_id, consumed_handoff_id, request_id)
        return RotationReport(
            ok=False,
            phase="awaiting_handoff",
            cell_id=cell_id,
            handoff_id=consumed_handoff_id,
            request_id=request_id,
        )

    def _stale_submitted_handoff_evidence(
        self,
        handoff: HandoffRecord,
        project_key: str,
        worktree: WorktreeState,
    ) -> dict[str, str] | None:
        """Compare a SUBMITTED handoff's mechanically derived facts
        against current durable/worktree reality (INFRA-192: a stale
        submitted handoff was consumed for rotation whose derived
        branch/HEAD and next action predated the issue's completed
        merge).

        - the document's ``branch`` no longer matching the current
          worktree branch is enough alone;
        - the document's first ``commits`` entry (HEAD at submission)
          matching neither the current worktree HEAD nor the fetched
          origin HEAD is enough alone;
        - the issue criterion is narrower, and deliberately does NOT use
          "the project's current admitted issue" (a cell can carry
          several issue lanes, and a legitimate handoff can correctly
          say "issue X is done; next action: dispatch the next admitted
          issue" — INFRA-184 correction). Instead it parses the ONE
          issue identity/state the document itself recorded at
          submission from ``status`` (written by
          ``handoffs.derived_handoff_document`` as
          ``"issue {id} is {state}; ..."``, via
          ``_STATUS_ISSUE_PATTERN``). The criterion applies ONLY when
          that parse succeeds AND the recorded state was itself
          in-progress (``_IN_PROGRESS_ISSUE_STATES``) — i.e. the
          handoff itself presumed ongoing implementation on that issue.
          When it applies, THAT issue's CURRENT ``admitted_issues.state``
          is looked up by issue id (never "most recently updated", which
          a newly admitted sibling issue could poison); stale iff it no
          longer equals the recorded state (e.g. in_development -> done).
          A status line that does not parse, or records a
          non-in-progress state (``done``/unknown/no issue), leaves the
          issue criterion inapplicable — branch/HEAD still apply.

        Returns a compact evidence dict (``handoff_head``,
        ``current_head``, ``handoff_branch``, ``current_branch``,
        ``issue_state``, the last being the recorded issue's CURRENT
        state or ``"n/a"`` when the criterion did not apply) when stale,
        ``None`` when the handoff is fresh.
        """

        document = handoff.document
        handoff_head = document.commits[0]
        branch_stale = document.branch != worktree.branch
        head_stale = handoff_head not in (worktree.head, worktree.origin_head)

        issue_state = "n/a"
        issue_stale = False
        match = _STATUS_ISSUE_PATTERN.match(document.status)
        if match is not None:
            recorded_issue_id, recorded_state = match.group(1), match.group(2)
            if recorded_state in _IN_PROGRESS_ISSUE_STATES:
                issue_state = self._issue_state_by_id(recorded_issue_id, project_key)
                issue_stale = issue_state != recorded_state

        if not (branch_stale or head_stale or issue_stale):
            return None
        return {
            "handoff_head": handoff_head,
            "current_head": worktree.head,
            "handoff_branch": document.branch,
            "current_branch": worktree.branch,
            "issue_state": issue_state,
        }

    def _incumbent_provider_capped(self, cell_id: str, incumbent_session: str) -> bool:
        """Durable, fail-closed proof that the CURRENT incumbent session
        is provider-capped (a monthly-spend or other subscription limit
        the provider itself raised -- never a context/stall/operator
        rotation).

        Sol D3 (INFRA-180 packet rework): ``cells.report_provider_limit``
        skips appending a fresh ``project_cell.handoff_required`` event
        when the cell is ALREADY ``handoff_required`` (e.g. for an
        ordinary context/stall handoff) -- it still durably persists the
        authoritative ``provider.limit`` "seat_report" evidence, but a
        proof reading only the newest ``handoff_required`` event can
        keep seeing that earlier, non-cap reason forever and never
        recognize the newly persisted cap. True when EITHER of two
        INDEPENDENT newest-of-type proofs holds:

        - (the original rule) the newest ``project_cell.handoff_required``
          event's ``reason`` names the subscription-limit family
          (``"subscription_limit"`` or ``"subscription_limit:<kind>"``)
          AND its ``session_id`` is this incumbent's; or
        - the newest ``provider.limit`` event for this cell carries
          ``phase == "seat_report"``, ``limit_kind == "monthly_spend"``,
          AND ``session_id`` is this incumbent's -- exactly the shape
          ``cells.report_provider_limit`` appends, whether or not it
          also appended a fresh ``handoff_required`` event alongside it.

        Each proof reads only its OWN event type's newest row -- a
        recognizable, durable evidence identity is never invented, and
        neither proof leaks into the other's session/recency check. A
        stale cap recorded against a since-rotated session, a foreign
        session on either event, a non-cap handoff reason, a missing
        row, or malformed payload JSON all fail closed to False so the
        mechanical checkpoint is never taken for an ordinary dirty
        worktree.
        """

        if self._newest_handoff_required_names_the_cap(cell_id, incumbent_session):
            return True
        return self._newest_seat_report_names_the_cap(cell_id, incumbent_session)

    def _newest_handoff_required_names_the_cap(
        self, cell_id: str, incumbent_session: str
    ) -> bool:
        """The original D2/C2 proof: the newest
        ``project_cell.handoff_required`` event's ``reason`` names the
        subscription-limit family and its ``session_id`` is this
        incumbent's. Reads the same event/payload shape
        ``cells._require_handoff`` already writes for its cap path --
        never reimplemented, just read back."""

        row = self._database.execute(
            "SELECT payload_json FROM events "
            "WHERE aggregate_type = 'project_cell' AND aggregate_id = ? "
            "AND event_type = 'project_cell.handoff_required' "
            "ORDER BY sequence DESC LIMIT 1",
            (cell_id,),
        ).fetchone()
        if row is None:
            return False
        payload = _payload_object(row["payload_json"])
        if payload is None:
            return False
        reason = payload.get("reason")
        if not _names_subscription_limit(reason):
            return False
        session_id = payload.get("session_id")
        return isinstance(session_id, str) and session_id == incumbent_session

    def _newest_seat_report_names_the_cap(
        self, cell_id: str, incumbent_session: str
    ) -> bool:
        """The D3 proof: the newest ``provider.limit`` event for this
        cell is the classic-seat "seat_report" family
        ``cells.report_provider_limit`` appends -- ``phase ==
        "seat_report"``, ``limit_kind`` in ``("fable", "monthly_spend")``
        -- and its ``session_id`` is this incumbent's. Fails closed for
        any other ``limit_kind`` (including ``None`` and ``"session"``,
        which names no durable capacity family). Consumes the
        authoritative evidence that call ALWAYS persists (unlike
        ``project_cell.handoff_required``, which it skips appending a
        second time for an already-``handoff_required`` cell), so a
        current-session cell already ``handoff_required`` for some
        earlier, unrelated reason still becomes cap-eligible the moment
        this event lands."""

        row = self._database.execute(
            "SELECT payload_json FROM events "
            "WHERE aggregate_type = 'project_cell' AND aggregate_id = ? "
            "AND event_type = 'provider.limit' "
            "ORDER BY sequence DESC LIMIT 1",
            (cell_id,),
        ).fetchone()
        if row is None:
            return False
        payload = _payload_object(row["payload_json"])
        if payload is None:
            return False
        if payload.get("phase") != "seat_report":
            return False
        if payload.get("limit_kind") not in ("fable", "monthly_spend"):
            return False
        session_id = payload.get("session_id")
        return isinstance(session_id, str) and session_id == incumbent_session

    def _record_capped_lane_checkpoint(
        self,
        *,
        cell_id: str,
        handoff_id: str | None,
        incumbent_session: str,
        checkpoint: object,
        shape: str = "dirty",
    ) -> None:
        """Journal the durable evidence for one mechanical WIP checkpoint
        taken on a provider-capped incumbent's lane, before the worktree
        is re-measured.

        ``shape`` discriminates which precondition state provoked the
        checkpoint: ``"dirty"`` (the ordinary uncommitted-changes gate)
        or ``"clean_wip_retry"`` (INFRA-180 packet C2: a clean, locally
        committed WIP checkpoint whose earlier push crashed, retried
        through the same callable rather than refused)."""

        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="lead_rotation.capped_lane_checkpointed",
                    aggregate_type="project_cell",
                    aggregate_id=cell_id,
                    payload={
                        "handoff_id": handoff_id,
                        "session_id": incumbent_session,
                        "checkpoint": str(checkpoint)[:200],
                        "shape": shape,
                    },
                ),
            )

    def _issue_state_by_id(self, issue_id: str, project_key: str) -> str:
        """The CURRENT durable state of one specific admitted issue —
        looked up by identity, never by recency, so an unrelated sibling
        issue (a newly admitted one, or another lane's) can never be
        mistaken for the issue a handoff's status line recorded.
        ``"unknown"`` when that issue no longer has an admitted_issues
        row for this project."""

        row = self._database.execute(
            "SELECT state FROM admitted_issues "
            "WHERE issue_id = ? AND project_key = ?",
            (issue_id, project_key),
        ).fetchone()
        return "unknown" if row is None else str(row["state"])

    def _inflight_issue(self, project_key: str) -> tuple[str, str]:
        """The single in-flight issue for the project, from durable rows
        alone; ``("none", "unknown")`` when zero or several exist."""

        rows = self._database.execute(
            "SELECT issue_id, state FROM admitted_issues "
            "WHERE project_key = ? AND state IN ('in_development', 'review') "
            "ORDER BY issue_id",
            (project_key,),
        ).fetchall()
        if len(rows) == 1:
            return str(rows[0]["issue_id"]), str(rows[0]["state"])
        return "none", "unknown"

    def _newest_handoff_request_id(self, cell_id: str) -> str | None:
        row = self._database.execute(
            "SELECT request_id FROM handoff_requests WHERE cell_id = ? "
            "ORDER BY requested_at DESC, rowid DESC LIMIT 1",
            (cell_id,),
        ).fetchone()
        return None if row is None else str(row["request_id"])

    def _commit_handoff_request_wake(
        self,
        *,
        cell_id: str,
        project_key: str,
        issue_id: str,
        incumbent_session: str,
        incumbent_profile: str | None,
        reason: str,
    ) -> TerminalWake | None:
        """Wake the incumbent through the existing terminal-wake outbox.

        The turn key binds to the newest ``project_cell.handoff_required``
        evidence — the same identity the cells direct path and the wake
        reconciler derive — so direct commit, repair, and replay all
        converge on one deduplicated row.
        """

        evidence = self._database.execute(
            "SELECT event_id FROM events "
            "WHERE event_type = 'project_cell.handoff_required' "
            "AND aggregate_id = ? ORDER BY sequence DESC LIMIT 1",
            (cell_id,),
        ).fetchone()
        if evidence is None:
            return None
        return self._wakes.commit(
            TerminalWakeInput(
                project_key=project_key,
                issue_id=issue_id,
                cell_id=cell_id,
                session_id=uuid.UUID(incumbent_session),
                profile_alias=incumbent_profile or "unknown",
                turn_key=f"handoff:{evidence['event_id']}",
                kind="handoff_required",
                reason=reason,
            )
        )

    def _enter_rotation_queue(
        self, cell_id: str, handoff_id: str
    ) -> tuple[str | None, str | None, bool]:
        """Enqueue this cell once and return the cell at the head of the
        host-wide FIFO together with the handoff this cell's own item is
        bound to afterwards (28fdca75 packet 3: the caller admits the
        rotation only when that binding IS ``handoff_id``; an item still
        bound to a live-owned older handoff refuses the newer one), plus
        whether admission was deferred for a live failed-launch reseat.

        Everything runs inside ONE ``BEGIN IMMEDIATE`` transaction (the
        claim idiom), so two processes entering together are ordered by
        insertion and both read the same head. Rows of cells that are no
        longer live are dropped first, so a retired head never wedges
        the host. An item the capacity ingestion enqueued before any
        handoff existed (``handoff_id`` NULL) is bound to ``handoff_id``
        here, the newest handoff the worker is driving it for.

        Merger correction ec3302f2 packet 8 reopened (supersession
        wedge): a queue item bound to an OLDER handoff for this same
        cell is rebound to ``handoff_id`` -- same row, same FIFO
        position -- the moment a fresh handoff supersedes it, so the
        cell's one queue item always tracks its authoritative newest
        handoff and that handoff's own completion (keyed on its id) can
        actually release it. Rebinding is refused while the older
        handoff's own attempt is still live-owned (see
        :meth:`_handoff_owner_is_live_in`, the exact "still owned" test
        :meth:`_claim_attempt` itself refuses a duplicate against) --
        never steal a queue item out from under a still-live in-flight
        rotation.

        Sol f43f4cad finding P3 (reciprocal reseat guard): the reseat
        module refuses ``ROTATION_BUSY`` while ``rotation_queue`` holds
        ANY row, inside its own admission transaction. So that a
        deferring rotation never wedges a live reseat behind a queue
        row it can then never see go away, THIS cell's row is inserted
        only when no reseat is live: a first admission attempt made
        while ``failed_launch_reseats`` holds a ``staged`` or
        ``transferred`` row for ANY cell inserts nothing at all and
        reports ``deferred=True`` (no head, no binding) -- the daemon's
        next tick re-enters the queue fresh once the reseat completes
        or is abandoned. A cell that was already queued before the
        reseat staged keeps its row and is handled the ordinary way
        (the reseat's own admission check is what refuses to stage
        beside an existing row in the first place, so this branch is
        never observed to strand a live reseat). Both checks are reads
        of the same authoritative tables inside their own transaction,
        so whichever transaction commits first is what the other sees
        -- no check-before-transaction race.
        """

        live = ",".join("?" for _ in _LIVE_CELL_STATES)
        with self._database.transaction() as connection:
            connection.execute(
                "DELETE FROM rotation_queue WHERE cell_id NOT IN "
                f"(SELECT cell_id FROM project_cells WHERE state IN ({live}))",
                _LIVE_CELL_STATES,
            )
            already_queued = (
                connection.execute(
                    "SELECT 1 FROM rotation_queue WHERE cell_id = ?", (cell_id,)
                ).fetchone()
                is not None
            )
            if not already_queued and self._live_reseat_exists_in(connection):
                return None, None, True
            connection.execute(
                "INSERT OR IGNORE INTO rotation_queue (cell_id, handoff_id) "
                "VALUES (?, ?)",
                (cell_id, handoff_id),
            )
            connection.execute(
                "UPDATE rotation_queue SET handoff_id = ? "
                "WHERE cell_id = ? AND handoff_id IS NULL",
                (handoff_id, cell_id),
            )
            self._supersede_queue_binding_in(connection, cell_id, handoff_id)
            head = connection.execute(
                "SELECT cell_id FROM rotation_queue ORDER BY position ASC LIMIT 1"
            ).fetchone()
            bound = connection.execute(
                "SELECT handoff_id FROM rotation_queue WHERE cell_id = ?",
                (cell_id,),
            ).fetchone()
            bound_handoff = (
                None
                if bound is None or bound["handoff_id"] is None
                else str(bound["handoff_id"])
            )
            return str(head["cell_id"]), bound_handoff, False

    def _live_reseat_exists_in(self, connection: sqlite3.Connection) -> bool:
        """True while ``failed_launch_reseats`` holds a ``staged`` or
        ``transferred`` row for any cell -- read-only, on ``connection``
        so a caller composes it into its own transaction (Sol f43f4cad
        finding P3). Mirrors the reseat module's own live-state check."""

        placeholders = ",".join("?" for _ in _LIVE_RESEAT_STATES)
        return (
            connection.execute(
                "SELECT 1 FROM failed_launch_reseats WHERE state IN "
                f"({placeholders}) LIMIT 1",
                _LIVE_RESEAT_STATES,
            ).fetchone()
            is not None
        )

    def _supersede_queue_binding_in(
        self, connection: sqlite3.Connection, cell_id: str, handoff_id: str
    ) -> None:
        """Rebind this cell's queue row from a superseded OLDER handoff
        to ``handoff_id`` (the cell's authoritative newest one), same
        position, same row -- see :meth:`_enter_rotation_queue`."""

        row = connection.execute(
            "SELECT handoff_id FROM rotation_queue WHERE cell_id = ?", (cell_id,)
        ).fetchone()
        if row is None:
            return
        bound = row["handoff_id"]
        if bound is None or str(bound) == handoff_id:
            return
        if self._handoff_owner_is_live_in(connection, str(bound)):
            return
        connection.execute(
            "UPDATE rotation_queue SET handoff_id = ? "
            "WHERE cell_id = ? AND handoff_id = ?",
            (handoff_id, cell_id, str(bound)),
        )

    def _handoff_owner_is_live_in(
        self, connection: sqlite3.Connection, handoff_id: str
    ) -> bool:
        """Read-only mirror of :meth:`_claim_attempt`'s own "still owned"
        refusal test: True while ``handoff_id`` has an open rotation
        attempt whose owner has neither yielded control nor aged past
        the claim's liveness bound. Never appends anything -- only
        :meth:`_claim_attempt` itself may take or record ownership.
        Delegates to the shared, ``self``-free :func:`_owner_is_live`
        (Sol f43f4cad follow-up) so this instance-scoped bound and
        ``live_rotation_owner_in``'s caller-supplied one apply the exact
        same rule."""

        bound = self._registration_wait_seconds + _CLAIM_AGE_MARGIN_SECONDS
        return _owner_is_live(
            connection, handoff_id, now=datetime.now(UTC), bound=bound
        )

    def _leave_rotation_queue(self, cell_id: str, handoff_id: str) -> None:
        """Delete this cell's queue item for exactly ``handoff_id`` (or an
        unbound item), if any (idempotent)."""

        with self._database.transaction() as connection:
            connection.execute(
                "DELETE FROM rotation_queue WHERE cell_id = ? "
                "AND (handoff_id = ? OR handoff_id IS NULL)",
                (cell_id, handoff_id),
            )

    def _queued_for(self, cell_id: str, handoff_id: str) -> bool:
        """True while a queue item for this cell names ``handoff_id``."""

        return self._database.execute(
            "SELECT 1 FROM rotation_queue WHERE cell_id = ? AND handoff_id = ?",
            (cell_id, handoff_id),
        ).fetchone() is not None

    def _mark_retry(self, cell_id: str) -> None:
        """Stamp the head row so the daemon paces its retry (a capacity
        wait or a retryable failure)."""

        with self._database.transaction() as connection:
            connection.execute(
                "UPDATE rotation_queue SET waiting_since = ? WHERE cell_id = ?",
                (datetime.now(UTC).isoformat(), cell_id),
            )

    def _completed_transfer(self, handoff_id: str, incumbent_session: str) -> bool:
        """True when this handoff's newest ``lead_rotation.completed`` is a
        genuine ``complete`` outcome onto ``incumbent_session``."""

        completed = self._database.execute(
            "SELECT payload_json FROM events "
            "WHERE event_type = 'lead_rotation.completed' AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (handoff_id,),
        ).fetchone()
        if completed is None:
            return False
        payload = _payload_object(completed["payload_json"])
        return (
            payload is not None
            and payload.get("outcome") == "complete"
            and payload.get("replacement_session") == incumbent_session
        )

    def _project_key_for(self, cell_id: str) -> str:
        row = self._cell_row(cell_id)
        return "" if row is None else str(row["project_key"])

    def _journal_awaiting(
        self, cell_id: str, consumed_handoff_id: str, request_id: str
    ) -> None:
        """Journal the awaiting marker once per open request (serialized
        check-then-append, the same idiom as the claim)."""

        with self._database.transaction() as connection:
            if self._open_awaiting_sequence(connection, cell_id) is not None:
                return
            self._events.append(
                connection,
                EventInput(
                    event_type=_AWAITING_EVENT,
                    aggregate_type="project_cell",
                    aggregate_id=cell_id,
                    payload={
                        "consumed_handoff_id": consumed_handoff_id,
                        "request_id": request_id,
                    },
                ),
            )

    def _claim_awaiting_resumption(
        self, cell_id: str, fresh_handoff_id: str
    ) -> bool:
        """CAS-close the open awaiting marker; exactly one resumer wins.

        Check and append run inside ONE ``BEGIN IMMEDIATE`` transaction
        (the ``_journal_completed`` idiom), so of any number of
        concurrent submissions exactly one observes the open marker,
        appends the resumed event, and re-drives the rotation.
        """

        with self._database.transaction() as connection:
            awaiting = self._open_awaiting_sequence(connection, cell_id)
            if awaiting is None:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type=_AWAITING_RESUMED_EVENT,
                    aggregate_type="project_cell",
                    aggregate_id=cell_id,
                    payload={
                        "handoff_id": fresh_handoff_id,
                        "awaiting_sequence": awaiting,
                    },
                ),
            )
        return True

    def _open_awaiting_sequence(
        self, connection: sqlite3.Connection, cell_id: str
    ) -> int | None:
        """The newest awaiting marker not yet closed by a resumption."""

        row = connection.execute(
            f"SELECT sequence FROM events "
            f"WHERE event_type = '{_AWAITING_EVENT}' AND aggregate_id = ? "
            f"AND sequence > COALESCE((SELECT MAX(sequence) FROM events "
            f"WHERE event_type = '{_AWAITING_RESUMED_EVENT}' "
            f"AND aggregate_id = ?), 0) "
            "ORDER BY sequence DESC LIMIT 1",
            (cell_id, cell_id),
        ).fetchone()
        return None if row is None else int(row["sequence"])

    def _journal_pending(
        self,
        *,
        cell_id: str,
        handoff_id: str,
        replacement_session: str,
        phase: str,
        claim_token: str | None,
    ) -> None:
        """Journal the ``lead_rotation.pending`` marker once per attempt
        (INFRA-269): the serialized check-then-append idiom of
        :meth:`_journal_awaiting`, skipping when a marker already
        follows this handoff's newest ownership event (attempt or
        takeover) so one owner never piles up markers; each new owner
        journals its own yield once (9c9f9386 packet 4)."""

        with self._database.transaction() as connection:
            newest_pending = connection.execute(
                f"SELECT sequence FROM events "
                f"WHERE event_type = '{_PENDING_EVENT}' AND aggregate_id = ? "
                f"AND sequence > COALESCE((SELECT MAX(sequence) FROM events "
                f"WHERE event_type IN ({_OWNERSHIP_PLACEHOLDERS}) "
                "AND aggregate_id = ?), 0) "
                "ORDER BY sequence DESC LIMIT 1",
                (handoff_id, *_OWNERSHIP_EVENT_TYPES, handoff_id),
            ).fetchone()
            if newest_pending is not None:
                return
            self._events.append(
                connection,
                EventInput(
                    event_type=_PENDING_EVENT,
                    aggregate_type="handoff",
                    aggregate_id=handoff_id,
                    payload={
                        "cell_id": cell_id,
                        "replacement_session": replacement_session,
                        "phase": phase,
                        "claim_token": claim_token,
                    },
                ),
            )

    def _journal_yielded(
        self,
        *,
        cell_id: str,
        handoff_id: str,
        replacement_session: str,
        phase: str,
        claim_token: str | None,
    ) -> None:
        """Journal the ``lead_rotation.yielded`` marker once per attempt
        (Merger correction ec3302f2 packet 7): the same serialized
        check-then-append idiom as :meth:`_journal_pending`, but for a
        retryable outcome that carries none of that event's
        "continuing automatically" promise to :meth:`_automatic_completion`
        -- only proof, for :meth:`_owner_yielded`, that this
        invocation returned control to its caller."""

        with self._database.transaction() as connection:
            newest = connection.execute(
                f"SELECT sequence FROM events "
                f"WHERE event_type = '{_YIELDED_EVENT}' AND aggregate_id = ? "
                f"AND sequence > COALESCE((SELECT MAX(sequence) FROM events "
                f"WHERE event_type IN ({_OWNERSHIP_PLACEHOLDERS}) "
                "AND aggregate_id = ?), 0) "
                "ORDER BY sequence DESC LIMIT 1",
                (handoff_id, *_OWNERSHIP_EVENT_TYPES, handoff_id),
            ).fetchone()
            if newest is not None:
                return
            self._events.append(
                connection,
                EventInput(
                    event_type=_YIELDED_EVENT,
                    aggregate_type="handoff",
                    aggregate_id=handoff_id,
                    payload={
                        "cell_id": cell_id,
                        "replacement_session": replacement_session,
                        "phase": phase,
                        "claim_token": claim_token,
                    },
                ),
            )

    def _resume_command_preflight(
        self, project_key: str, cell_id: str
    ) -> Callable[[str, str], None] | None:
        """The ``cells.rotate`` preflight (INFRA-295): compose and
        validate the exact managed resume command the seat would store
        for the prospective replacement, before anything is allocated.
        ``None`` when the seat ensurer cannot compose (a legacy or test
        double without ``preflight_resume_command``)."""

        preflight = getattr(self._seater, "preflight_resume_command", None)
        if preflight is None:
            return None

        def run(replacement_session: str, profile_alias: str) -> None:
            preflight(
                project_key=project_key,
                cell_id=cell_id,
                session_id=replacement_session,
                profile_alias=profile_alias,
                classic_command=classic_resume_command(
                    replacement_session, resume=True
                ),
            )

        return run

    async def _seat(
        self,
        *,
        cell_id: str,
        handoff_id: str,
        project_key: str,
        replacement_session: str,
        profile_alias: str | None,
        claim_token: str | None = None,
        cwd: str | None = None,
        resume: bool = True,
        commit_transfer: bool = False,
    ) -> RotationReport:
        if claim_token is not None:
            # Renewal at the phase transition: entering the seat phase.
            self._renew(cell_id, handoff_id, claim_token, phase="seat")
        # CmuxLeadSeater is the idempotent seat owner. Always pass recovery
        # through it: it reuses an existing binding and, while the channel is
        # still unregistered, retries the bounded trust confirmation.
        # ``commit_transfer`` (INFRA-302 visible takeover) STAGES the
        # replacement's never-run session beside the still-active
        # incumbent instead of seating it; ``resume=False`` starts it
        # under its exact preassigned identity.
        classic_command = classic_resume_command(replacement_session, resume=resume)
        seat = self._seater.stage if commit_transfer else self._seater.ensure
        try:
            binding = await seat(
                project_key=project_key,
                cell_id=cell_id,
                session_id=replacement_session,
                profile_alias=str(profile_alias),
                classic_command=classic_command,
            )
        except Exception as error:  # refused seat is a report, not a crash
            # Merger correction ec3302f2 packet 7: a yielded marker here
            # (distinct from ``_journal_pending``'s "continuing
            # automatically" promise -- a seat failure genuinely needs
            # an explicit retry) records that THIS invocation returned
            # control to its caller, so the retry resumes lock-free
            # rather than being refused at phase "claim" against its
            # own now-returned attempt.
            self._journal_yielded(
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                phase="seat",
                claim_token=claim_token,
            )
            return RotationReport(
                ok=False,
                phase="seat",
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                profile=profile_alias,
                failure=f"seat activation failed: {error}",
                cwd=cwd,
                # INFRA-579 S7: a staged launch whose replacement template
                # no longer resolves names ``template_unresolved``.
                code=_refusal_code(error),
            )
        if binding is None:
            self._journal_yielded(
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                phase="seat",
                claim_token=claim_token,
            )
            return RotationReport(
                ok=False,
                phase="seat",
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                profile=profile_alias,
                failure="lead seat could not be activated for the replacement session",
                cwd=cwd,
            )
        # Reviewer correction 60fa01a0: the exact seat identity this
        # rotation will prove against is read from the DURABLE binding
        # row the seat step just returned -- never from the returned
        # object -- before any awaited wait. A binding id with no durable
        # row, or one that is not the active lead for this cell and
        # session, resolves to no generation and every later proof
        # refuses (pending, never a false active-seat proof).
        seat_generation = self._durable_seat_generation(
            str(binding.binding_id),
            cell_id=cell_id,
            session_id=replacement_session,
        )
        return await self._completion_report(
            cell_id=cell_id,
            handoff_id=handoff_id,
            replacement_session=replacement_session,
            profile_alias=profile_alias,
            binding_id=binding.binding_id,
            seat_generation=seat_generation,
            workspace_uuid=str(binding.workspace_uuid),
            surface_uuid=str(binding.surface_uuid),
            claim_token=claim_token,
            cwd=cwd,
            commit_transfer=commit_transfer,
        )

    async def _completion_report(
        self,
        *,
        cell_id: str,
        handoff_id: str,
        replacement_session: str,
        profile_alias: str | None,
        binding_id: str,
        seat_generation: int | None,
        workspace_uuid: str,
        surface_uuid: str,
        claim_token: str | None = None,
        cwd: str | None = None,
        commit_transfer: bool = False,
    ) -> RotationReport:
        """Report ``complete`` only once the replacement session's active
        harness-control registration is durably observed — a bound seat
        without its channel is reported blocked instead of a false
        success. The seat itself is never retired, closed, or otherwise
        modified here: a rerun re-enters the idempotent short-circuit
        above and re-checks the registration. Exactly one caller ever
        reports ``complete``: the atomic ``_journal_completed`` CAS
        closes the attempt once, and a concurrent recovery call whose
        completion lost that race reports the loss instead of a second
        success (Sol 04d013b0 finding 5).

        INFRA-263: a registered channel is not enough on its own —
        ``work-context``/``bound_seat_at`` also require an ACTIVE
        ``channel_trust_anchors`` row pinned to this EXACT (replacement
        session, cell, workspace, surface). ``ChannelTrustConfirmer``
        establishes that anchor automatically (a ``rebind`` carry
        forward on unchanged content, or the hub's
        ``capture_after_confirmation`` once the operator visibly
        confirms real drift and the replacement registers) — but it
        runs asynchronously off the seat trigger, so this report waits
        for it, bounded by the same registration window, before ever
        journaling completion. Not pinned by the deadline is reported
        ``ok=False`` at ``phase="channel_trust"`` and ``lead_rotation.
        completed`` is deliberately NOT journaled: the seat stays bound
        and recoverable, and a rerun re-enters this same idempotent
        path and completes once the anchor lands."""

        # INFRA-222: the cell's CURRENT worker_bindings generation, read
        # straight off the durable row -- the same identity
        # ``cells._finalize_transfer`` just swapped (or bound for a
        # legacy cell with no prior binding). ``None`` only for a cell
        # with no binding at all, which recovery/an unwired composition
        # can still reach.
        binding_generation = self._binding_generation(cell_id)

        # INFRA-263 (reopened, live PR2 generation-3 rotation): the
        # ordinary managed launch records no pid (cmux creates the
        # workspace asynchronously), so ``channel-reconnect`` refused
        # SEAT_NOT_ALIVE for a live replacement. Associate the actual
        # replacement claude root, causally discovered by session, with
        # that launch record now -- before reporting the seat ready.
        # Reviewer correction a5f141c2 packet 1: the managed launch is
        # recorded under the cmux SEAT generation (``cmux_surface_
        # bindings.generation``, what ``_activate_lead_seat`` records),
        # which diverges from the worker-role generation above after
        # reseating. The association therefore resolves the cell's
        # ACTIVE lead binding for exactly this replacement session and
        # uses ITS generation -- worker generation stays role/package
        # evidence only.
        if not await self._associate_seat_pid(
            replacement_session,
            cell_id=cell_id,
            binding_id=binding_id,
            seat_generation=seat_generation,
            handoff_id=handoff_id,
            claim_token=claim_token,
        ):
            relaunched = await self._bounded_relaunch(
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                profile=profile_alias,
                claim_token=claim_token,
                commit_transfer=commit_transfer,
                phase="seat_pid",
            )
            if relaunched is not None:
                return relaunched
            self._journal_pending(
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                phase="seat_pid",
                claim_token=claim_token,
            )
            return RotationReport(
                ok=False,
                phase="seat_pid",
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                profile=profile_alias,
                binding_id=binding_id,
                cwd=cwd,
                binding_generation=binding_generation,
                pending=True,
                failure=(
                    f"replacement session {replacement_session} has no "
                    "single live claude root to associate with its managed "
                    f"launch after {self._registration_wait_seconds:g}s; the "
                    "seat stays bound and recoverable; the rotation is "
                    "pending and continuing automatically from durable "
                    "state — no rerun is required (a rerun resumes this "
                    "same rotation)"
                ),
            )

        if not await self._replacement_is_registered(
            replacement_session,
            cell_id=cell_id,
            handoff_id=handoff_id,
            claim_token=claim_token,
        ):
            relaunched = await self._bounded_relaunch(
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                profile=profile_alias,
                claim_token=claim_token,
                commit_transfer=commit_transfer,
                phase="channel_registration",
            )
            if relaunched is not None:
                return relaunched
            self._journal_pending(
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                phase="channel_registration",
                claim_token=claim_token,
            )
            return RotationReport(
                ok=False,
                phase="channel_registration",
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                profile=profile_alias,
                binding_id=binding_id,
                cwd=cwd,
                binding_generation=binding_generation,
                pending=True,
                failure=(
                    f"replacement session {replacement_session} has no active "
                    "harness-control registration after "
                    f"{self._registration_wait_seconds:g}s; the seat stays "
                    "bound and drains on the Stop-hook poll; the rotation is "
                    "pending and continuing automatically from durable "
                    "state — no rerun is required (a rerun resumes this "
                    "same rotation)"
                ),
            )

        if not await self._replacement_trust_pinned(
            replacement_session,
            cell_id=cell_id,
            workspace_uuid=workspace_uuid,
            surface_uuid=surface_uuid,
            handoff_id=handoff_id,
            claim_token=claim_token,
        ):
            receipt_id = self._newest_confirmation_receipt(
                cell_id, replacement_session
            )
            self._journal_pending(
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                phase="channel_trust",
                claim_token=claim_token,
            )
            return RotationReport(
                ok=False,
                phase="channel_trust",
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                profile=profile_alias,
                binding_id=binding_id,
                cwd=cwd,
                binding_generation=binding_generation,
                trust="confirmation_required",
                trust_receipt=receipt_id,
                pending=True,
                failure=(
                    "channel trust for replacement session "
                    f"{replacement_session} at cell {cell_id!r} (workspace "
                    f"{workspace_uuid}, surface {surface_uuid}) is not yet "
                    "confirmed"
                    + (
                        f"; see receipt {receipt_id}"
                        if receipt_id is not None
                        else ""
                    )
                    + "; the seat stays bound and recoverable — confirm the "
                    "development-channel dialog; the rotation is pending "
                    "and continuing automatically from durable state — no "
                    "rerun is required (a rerun resumes this same rotation)"
                ),
            )

        trust = self._trust_outcome_for(
            cell_id,
            session_id=replacement_session,
            workspace_uuid=workspace_uuid,
            surface_uuid=surface_uuid,
        )
        if commit_transfer:
            # Reviewer correction 60fa01a0, threaded through the commit
            # boundary: the exact staged/active identity this rotation
            # proved above (``seat_generation``) must still hold RIGHT
            # BEFORE the transfer commits -- a binding retired or
            # replaced during the bounded waits is caught HERE, never
            # let fall into ``cells.rotate``'s own generic refusal
            # (which would misreport a retired seat as a "transfer"
            # failure instead of the pending, recoverable "seat_pid"
            # outcome every other retirement in this method reports).
            if (
                seat_generation is None
                or self._durable_seat_generation(
                    binding_id, cell_id=cell_id, session_id=replacement_session
                )
                != seat_generation
            ):
                self._journal_pending(
                    cell_id=cell_id,
                    handoff_id=handoff_id,
                    replacement_session=replacement_session,
                    phase="seat_pid",
                    claim_token=claim_token,
                )
                return RotationReport(
                    ok=False,
                    phase="seat_pid",
                    cell_id=cell_id,
                    handoff_id=handoff_id,
                    replacement_session=replacement_session,
                    profile=profile_alias,
                    binding_id=binding_id,
                    cwd=cwd,
                    binding_generation=binding_generation,
                    pending=True,
                    failure=(
                        f"seat binding {binding_id} is no longer the active "
                        f"lead for cell {cell_id!r} session "
                        f"{replacement_session}; completion refused; the "
                        "seat stays recoverable and the rotation is pending "
                        "until the replacement is seated again"
                    ),
                )
            # INFRA-302 visible takeover: the staged seat is proven --
            # live pid, registered channel, pinned trust -- so the cell
            # transfer commits NOW through ``cells.rotate``: permit
            # consumed, lease, worker binding and cmux seats (staged
            # residual promoted, incumbent retired) swapped in ONE
            # transaction; idempotent if a prior pass already committed
            # it. A refusal keeps the incumbent as owner and the item
            # retryable; the incumbent's workspace is closed only after
            # the commit.
            incumbent = self._bindings.active_lead(cell_id)
            try:
                await self._cells.rotate(
                    cell_id,
                    handoff_id,
                    preflight=self._resume_command_preflight(
                        self._project_key_for(cell_id), cell_id
                    ),
                    staged_binding_id=binding_id,
                )
            except RotationBlocked as error:
                # INFRA-269: a refused commit closes its claimed attempt
                # as blocked (nothing transferred, no seat proof owed
                # across attempts) -- exactly the pre-transfer refusal
                # pattern elsewhere in this class -- so the NEXT
                # invocation is refused at phase "claim" only until this
                # one returns, never until the claim ages out. The
                # queue item itself is untouched here: ``_settle_queue_
                # item`` retains it and paces the retry.
                self._close_claimed_attempt(cell_id, handoff_id)
                # INFRA-281 pre-submit critique: the refused
                # commit leaves the incumbent still active but still
                # wearing ``stage``'s "(retiring)" label -- undo it here
                # (same rename, reused: ``relabel_promoted`` just
                # restores a binding's plain title) rather than leaving
                # a live, un-retiring seat cosmetically mislabeled until
                # some later, unrelated rotation happens to relabel it.
                if incumbent is not None:
                    await self._relabel_if_promoted(cell_id, incumbent.binding_id)
                return RotationReport(
                    ok=False,
                    phase="transfer",
                    cell_id=cell_id,
                    handoff_id=handoff_id,
                    replacement_session=replacement_session,
                    profile=profile_alias,
                    binding_id=binding_id,
                    cwd=cwd,
                    binding_generation=binding_generation,
                    trust=trust,
                    failure=(
                        "visible takeover was staged and proven but the cell "
                        f"transfer was refused: {error}; the incumbent still "
                        "owns the cell and the rotation item is retried"
                    ),
                )
            binding_generation = self._binding_generation(cell_id)
            # INFRA-281: the staged seat's "(starting replacement)" label
            # no longer describes anything once the transfer above has
            # actually promoted it -- restore the plain operator title,
            # BEFORE the incumbent's own pane is retired below (the
            # plain title only makes sense once the pane has actually
            # been promoted, and it is restored before the old pane
            # disappears). ``relabel_promoted`` is a required seater
            # method (no getattr guard) and a rename failure is caught
            # inside it and never reaches here.
            await self._relabel_if_promoted(cell_id, binding_id)
            if incumbent is not None and incumbent.session_id != replacement_session:
                # Only after the commit: an unconfirmed close leaves the
                # incumbent's row residual for the residual sweep.
                # INFRA-281 pre-submit critique finding 5: kept as a
                # direct call here (rather than deferring entirely to
                # ``_resolve_incumbent_close`` at the tail) -- confirmed
                # NOT test-green: ``test_duplicate_rotation_refused_
                # while_owner_stalled_retiring_the_incumbent`` stalls
                # inside this exact call and asserts ``lead_rotation.
                # completed`` is not yet journaled, i.e. production
                # relies on the close being attempted BEFORE the
                # completion journal below, not only after it.
                await self._seater.close_retired(incumbent)
        else:
            # INFRA-281 pre-submit critique: a crash between ``cells.
            # rotate`` and the relabel above leaves the rerun's resumed
            # re-seat (``_seat`` without ``commit_transfer`` -- ``_rotate
            # _at_head``'s "transfer already committed" resume path) as
            # the only call that ever revisits the already-promoted
            # binding, so it must relabel too, keyed on durable state
            # alone (the active lead IS the reported binding_id) rather
            # than on this call's own ``commit_transfer`` flag.
            await self._relabel_if_promoted(cell_id, binding_id)
        try:
            journaled = self._journal_completed(
                cell_id,
                handoff_id,
                replacement_session,
                binding_id=binding_id,
                seat_generation=seat_generation,
            )
        except SeatBindingRetired as retired:
            # Reviewer correction 60fa01a0: the exact returned seat was
            # retired or replaced during the bounded waits above. No
            # completion, no active-seat proof; the rotation stays
            # pending and recoverable from durable state.
            self._journal_pending(
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                phase="seat_pid",
                claim_token=claim_token,
            )
            return RotationReport(
                ok=False,
                phase="seat_pid",
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                profile=profile_alias,
                binding_id=binding_id,
                cwd=cwd,
                binding_generation=binding_generation,
                pending=True,
                failure=(
                    f"{retired}; the seat stays recoverable and the rotation "
                    "is pending until the replacement is seated again"
                ),
            )
        if not journaled:
            return RotationReport(
                ok=False,
                phase="completed_elsewhere",
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                profile=profile_alias,
                binding_id=binding_id,
                cwd=cwd,
                binding_generation=binding_generation,
                trust=trust,
                failure=(
                    "a concurrent recovery call already journaled this "
                    "rotation's completion; the one complete report was "
                    "issued there and nothing further remains to do"
                ),
            )
        close_hold = await self._resolve_incumbent_close(cell_id)
        return RotationReport(
            ok=True,
            phase="complete",
            cell_id=cell_id,
            handoff_id=handoff_id,
            replacement_session=replacement_session,
            profile=profile_alias,
            binding_id=binding_id,
            cwd=cwd,
            binding_generation=binding_generation,
            trust=trust,
            successor_acknowledged=self._successor_acknowledged(handoff_id),
            incumbent_close_pending=close_hold is not None,
            incumbent_close_hold=close_hold,
        )

    async def _relabel_if_promoted(self, cell_id: str, binding_id: str) -> None:
        """INFRA-281: restore ``binding_id``'s plain operator title once
        it is the cell's active lead -- durable-state-keyed (INFRA-281
        pre-submit critique) so both ``_completion_report`` call sites
        (the one that itself just committed the transfer, and the one
        resuming after a crash between that commit and this relabel)
        re-derive and act on the identical answer."""

        promoted = self._bindings.active_lead(cell_id)
        if promoted is not None and promoted.binding_id == binding_id:
            await self._seater.relabel_promoted(promoted)

    async def _resolve_incumbent_close(self, cell_id: str) -> str | None:
        """INFRA-281 (S4): retry closing any lead binding this cell's own
        committed takeover left 'residual', then answer why one is still
        pending (``cmux_surfaces.takeover_close_hold`` of its latest
        reason: ``"draft_pending"``, ``"draft_unverified"`` or
        ``"close_failed"``), or ``None`` when none is.

        ``CmuxSurfaceBindings.swap_within`` leaves a taken-over incumbent
        'residual' (reason ``"takeover_close_pending"``) the instant the
        transfer commits; ``close_retired`` promotes it to 'closed'
        (reason ``"takeover_retired"``) only once cmux confirms the
        workspace close. A crash -- or a transient cmux denial -- between
        the commit and that close leaves the row exactly as durable state
        already describes it: a genuinely retired ('residual',
        non-staged) lead binding for this cell.

        INFRA-281 pre-submit critique: a plain ``residual_for_cell`` scan
        also matches an ordinary ``ensure()`` write-ahead residual
        (reason ``"activation_pending"``) for an unrelated seat still
        mid-launch -- not a retirement at all -- so this reads
        :meth:`CmuxSurfaceBindings.takeover_residual_for_cell` instead,
        which is scoped to the ``"takeover_close_pending"`` reason
        ``swap_within`` writes. Every call that reaches a completion
        report for this cell (a fresh commit, ``_completion_report``'s
        own resumed seating after a crash, or a replayed
        ``_already_completed_report``) retries the close and re-derives
        the identical answer, converging on the very next rotate-lead or
        residual-sweep tick, whichever runs first."""

        for retired in self._bindings.takeover_residual_for_cell(cell_id):
            await self._seater.close_retired(retired)
        pending = self._bindings.takeover_residual_for_cell(cell_id)
        if not pending:
            return None
        return takeover_close_hold(self._bindings.latest_reason(pending[0].binding_id))

    def _successor_acknowledged(self, handoff_id: str) -> bool:
        """INFRA-281 (decision D3): ``handoffs.state == "acknowledged"``,
        read straight off that existing column so a replayed rotate-lead
        re-derives the identical answer from the same row.

        This is NOT the successor's own acknowledgement: ``Project
        CellService.prepare_takeover`` acknowledges the handoff itself,
        with the incumbent's recorded next action, while preparing the
        takeover (cells.py), so it is True on every
        complete report. Whether completion should instead wait for the
        successor is the pending operator decision (correction
        eebec598 packet 1)."""

        return self._handoffs.get(handoff_id).state == "acknowledged"

    def _durable_seat_generation(
        self, binding_id: str, *, cell_id: str, session_id: str
    ) -> int | None:
        """The cmux seat generation of ``binding_id`` iff it is, in durable
        state right now, exactly this session's lead seat for this cell --
        the active lead binding or its staged visible-takeover replacement
        (reviewer correction 60fa01a0, INFRA-302); ``None`` for a missing,
        retired, replaced, re-roled, or foreign binding."""

        row = lead_seat_row(self._database, cell_id, session_id)
        if row is None or str(row["binding_id"]) != binding_id:
            return None
        return int(row["generation"])

    def _binding_generation(self, cell_id: str) -> int | None:
        """The cell's CURRENT ``worker_bindings`` generation, or ``None``
        for a cell with no binding at all."""

        row = self._database.execute(
            "SELECT generation FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()
        return None if row is None else int(row["generation"])

    async def _associate_seat_pid(
        self,
        session_id: str,
        *,
        cell_id: str,
        binding_id: str,
        seat_generation: int | None,
        handoff_id: str | None = None,
        claim_token: str | None = None,
    ) -> bool:
        """Poll the injected seat-root probe (bounded by
        ``registration_wait_seconds``, same shape as the registration
        wait) for the single live ``claude`` root naming
        ``session_id`` and associate its pid with the newest managed
        launch record for the cell's ACTIVE lead binding of exactly
        this session -- keyed by that binding's own cmux generation
        (reviewer correction a5f141c2 packet 1), never the worker-role
        generation.

        True when the record already names a pid, when no probe is
        wired (nothing to associate), when the seat has NO managed
        launch record at all for this session (a legacy seat never
        launched through the managed boundary), or once the association
        commits. False -- bounded pending -- when the active lead
        binding does not name this session, when launch records exist
        for this session but none for the binding's current generation
        (an identity mismatch is never treated as a legacy launch), or
        when the window elapses without a single live root (an
        ambiguous or absent root refuses to guess)."""

        target = self._pid_association_target(
            session_id,
            cell_id=cell_id,
            binding_id=binding_id,
            seat_generation=seat_generation,
        )
        if isinstance(target, bool):
            return target
        generation, workspace_uuid, surface_uuid = target
        elapsed = 0.0
        while True:
            # Reviewer correction 60fa01a0: the observation taken before
            # an awaited sleep is never carried across it. Every probe
            # iteration re-proves, from durable state, that the exact
            # returned binding is STILL the active lead for this cell,
            # session, and generation; a binding retired or replaced
            # during the bounded wait leaves the rotation pending with
            # no new pid evidence and no completion.
            if not active_lead_binding_matches_in(
                self._database,
                binding_id=binding_id,
                cell_id=cell_id,
                session_id=session_id,
                generation=generation,
            ):
                return False
            owned_root = await self._surface_owned_root(
                session_id, workspace_uuid=workspace_uuid, surface_uuid=surface_uuid
            )
            if owned_root is not None:
                root, pid = owned_root
                # The write itself re-proves the same active-binding
                # identity INSIDE its own transaction (no interleaving
                # window between this check and the UPDATE).
                associated = associate_seat_pid(
                    self._database,
                    events=self._events,
                    cell_id=cell_id,
                    session_id=session_id,
                    generation=generation,
                    seat_pid=pid,
                    evidence="rotation:surface_owned_claude_root",
                    binding_id=binding_id,
                    # INFRA-319 (C09): the proven root's OS creation
                    # time completes the causal incarnation.
                    create_time=getattr(root, "create_time", None),
                )
                return associated is not None and associated.seat_pid == pid
            if elapsed >= self._registration_wait_seconds:
                return False
            await self._sleep(1.0)
            elapsed += 1.0
            if claim_token is not None and cell_id and handoff_id:
                self._renew(cell_id, handoff_id, claim_token, phase="seat_pid_wait")

    async def _seat_pid_matches_now(self, cell_id: str, session_id: str) -> bool:
        """Read-only, non-waiting twin of :meth:`_associate_seat_pid`
        (INFRA-579 round 4): would a claimed association of
        ``session_id``'s current lead seat succeed on its FIRST probe?
        The same identity precheck and the same one surface-owned-root
        probe decide it; nothing is written, claimed or renewed. The
        pre-claim ``abandon_required`` stop for a registered replacement
        asks this so a late pid match still reaches the claimed path that
        associates it and completes the rotation."""

        row = lead_seat_row(self._database, cell_id, session_id)
        if row is None:
            return False
        target = self._pid_association_target(
            session_id,
            cell_id=cell_id,
            binding_id=str(row["binding_id"]),
            seat_generation=int(row["generation"]),
        )
        if isinstance(target, bool):
            return target
        _generation, workspace_uuid, surface_uuid = target
        return (
            await self._surface_owned_root(
                session_id, workspace_uuid=workspace_uuid, surface_uuid=surface_uuid
            )
            is not None
        )

    def _pid_association_target(
        self,
        session_id: str,
        *,
        cell_id: str,
        binding_id: str,
        seat_generation: int | None,
    ) -> bool | tuple[int, str, str]:
        """The read-only identity precheck :meth:`_associate_seat_pid` and
        :meth:`_seat_pid_matches_now` share: a ``bool`` is the final
        answer without probing; otherwise the (seat generation, workspace
        uuid, surface uuid) the probe must attribute a root to."""

        if self._seat_root_probe is None:
            return True
        # The EXACT replacement seat: the durable binding the seat step
        # just returned, read by id -- never "whatever lead binding is
        # active", which a stale row could still answer with.
        # Reviewer correction 60fa01a0: the exact identity this rotation
        # was handed -- binding id, cell, session, AND the cmux seat
        # generation the seat step returned -- must still be the ACTIVE
        # lead in durable state. A missing row, a stale/closed/lost/
        # residual row, another role, another session, or another
        # generation is a retired or replaced seat: it acquires no pid
        # evidence and the rotation stays pending, never a false
        # active-seat proof. This same predicate is re-proven before
        # every probe and inside the association's own transaction.
        if seat_generation is None:
            return False
        generation = int(seat_generation)
        if not active_lead_binding_matches_in(
            self._database,
            binding_id=binding_id,
            cell_id=cell_id,
            session_id=session_id,
            generation=generation,
        ):
            return False
        launch = newest_launch(
            self._database,
            cell_id=cell_id,
            session_id=session_id,
            generation=generation,
        )
        if launch is None:
            any_launch = self._database.execute(
                "SELECT 1 FROM managed_launches WHERE cell_id = ? "
                "AND session_id = ? LIMIT 1",
                (cell_id, session_id),
            ).fetchone()
            # No managed launch was ever recorded for this session: a
            # legacy/unmanaged seat, nothing to associate. Any other
            # generation's record existing means the identity under
            # which the launch was recorded is not the seat's current
            # one -- refuse to guess, stay pending.
            return any_launch is None
        if launch.seat_pid is not None:
            return True
        # Sol correction C09 round 3: a merely matching scanned root is
        # never its own provenance. Without cmux's surface attribution
        # no positive launch-owned evidence exists, so nothing can be
        # associated and the rotation stays honestly pending.
        if self._seat_surface_processes is None:
            return False
        try:
            seat = self._bindings.get(binding_id)
        except Exception:
            return False
        workspace_uuid = str(getattr(seat, "workspace_uuid", "") or "")
        surface_uuid = str(getattr(seat, "surface_uuid", "") or "")
        if not workspace_uuid or not surface_uuid:
            return False
        return generation, workspace_uuid, surface_uuid

    async def _surface_owned_root(
        self, session_id: str, *, workspace_uuid: str, surface_uuid: str
    ) -> tuple[object, int] | None:
        """One read-only probe: the live claude root naming ``session_id``
        and its pid iff cmux attributes it to exactly ``surface_uuid``,
        else ``None``.

        INFRA-319 (Sol correction C09 round 3): the root must be
        POSITIVELY the process cmux attributes to the exact surface this
        launch created -- launch-owned evidence, independent of the
        session-argv scan that found it. A root the surface does not own
        (an independently started matching process) is not this launch's
        incarnation and is treated exactly like no root at all: the window
        keeps waiting for the real child and never manufactures one."""

        probe = self._seat_root_probe
        surface_processes = self._seat_surface_processes
        if probe is None or surface_processes is None:
            return None
        root: object | None
        try:
            root = probe(session_id)
        except Exception:
            root = None
        pid = getattr(root, "pid", None)
        if not (isinstance(pid, int) and pid > 0):
            return None
        try:
            surfaces = await surface_processes(workspace_uuid)
        except Exception:
            surfaces = ()
        owned = surface_owned_pids(surfaces, surface_uuid=surface_uuid)
        if not surface_owns_process(root, owned):
            return None
        return root, pid

    async def _replacement_is_registered(
        self,
        session_id: str,
        *,
        cell_id: str | None = None,
        handoff_id: str | None = None,
        claim_token: str | None = None,
    ) -> bool:
        """Poll immediately, then every 1.0s (via the injected sleep)
        until an active registration for ``session_id`` is observed or
        ``registration_wait_seconds`` elapses (0 checks exactly once).
        A caller that still owns the journaled claim renews it on every
        wait iteration, so this bounded stretch never ages the claim
        toward a false expiry."""

        elapsed = 0.0
        while True:
            if self._database.execute(
                "SELECT 1 FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active' LIMIT 1",
                (session_id,),
            ).fetchone() is not None:
                return True
            if elapsed >= self._registration_wait_seconds:
                return False
            await self._sleep(1.0)
            elapsed += 1.0
            if claim_token is not None and cell_id and handoff_id:
                self._renew(
                    cell_id, handoff_id, claim_token, phase="registration_wait"
                )

    async def _replacement_trust_pinned(
        self,
        session_id: str,
        *,
        cell_id: str,
        workspace_uuid: str,
        surface_uuid: str,
        handoff_id: str | None = None,
        claim_token: str | None = None,
    ) -> bool:
        """Poll immediately, then every 1.0s (via the injected sleep)
        until an ACTIVE ``channel_trust_anchors`` row is pinned to
        EXACTLY (``session_id``, ``cell_id``, ``workspace_uuid``,
        ``surface_uuid``) — i.e. ``bound_seat_at`` would succeed for
        this replacement seat — or ``registration_wait_seconds``
        elapses (0 checks exactly once). The same bounded window and
        claim-renewal shape as :meth:`_replacement_is_registered`."""

        try:
            canonical_session = str(uuid.UUID(str(session_id)))
        except ValueError:
            return False
        elapsed = 0.0
        while True:
            if self._database.execute(
                "SELECT 1 FROM channel_trust_anchors WHERE state = 'active' "
                "AND session_id = ? AND cell_id = ? AND workspace_uuid = ? "
                "AND surface_uuid = ? LIMIT 1",
                (canonical_session, cell_id, workspace_uuid, surface_uuid),
            ).fetchone() is not None:
                return True
            if elapsed >= self._registration_wait_seconds:
                return False
            await self._sleep(1.0)
            elapsed += 1.0
            if claim_token is not None and cell_id and handoff_id:
                self._renew(cell_id, handoff_id, claim_token, phase="trust_wait")

    def _trust_outcome_for(
        self,
        cell_id: str,
        *,
        session_id: str,
        workspace_uuid: str,
        surface_uuid: str,
    ) -> str | None:
        """``"rebound"`` when the pinned anchor was carried forward
        (unchanged content), ``"captured"`` when it was captured after
        the visible confirmation path, or ``None`` when no anchor is
        pinned or its provenance cannot be determined from the event
        log."""

        try:
            canonical_session = str(uuid.UUID(str(session_id)))
        except ValueError:
            return None
        anchor_row = self._database.execute(
            "SELECT anchor_id FROM channel_trust_anchors WHERE state = "
            "'active' AND session_id = ? AND cell_id = ? AND "
            "workspace_uuid = ? AND surface_uuid = ?",
            (canonical_session, cell_id, workspace_uuid, surface_uuid),
        ).fetchone()
        if anchor_row is None:
            return None
        event_row = self._database.execute(
            "SELECT event_type FROM events WHERE aggregate_type = "
            "'channel_trust_anchor' AND aggregate_id = ? AND event_type IN "
            "('channel_trust_anchor.captured', 'channel_trust_anchor.rebound') "
            "ORDER BY sequence DESC LIMIT 1",
            (str(anchor_row["anchor_id"]),),
        ).fetchone()
        if event_row is None:
            return None
        event_type = str(event_row["event_type"])
        if event_type == "channel_trust_anchor.rebound":
            return "rebound"
        if event_type == "channel_trust_anchor.captured":
            return "captured"
        return None

    def _newest_confirmation_receipt(
        self, cell_id: str, session_id: str
    ) -> str | None:
        """The newest non-superseded ``channel.approval_required``
        receipt naming ``session_id`` as either the ``anchor_present``
        or the INFRA-263 stale-anchor evidence's own session — the same
        selection :meth:`ChannelTrustAnchors.capture_after_confirmation`
        uses, so the receipt named in a ``confirmation_required`` report
        is exactly the one that would settle it."""

        try:
            canonical_session = str(uuid.UUID(str(session_id)))
        except ValueError:
            return None
        rows = self._database.execute(
            "SELECT operation_id, result_json FROM control_operations "
            "WHERE cell_id = ? AND kind = 'channel.approval_required' "
            "AND state != 'superseded' ORDER BY created_at DESC, rowid DESC",
            (cell_id,),
        ).fetchall()
        for row in rows:
            try:
                result = json.loads(str(row["result_json"]))
            except (TypeError, ValueError):
                continue
            if not isinstance(result, dict):
                continue
            try:
                result_session = str(uuid.UUID(str(result.get("session_id"))))
            except ValueError:
                continue
            if result_session != canonical_session:
                continue
            if (
                result.get("first_failure") == "anchor_present"
                or result.get("stale_anchor_id") is not None
            ):
                return str(row["operation_id"])
        return None

    def _attempt_open(self, handoff_id: str) -> bool:
        """True while a journaled ``lead_rotation.attempt`` for
        ``handoff_id`` has no matching ``lead_rotation.completed`` that
        CLOSED it (i.e. no completion journaled after it). Only such an
        open attempt may resume through the seat and registration
        phases; a handoff without one — including every handoff
        consumed before the attempt journal existed — never satisfies a
        new rotation request (Sol correction 3c1651df).

        Sol D2 (INFRA-180 packet rework): a checkpoint shape can now
        open-and-close its OWN claim on this same handoff before ever
        reaching a transfer (``_close_claimed_attempt``), so one
        handoff can carry several attempt/completed pairs over its
        lifetime -- the ``closed.sequence > events.sequence``
        correlation (rather than "no completion ever, for any attempt")
        is what keeps a stale checkpoint-blocked closure from
        permanently masking a LATER, genuine attempt's own completion
        on the same handoff."""

        return self._database.execute(
            "SELECT 1 FROM events WHERE event_type = 'lead_rotation.attempt' "
            "AND aggregate_id = ? AND NOT EXISTS ("
            "SELECT 1 FROM events AS closed "
            f"WHERE closed.event_type IN {_CLOSING_EVENT_SQL} "
            "AND closed.aggregate_id = ? "
            "AND closed.sequence > events.sequence) LIMIT 1",
            (handoff_id, handoff_id),
        ).fetchone() is not None

    def _automatic_completion(self, handoff_id: str, incumbent_session: str) -> bool:
        """True when this handoff's newest ``lead_rotation.completed`` is a
        genuine transfer onto ``incumbent_session`` that closed an attempt
        which had already returned a pending report (INFRA-269).

        Such a completion was journaled by the durable continuation with
        no foreground caller present, so a rerun is a retry owed that
        result. A completion with no pending marker between its attempt
        and itself was delivered in the foreground, and a later rerun
        keeps today's consumed-handoff behaviour (Sol 3c1651df /
        52d15493: a fresh handoff request is filed).
        """

        completed = self._database.execute(
            "SELECT sequence, payload_json FROM events "
            "WHERE event_type = 'lead_rotation.completed' AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (handoff_id,),
        ).fetchone()
        if completed is None:
            return False
        payload = _payload_object(completed["payload_json"])
        if payload is None:
            return False
        if payload.get("outcome") != "complete":
            return False
        if payload.get("replacement_session") != incumbent_session:
            return False
        completed_sequence = int(completed["sequence"])
        attempt = self._database.execute(
            "SELECT sequence FROM events "
            "WHERE event_type = 'lead_rotation.attempt' AND aggregate_id = ? "
            "AND sequence < ? ORDER BY sequence DESC LIMIT 1",
            (handoff_id, completed_sequence),
        ).fetchone()
        if attempt is None:
            return False
        attempt_sequence = int(attempt["sequence"])
        pending = self._database.execute(
            "SELECT 1 FROM events WHERE event_type = 'lead_rotation.pending' "
            "AND aggregate_id = ? AND sequence > ? AND sequence < ? LIMIT 1",
            (handoff_id, attempt_sequence, completed_sequence),
        ).fetchone()
        return pending is not None

    async def _already_completed_report(
        self,
        *,
        cell_id: str,
        handoff_id: str,
        incumbent_session: str,
        incumbent_profile: str | None,
        cwd: str | None,
    ) -> RotationReport:
        """Re-deliver, with ZERO NEW rotation state changes, the
        ``complete`` outcome an earlier rotation already journaled
        automatically (see ``_automatic_completion``) — every rerun of
        this same handoff must observe the identical outcome, never a
        second transfer, a fresh handoff request, or a second
        ``lead_rotation.completed``.

        ``successor_acknowledged`` and ``incumbent_close_pending`` are
        RE-DERIVED here exactly as ``_completion_report`` derives them
        (INFRA-281, decision D3) — including retrying a still-pending
        incumbent close, the one exception to "zero state changes": that
        retry is the same idempotent, already-owed cleanup effect
        ``CmuxResidualSweep`` would eventually make on its own tick, so
        replaying it here converges a crash-interrupted close without
        ever repeating the transfer or the completion journal."""

        binding = self._bindings.active_lead(cell_id)
        binding_id: str | None = None
        trust: str | None = None
        if binding is not None and binding.session_id == incumbent_session:
            binding_id = binding.binding_id
            trust = self._trust_outcome_for(
                cell_id,
                session_id=incumbent_session,
                workspace_uuid=binding.workspace_uuid,
                surface_uuid=binding.surface_uuid,
            )
        binding_generation = self._binding_generation(cell_id)
        close_hold = await self._resolve_incumbent_close(cell_id)
        return RotationReport(
            ok=True,
            phase="already_completed",
            cell_id=cell_id,
            handoff_id=handoff_id,
            replacement_session=incumbent_session,
            profile=incumbent_profile,
            binding_id=binding_id,
            cwd=cwd,
            binding_generation=binding_generation,
            trust=trust,
            successor_acknowledged=self._successor_acknowledged(handoff_id),
            incumbent_close_pending=close_hold is not None,
            incumbent_close_hold=close_hold,
        )

    def _claim_attempt(
        self,
        cell_id: str,
        handoff_id: str,
        *,
        check_reseat: bool = True,
        abandon: bool = False,
    ) -> tuple[str | None, str | None]:
        """Atomically claim exclusive rotation ownership for this handoff.

        ``abandon`` (INFRA-579, ``rotate-lead --abandon``): take over an
        EXISTING open attempt only. Inside this same transaction, no open
        owner refuses ``_ABANDON_NO_OPEN_OWNER`` (never appends a fresh
        attempt), and a handoff whose replacement is already the cell's
        session refuses ``_ABANDON_REPLACEMENT_IS_INCUMBENT`` -- both
        before any append.

        ``check_reseat`` (Sol f43f4cad finding P3, item 2): when set,
        the very first read inside this transaction is
        ``failed_launch_reseats`` -- before the ownership read, before
        any append. A live (``staged``/``transferred``) row refuses
        with the ``_LIVE_RESEAT_REFUSAL`` sentinel and claims nothing,
        closing the window between this cell's queue admission and its
        claim in which a reseat could have staged for another cell.

        Sol 524a38ed finding 3 established the write-ahead claim; Sol
        04d013b0 finding 4 makes it a durable exclusive OWNERSHIP
        protocol over the events journal. Ownership events —
        ``lead_rotation.attempt`` (the initial claim) and
        ``lead_rotation.takeover`` (adoption of an expired claim) —
        each carry a unique ``claim_token``; the NEWEST ownership event
        for an open attempt names the current owner, and the owner
        proves liveness by appending ``lead_rotation.renewed`` events
        carrying its token at every phase transition (plus the
        in-transfer heartbeat that brackets the unbounded
        acknowledgement stream).

        Everything here — the newest-ownership read, the expiry
        decision, and the append — runs inside ONE
        ``database.transaction()`` (``BEGIN IMMEDIATE`` takes the write
        lock at BEGIN), so writers are fully serialized:

        - No open attempt: append the claim; this caller owns it.
        - Open attempt whose owner is LIVE (its newest renewal — or the
          ownership event itself when none exists — is within
          ``registration_wait_seconds + 300s``): fail closed. A slow
          but renewing owner can therefore never be stolen on the
          original claim's wall-clock age alone.
        - Open attempt whose owner EXPIRED: an atomic takeover CAS. The
          same transaction re-verifies the target is still the newest
          ownership event AND that no takeover already references it
          (the NOT-EXISTS guard) before appending the takeover — so of
          any number of concurrent adopters exactly one appends, and
          every loser's own serialized transaction then observes a
          fresh takeover it did not create and fails closed.

        The claim guards only the pre-transfer window (a committed
        transfer resumes through the ``transfer_already_committed``
        branch, whose phases are idempotent and whose completion is a
        CAS). An unparsable timestamp fails closed. Returns
        ``(refusal_reason, None)`` on refusal or ``(None, claim_token)``
        when ownership is acquired, fresh or taken over.
        """

        now = datetime.now(UTC)
        token = uuid.uuid4().hex
        bound = self._registration_wait_seconds + _CLAIM_AGE_MARGIN_SECONDS
        refusal = (
            "rotation attempt already in progress for handoff "
            f"{handoff_id!r}: another rotate-lead holds the journaled "
            f"claim (renewed within the {bound:g}s liveness bound); "
            "nothing was transferred or launched. Retry once it "
            "completes or its claim expires without renewal"
        )
        with self._database.transaction() as connection:
            if check_reseat and self._live_reseat_exists_in(connection):
                return _LIVE_RESEAT_REFUSAL, None
            # INFRA-370: a cell with an unfinished AccountSwitch is not
            # rotatable -- the smallest read-side check on the same
            # dispatch fence ``cells._dispatch_locked`` also consults,
            # read via the leaf ``account_switch`` module so this module
            # never imports it back.
            open_switch = open_switch_identity_in(connection, cell_id)
            if open_switch is not None:
                return _live_account_switch_refusal(open_switch), None
            # Sol D2 (INFRA-180 packet rework): correlated on
            # ``closed.sequence > events.sequence`` (not "any completion
            # ever exists for this aggregate") -- a checkpoint shape's
            # own early claim/close cycle (see ``_close_claimed_attempt``)
            # can leave earlier, ALREADY-closed ownership events behind
            # on this same handoff; only a completion journaled AFTER a
            # given ownership event closes THAT one, so a later, fresh
            # claim on the same handoff is still correctly seen as open.
            # Shared with ``_handoff_owner_is_live_in`` and
            # ``live_rotation_owner_in`` (Sol f43f4cad follow-up) rather
            # than copied.
            owner = _newest_open_ownership_event(connection, handoff_id)
            if abandon:
                if owner is None:
                    return _ABANDON_NO_OPEN_OWNER, None
                current = connection.execute(
                    "SELECT c.session_id AS incumbent, "
                    "h.replacement_session_id AS replacement "
                    "FROM project_cells AS c JOIN handoffs AS h "
                    "ON h.handoff_id = ? WHERE c.cell_id = ?",
                    (handoff_id, cell_id),
                ).fetchone()
                if (
                    current is not None
                    and current["replacement"] is not None
                    and str(current["replacement"]) == str(current["incumbent"])
                ):
                    return _ABANDON_REPLACEMENT_IS_INCUMBENT, None
            if owner is None:
                self._events.append(
                    connection,
                    EventInput(
                        event_type="lead_rotation.attempt",
                        aggregate_type="handoff",
                        aggregate_id=handoff_id,
                        payload={"cell_id": cell_id, "claim_token": token},
                    ),
                )
                return None, token
            owner_sequence = int(owner["sequence"])
            owner_token = _payload_token(owner["payload_json"])
            liveness = _newest_liveness_stamp(
                connection,
                handoff_id,
                owner_sequence=owner_sequence,
                owner_token=owner_token,
                fallback=str(owner["occurred_at"]),
            )
            age = _seconds_since(liveness, now)
            if (age is None or age <= bound) and not _owner_yielded(
                connection,
                handoff_id,
                owner_sequence=owner_sequence,
                owner_token=owner_token,
            ):
                return refusal, None
            # Expired owner: the takeover CAS. The NOT-EXISTS guard runs
            # in this same serialized transaction, so exactly one
            # concurrent adopter appends the takeover.
            taken = connection.execute(
                "SELECT 1 FROM events "
                "WHERE event_type = 'lead_rotation.takeover' "
                "AND aggregate_id = ? AND sequence > ? LIMIT 1",
                (handoff_id, owner_sequence),
            ).fetchone()
            if taken is not None:
                return refusal, None
            self._events.append(
                connection,
                EventInput(
                    event_type="lead_rotation.takeover",
                    aggregate_type="handoff",
                    aggregate_id=handoff_id,
                    payload={
                        "cell_id": cell_id,
                        "claim_token": token,
                        "supersedes_sequence": owner_sequence,
                        "supersedes_token": owner_token,
                    },
                ),
            )
        return None, token

    def _renew(
        self, cell_id: str, handoff_id: str, claim_token: str, *, phase: str
    ) -> None:
        """Append one durable claim renewal proving the owner is alive."""

        with self._database.transaction() as connection:
            self._events.append(
                connection,
                EventInput(
                    event_type="lead_rotation.renewed",
                    aggregate_type="handoff",
                    aggregate_id=handoff_id,
                    payload={
                        "cell_id": cell_id,
                        "claim_token": claim_token,
                        "phase": phase,
                    },
                ),
            )

    async def _renew_periodically(
        self, cell_id: str, handoff_id: str, claim_token: str
    ) -> None:
        """Heartbeat the claim while the transfer (and its unbounded
        acknowledgement runner stream) runs; cancelled when it returns."""

        while True:
            await self._sleep(self._renewal_interval_seconds)
            self._renew(
                cell_id, handoff_id, claim_token, phase="acknowledgement_turn"
            )

    def _journal_completed(
        self,
        cell_id: str,
        handoff_id: str,
        replacement_session: str | None,
        *,
        outcome: str = "complete",
        binding_id: str | None = None,
        seat_generation: int | None = None,
    ) -> bool:
        """Atomically close the open attempt with its one completion.

        Reviewer correction 60fa01a0: when ``binding_id`` names the
        exact cmux seat binding this rotation was handed, the completion
        is journaled ONLY while that durable row is still the ACTIVE
        lead for this cell and ``replacement_session`` -- checked on
        this same connection, inside this same ``BEGIN IMMEDIATE``
        transaction, so no awaited wait between the seat step and this
        write can hand a retired or replaced seat a ``complete`` report.
        A binding row that is missing, retired, replaced, re-roled, or
        at another cmux generation than ``seat_generation`` raises
        :class:`SeatBindingRetired` before anything is appended.

        Sol 04d013b0 finding 5: the openness check used to run OUTSIDE
        the append transaction, so concurrent post-transfer recovery
        could journal duplicate completion events. Check and append now
        run inside ONE ``BEGIN IMMEDIATE`` transaction — the same
        serialized check-then-append pattern as the claim — so exactly
        one caller appends ``lead_rotation.completed`` and returns True
        (earning the one ``complete`` report); every other concurrent
        caller observes the closed attempt and returns False.

        ``outcome`` (INFRA-180 packet D2 rework) discriminates a genuine
        transfer completion (``"complete"``, the default -- carries the
        replacement session) from an early claim closed WITHOUT a
        transfer (``"blocked"`` -- see ``_close_claimed_attempt``, whose
        ``replacement_session`` is ``None``). A checkpoint shape's own
        claim/close cycle can leave an EARLIER, already-``"blocked"``-
        closed completion behind on this same handoff before a LATER
        attempt genuinely transfers and completes -- the openness check
        below is therefore correlated on ``closed.sequence >
        events.sequence`` (a completion journaled AFTER this specific
        attempt), never "any completion ever recorded for this
        aggregate", so that earlier closure can never mask this
        attempt's own completion. Only the event payload differs by
        outcome: ``_attempt_open``'s existence check reads the same
        correlation and never inspects the payload, so either outcome
        closes its OWN attempt identically for that purpose.
        """

        with self._database.transaction() as connection:
            if binding_id is not None:
                seat = connection.execute(
                    "SELECT role, state, cell_id, session_id, generation "
                    "FROM cmux_surface_bindings WHERE binding_id = ?",
                    (binding_id,),
                ).fetchone()
                if seat is None or seat_generation is None:
                    raise SeatBindingRetired(
                        f"seat binding {binding_id} has no provable durable "
                        f"active-lead identity for cell {cell_id!r} session "
                        f"{replacement_session}; completion refused"
                    )
                if (
                    str(seat["role"]) != "lead"
                    or str(seat["state"]) != "active"
                    or str(seat["cell_id"]) != str(cell_id)
                    or str(seat["session_id"]) != str(replacement_session)
                    or int(seat["generation"]) != int(seat_generation)
                ):
                    raise SeatBindingRetired(
                        f"seat binding {binding_id} is no longer the active "
                        f"lead for cell {cell_id!r} session "
                        f"{replacement_session} at generation "
                        f"{seat_generation} (role={seat['role']!r}, "
                        f"state={seat['state']!r}, generation="
                        f"{seat['generation']!r}); completion refused"
                    )
            open_attempt = connection.execute(
                "SELECT 1 FROM events "
                "WHERE event_type = 'lead_rotation.attempt' "
                "AND aggregate_id = ? AND NOT EXISTS ("
                "SELECT 1 FROM events AS closed "
                f"WHERE closed.event_type IN {_CLOSING_EVENT_SQL} "
                "AND closed.aggregate_id = ? "
                "AND closed.sequence > events.sequence) LIMIT 1",
                (handoff_id, handoff_id),
            ).fetchone()
            if open_attempt is None:
                return False
            self._events.append(
                connection,
                EventInput(
                    event_type="lead_rotation.completed",
                    aggregate_type="handoff",
                    aggregate_id=handoff_id,
                    payload={
                        "cell_id": cell_id,
                        "replacement_session": replacement_session,
                        "outcome": outcome,
                    },
                ),
            )
            # INFRA-579: this close ends the handoff's rotation attempt, so
            # a pending ``rotation_abandon_required`` notice naming it is
            # withdrawn in the SAME transaction (a late registration that
            # completed the rotation leaves nothing to abandon).
            self._withdraw_abandon_required_in(
                connection,
                handoff_id,
                answer=f"rotation attempt closed ({outcome}); nothing to abandon",
            )
            if outcome == "complete":
                # Merger correction ec3302f2 packet 8: completion and the
                # release of this rotation's queue item commit together,
                # keyed on the handoff so a newer item for the same cell
                # is never deleted.
                connection.execute(
                    "DELETE FROM rotation_queue WHERE cell_id = ? "
                    "AND handoff_id = ?",
                    (cell_id, handoff_id),
                )
        return True

    def _close_claimed_attempt(self, cell_id: str, handoff_id: str) -> None:
        """Close a claim acquired EARLY by a checkpoint shape before a
        blocked/awaiting report, so the next rotation is not refused at
        phase "claim" until the claim ages past its liveness bound.

        Sol D2 (INFRA-180 packet rework): the checkpoint shapes now
        acquire the exclusive rotation claim before invoking the
        checkpoint callable, ahead of the ordinary claim acquisition at
        the transfer. Every return between that early acquisition and
        the transfer reuse (a checkpoint failure, a still-dirty
        worktree, the HEAD/origin refusal, a stale-handoff or
        already-committed fresh-handoff request) must therefore close
        the same attempt this call opened -- nothing else will. Uses
        the ``outcome="blocked"`` variant of ``_journal_completed``
        rather than its default: no transfer ever happened here, so
        recording ``"complete"`` (with a fabricated replacement session)
        would misrepresent this rotation's outcome, even though
        ``_attempt_open``'s bare existence check treats both variants
        identically.
        """

        self._journal_completed(cell_id, handoff_id, None, outcome="blocked")

    # ------------------------------------------------------------------
    # INFRA-579 S6: bounded relaunch and operator abandon
    # ------------------------------------------------------------------

    async def abandon(
        self, cell_id: str, *, handoff_id: str | None = None
    ) -> RotationReport:
        """``rotate-lead --abandon``: close the cell's open rotation attempt
        for good (INFRA-579 S6).

        Entry point: ``rotate-lead --cell X --abandon [--handoff H]``.
        ``handoff_id`` (``--handoff``, what the ``abandon_required``
        decision's command names) scopes the abandon to that exact
        handoff: when it is not the cell's newest handoff the call refuses
        ``no_open_attempt`` with zero writes, so a stale copy of the
        command can never abandon a LATER rotation.

        Takes over ONLY an existing open attempt (``_claim_attempt``'s
        ``abandon`` mode, which re-checks "an open owner exists" and
        "the replacement is not already the incumbent" inside the claim
        transaction itself -- a completion or transfer that commits after
        this call's pre-reads is refused, never abandoned). Then retires
        the untransferred replacement seat (reason ``rotation_abandoned``,
        with the channel-hub cleanup), revokes its first-turn permit, and
        -- in ONE transaction that first re-checks this call's claim is
        still the newest open owner -- journals ``lead_rotation.abandoned``
        (which closes the attempt for :meth:`_attempt_open`, the claim,
        and the daemon's continuation), withdraws a pending
        ``rotation_abandon_required`` notice, releases the queue item, and
        returns the cell from ``handoff_required`` to ``active`` on its
        unchanged incumbent so a later ``request-rotation`` is admitted. A
        provider-capped incumbent stays ``handoff_required`` instead, so
        capacity reconciliation forms a fresh machine handoff for it.

        Refusals: ``no_open_attempt`` (nothing to abandon -- including an
        attempt that closed between the pre-read and the claim, or a
        ``--handoff`` that is not the newest; zero writes),
        ``replacement_active`` (the transfer committed -- the replacement
        IS the incumbent; zero writes), ``rotation_owner_live`` (another
        invocation owns this attempt, before or after the seat retire;
        nothing journaled). A replay after a successful abandon reports
        ``already_abandoned`` and writes nothing.
        """

        row = self._cell_row(cell_id)
        if row is None:
            return self._blocked(
                cell_id, None, phase="precondition",
                failure=f"cell {cell_id!r} does not exist",
            )
        newest = self._newest_handoff_id(cell_id)
        if handoff_id is not None and handoff_id != newest:
            return _rotation_refused(
                "no_open_attempt",
                cell_id=cell_id,
                handoff_id=handoff_id,
                phase="precondition",
                failure=(
                    f"handoff {handoff_id!r} is not cell {cell_id!r}'s "
                    f"current rotation (its newest handoff is {newest!r}); "
                    "the rotation it named already ended, so there is "
                    "nothing to abandon; nothing was written"
                ),
            )
        handoff_id = newest
        if (
            handoff_id is not None
            and not self._attempt_open(handoff_id)
            and self._newest_closer(handoff_id) == _ABANDONED_EVENT
        ):
            return RotationReport(
                ok=True,
                phase="already_abandoned",
                cell_id=cell_id,
                handoff_id=handoff_id,
            )
        no_open_attempt = _rotation_refused(
            "no_open_attempt",
            cell_id=cell_id,
            handoff_id=handoff_id,
            phase="precondition",
            failure=(
                f"cell {cell_id!r} has no open rotation attempt to "
                "abandon; nothing was written"
            ),
        )
        if handoff_id is None or not self._attempt_open(handoff_id):
            return no_open_attempt
        handoff = self._handoffs.get(handoff_id)
        replacement = (
            None
            if handoff.replacement_session_id is None
            else str(handoff.replacement_session_id)
        )
        profile = handoff.replacement_profile_alias
        replacement_active = _rotation_refused(
            "replacement_active",
            cell_id=cell_id,
            handoff_id=handoff_id,
            phase="precondition",
            replacement_session=replacement,
            profile=profile,
            failure=(
                f"replacement session {replacement} already owns the "
                "cell (the transfer committed); abandoning would retire "
                "a live lead. Let rotate-lead finish the rotation "
                "instead; nothing was written"
            ),
        )
        incumbent = None if row["session_id"] is None else str(row["session_id"])
        if replacement is not None and replacement == incumbent:
            return replacement_active
        # The authoritative checks: inside the claim transaction.
        refusal, claim_token = self._claim_attempt(
            cell_id, handoff_id, check_reseat=False, abandon=True
        )
        if refusal == _ABANDON_NO_OPEN_OWNER:
            return no_open_attempt
        if refusal == _ABANDON_REPLACEMENT_IS_INCUMBENT:
            return replacement_active
        if refusal is not None:
            return _rotation_refused(
                "rotation_owner_live",
                cell_id=cell_id,
                handoff_id=handoff_id,
                phase="claim",
                replacement_session=replacement,
                profile=profile,
                failure=refusal,
            )
        # Re-read under the claim: the incumbent the cell-state reset and
        # the capped check below act on is the one the claim was taken on.
        row = self._cell_row(cell_id)
        incumbent = None if row["session_id"] is None else str(row["session_id"])
        retired = True
        if replacement is not None:
            retired = await self._retire_replacement(
                cell_id, replacement, reason="rotation_abandoned"
            )
        capped = incumbent is not None and self._incumbent_provider_capped(
            cell_id, incumbent
        )
        with self._database.transaction() as connection:
            if not self._still_owner_in(connection, handoff_id, claim_token):
                return _rotation_refused(
                    "rotation_owner_live",
                    cell_id=cell_id,
                    handoff_id=handoff_id,
                    phase="claim",
                    replacement_session=replacement,
                    profile=profile,
                    failure=(
                        f"another rotate-lead took over handoff "
                        f"{handoff_id!r} while this abandon retired the "
                        "replacement seat; nothing was journaled. Rerun "
                        "--abandon once that invocation yields"
                    ),
                )
            if replacement is not None:
                self._revoke_replacement_permits_in(
                    connection,
                    handoff_id,
                    replacement,
                    reason="rotation_abandoned",
                )
            self._events.append(
                connection,
                EventInput(
                    # INFRA-579 correction e677d58a packet 7(a): a literal
                    # here (not the ``_ABANDONED_EVENT`` name) so the
                    # events.md generator's AST scan sees it.
                    event_type="lead_rotation.abandoned",
                    aggregate_type="handoff",
                    aggregate_id=handoff_id,
                    payload={
                        "cell_id": cell_id,
                        "replacement_session": replacement,
                        "claim_token": claim_token,
                        "seat_closed": retired,
                        "incumbent_capped": capped,
                    },
                ),
            )
            self._withdraw_abandon_required_in(connection, handoff_id)
            connection.execute(
                "DELETE FROM rotation_queue WHERE cell_id = ? "
                "AND (handoff_id = ? OR handoff_id IS NULL)",
                (cell_id, handoff_id),
            )
            if incumbent is not None and not capped:
                connection.execute(
                    "UPDATE project_cells SET state = 'active', updated_at = ? "
                    "WHERE cell_id = ? AND session_id = ? "
                    "AND profile_alias IS ? AND state = 'handoff_required'",
                    (
                        datetime.now(UTC).isoformat(),
                        cell_id,
                        incumbent,
                        row["profile_alias"],
                    ),
                )
        return RotationReport(
            ok=True,
            phase="abandoned",
            cell_id=cell_id,
            handoff_id=handoff_id,
            replacement_session=replacement,
            profile=profile,
            failure=(
                None
                if retired
                else (
                    f"replacement seat for {replacement} did not confirm its "
                    "close; it is marked residual for the residual sweep"
                )
            ),
        )

    @staticmethod
    def _still_owner_in(
        connection: sqlite3.Connection, handoff_id: str, claim_token: str | None
    ) -> bool:
        """True when ``claim_token`` still names the newest OPEN ownership
        event for ``handoff_id`` -- read on the caller's transaction so the
        write that follows is fenced against a takeover or a close that
        landed while this owner awaited."""

        owner = _newest_open_ownership_event(connection, handoff_id)
        return (
            owner is not None
            and claim_token is not None
            and _payload_token(owner["payload_json"]) == claim_token
        )

    async def _bounded_relaunch(
        self,
        *,
        cell_id: str,
        handoff_id: str,
        replacement_session: str,
        profile: str | None,
        claim_token: str | None,
        commit_transfer: bool,
        phase: str,
    ) -> RotationReport | None:
        """INFRA-579 S6 bound, decided BEFORE this window's pending marker
        is journaled so the relaunch runs under a claim that has NOT
        yielded (``_owner_yielded`` treats any pending marker after the
        owner's newest renewal as yielded, which would let ``--abandon``
        or another tick take the claim mid-relaunch).

        ``None`` means "no relaunch now": the caller journals its pending
        marker and reports pending as before. That holds for a
        non-committing ensure, for a replacement waiting on its
        development-channel dialog confirmation (an open
        ``channel.approval_required`` receipt -- relaunching would only
        raise the same dialog again), and while this window is not yet
        the ``_MAX_PENDING_PER_REPLACEMENT``-th (a window counts only once
        ``registration_wait_seconds`` actually elapsed since it opened,
        see :meth:`_replacement_window_count`).

        Past the bound, a relaunch runs ONLY for an unregistered
        replacement while the rotation has replacements left
        (``_MAX_REPLACEMENTS_PER_ATTEMPT``, counted independently of any
        registration). Otherwise -- the cap is spent, or the replacement
        HAS an active channel registration (it came up; only its pid
        could not be matched to its cmux surface) -- the pending marker
        is journaled (the owner yields), the operator is signalled once,
        and ``abandon_required`` returns. A registered replacement is
        never retired by the harness: a later tick whose pid association
        succeeds completes the rotation (and withdraws the signal), or
        the operator abandons it."""

        if not commit_transfer:
            return None
        if self._newest_confirmation_receipt(cell_id, replacement_session):
            return None
        windows = self._replacement_window_count(
            handoff_id, replacement_session, prospective=True
        )
        if windows < _MAX_PENDING_PER_REPLACEMENT:
            return None
        registered = self._registered_now(replacement_session)
        if registered or self._replacements_spent(cell_id, replacement_session):
            self._journal_pending(
                cell_id=cell_id,
                handoff_id=handoff_id,
                replacement_session=replacement_session,
                phase=phase,
                claim_token=claim_token,
            )
            return self._abandon_required(
                cell_id,
                handoff_id,
                replacement_session=replacement_session,
                profile=profile,
                registered=registered,
            )
        if claim_token is not None:
            self._renew(cell_id, handoff_id, claim_token, phase="relaunch")
        return await self._relaunch_replacement(
            cell_id=cell_id,
            handoff_id=handoff_id,
            handoff=self._handoffs.get(handoff_id),
            replacement_session=replacement_session,
            claim_token=claim_token,
        )

    async def _relaunch_replacement(
        self,
        *,
        cell_id: str,
        handoff_id: str,
        handoff: HandoffRecord,
        replacement_session: str,
        claim_token: str | None,
    ) -> RotationReport:
        """Retire a replacement that never came up and continue the SAME
        rotation with a fresh one through the existing launch path
        (INFRA-579 S6). Runs only under a live, un-yielded claim.

        Journal first (``lead_rotation.replacement_abandoned``, deduped per
        handoff and session) so a crash anywhere below converges: the next
        run sees the marker at :meth:`_rotate_at_head`'s top and finishes
        these idempotent steps instead of re-staging the session. Then the
        seat is retired. ONE transaction re-checks that ``claim_token`` is
        still the newest open owner, revokes the permit and closes the
        attempt (``replacement_abandoned``); only when THAT close landed is
        a fresh handoff carrying the same document submitted -- through
        :meth:`HandoffService.submit_superseding`, which inserts only while
        this handoff is still the cell's newest -- and :meth:`rotate`
        re-entered, so the queue item rebinds to the fresh handoff (the
        ordinary submitted-handoff path mints a new session and profile).
        A crash between the close and the submit converges the same way:
        the next run claims a fresh attempt on this handoff and closes it."""

        self._journal_replacement_abandoned(
            cell_id=cell_id,
            handoff_id=handoff_id,
            replacement_session=replacement_session,
            claim_token=claim_token,
        )
        await self._retire_replacement(
            cell_id, replacement_session, reason="replacement_abandoned"
        )
        with self._database.transaction() as connection:
            closed = self._still_owner_in(connection, handoff_id, claim_token)
            if closed:
                self._revoke_replacement_permits_in(
                    connection,
                    handoff_id,
                    replacement_session,
                    reason="replacement_abandoned",
                )
                self._events.append(
                    connection,
                    EventInput(
                        event_type="lead_rotation.completed",
                        aggregate_type="handoff",
                        aggregate_id=handoff_id,
                        payload={
                            "cell_id": cell_id,
                            "replacement_session": None,
                            "outcome": "replacement_abandoned",
                        },
                    ),
                )
                self._withdraw_abandon_required_in(
                    connection,
                    handoff_id,
                    answer=(
                        "rotation attempt closed (replacement_abandoned); "
                        "nothing to abandon"
                    ),
                )
        if not closed:
            return self._blocked(
                cell_id,
                handoff_id,
                phase="claim",
                failure=(
                    f"the relaunch of replacement {replacement_session} lost "
                    f"its claim on handoff {handoff_id!r} before closing it "
                    "(another invocation took over or closed the attempt); "
                    "no fresh handoff was submitted"
                ),
            )
        fresh = self._handoffs.submit_superseding(
            handoff.document, supersedes=handoff_id
        )
        if fresh is None:
            return self._blocked(
                cell_id,
                handoff_id,
                phase="completed_elsewhere",
                failure=(
                    f"handoff {handoff_id!r} was already superseded by a "
                    "fresh handoff; this relaunch submitted nothing"
                ),
            )
        return await self.rotate(cell_id)

    async def _retire_replacement(
        self, cell_id: str, replacement_session: str, *, reason: str
    ) -> bool:
        """Close the replacement's staged seat through the seat owner's one
        failed-seat retire path. ``True`` when no open lead row for the
        replacement remains afterwards -- read back from the durable
        bindings rather than the retire's own answer, so a replay whose
        seat is already closed still reports it closed. A seat owner
        without ``retire_failed_seat`` (a legacy double) retires nothing."""

        retire = getattr(self._seater, "retire_failed_seat", None)
        if retire is None:
            return True
        await retire(cell_id=cell_id, session_id=replacement_session, reason=reason)
        return not self._bindings.lead_rows_for_session(cell_id, replacement_session)

    def _revoke_replacement_permits_in(
        self,
        connection: sqlite3.Connection,
        handoff_id: str,
        replacement_session: str,
        *,
        reason: str,
    ) -> None:
        permits = HandoffExecutionPermits(self._database, events=self._events)
        for permit in permits.for_handoff(handoff_id):
            if (
                permit.state == "active"
                and str(permit.replacement_session_id) == replacement_session
            ):
                permits.revoke_in(connection, permit.permit_id, reason=reason)

    def _journal_replacement_abandoned(
        self,
        *,
        cell_id: str,
        handoff_id: str,
        replacement_session: str,
        claim_token: str | None,
    ) -> None:
        with self._database.transaction() as connection:
            if self._replacement_was_abandoned_in(
                connection, handoff_id, replacement_session
            ):
                return
            self._events.append(
                connection,
                EventInput(
                    # INFRA-579 correction e677d58a packet 7(a): a literal
                    # here (not the ``_REPLACEMENT_ABANDONED_EVENT`` name)
                    # so the events.md generator's AST scan sees it.
                    event_type="lead_rotation.replacement_abandoned",
                    aggregate_type="handoff",
                    aggregate_id=handoff_id,
                    payload={
                        "cell_id": cell_id,
                        "replacement_session": replacement_session,
                        "claim_token": claim_token,
                    },
                ),
            )

    def _replacement_was_abandoned(
        self, handoff_id: str, replacement_session: str
    ) -> bool:
        return self._replacement_was_abandoned_in(
            self._database, handoff_id, replacement_session
        )

    @staticmethod
    def _replacement_was_abandoned_in(
        connection: sqlite3.Connection | Database,
        handoff_id: str,
        replacement_session: str,
    ) -> bool:
        return (
            connection.execute(
                "SELECT 1 FROM events WHERE event_type = ? AND aggregate_id = ? "
                "AND json_extract(payload_json, '$.replacement_session') = ? "
                "LIMIT 1",
                (_REPLACEMENT_ABANDONED_EVENT, handoff_id, replacement_session),
            ).fetchone()
            is not None
        )

    def _abandoned_replacements(
        self, cell_id: str, *, exclude: str | None = None
    ) -> tuple[str, ...]:
        """The replacement sessions this cell's CURRENT rotation episode
        already abandoned: ``replacement_abandoned`` events after the
        cell's newest terminal closure (a ``complete`` completion or an
        operator abandon)."""

        rows = self._database.execute(
            "SELECT json_extract(payload_json, '$.replacement_session') AS s "
            "FROM events WHERE event_type = ? "
            "AND json_extract(payload_json, '$.cell_id') = ? "
            "AND sequence > COALESCE((SELECT MAX(sequence) FROM events "
            "WHERE json_extract(payload_json, '$.cell_id') = ? AND ("
            "event_type = ? OR (event_type = 'lead_rotation.completed' "
            "AND json_extract(payload_json, '$.outcome') = 'complete'))), 0) "
            "ORDER BY sequence",
            (_REPLACEMENT_ABANDONED_EVENT, cell_id, cell_id, _ABANDONED_EVENT),
        ).fetchall()
        return tuple(
            str(row["s"])
            for row in rows
            if row["s"] is not None and str(row["s"]) != exclude
        )

    def _replacement_window_count(
        self,
        handoff_id: str,
        replacement_session: str,
        *,
        prospective: bool = False,
    ) -> int:
        """How many bounded windows this replacement has timed out before
        it came up, from the journal (a crash re-derives the same answer).

        Every pending marker for (handoff, session) is a candidate -- the
        ``seat_pid`` and ``channel_registration`` waits alike -- except
        ``channel_trust``, which waits on the operator's dialog
        confirmation, not on the seat. A marker COUNTS only when at least
        ``registration_wait_seconds`` of wall-clock time elapsed between
        the window's opening and the marker: the first window opens at
        the ownership event (attempt or takeover) of the claim that
        journaled this replacement's first marker -- the claim that
        staged it and waited, never an older claim from before it was
        staged -- each later one at the previous counted marker. So
        the identity refusals in :meth:`_associate_seat_pid` that return
        without waiting (no matching binding, no launch at the current
        generation) cannot collapse the bound into back-to-back ticks.

        ``prospective`` also counts the marker this owner is about to
        journal (``now``), unless it already journaled one."""

        rows = self._database.execute(
            "SELECT sequence, occurred_at FROM events WHERE event_type = ? "
            "AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.replacement_session') = ? "
            "AND json_extract(payload_json, '$.phase') IS NOT 'channel_trust' "
            "ORDER BY sequence",
            (_PENDING_EVENT, handoff_id, replacement_session),
        ).fetchall()
        stamps = [str(row["occurred_at"]) for row in rows]
        if prospective and not self._pending_since_newest_owner(handoff_id):
            stamps.append(datetime.now(UTC).isoformat())
        # The first window opens at the ownership event of the claim that
        # opened it: the newest one BEFORE this replacement's first marker
        # (or, with no marker yet, the current owner's) -- never the
        # handoff's first-ever claim, which a rotation blocked before it
        # staged this replacement (a failed seat, a yield) left far older.
        first_marker = int(rows[0]["sequence"]) if rows else None
        opened_row = self._database.execute(
            f"SELECT occurred_at FROM events "
            f"WHERE event_type IN ({_OWNERSHIP_PLACEHOLDERS}) "
            "AND aggregate_id = ? AND (? IS NULL OR sequence < ?) "
            "ORDER BY sequence DESC LIMIT 1",
            (*_OWNERSHIP_EVENT_TYPES, handoff_id, first_marker, first_marker),
        ).fetchone()
        opened = None if opened_row is None else str(opened_row["occurred_at"])
        counted = 0
        for stamp in stamps:
            elapsed = (
                None
                if opened is None
                else _seconds_since(opened, _parse_stamp(stamp))
            )
            # An unparsable stamp counts: the bound fails toward stopping.
            if elapsed is None or elapsed >= self._registration_wait_seconds:
                counted += 1
                opened = stamp
        return counted

    def _pending_since_newest_owner(self, handoff_id: str) -> bool:
        """True when the current owner already journaled its one pending
        marker (the dedup :meth:`_journal_pending` applies)."""

        return (
            self._database.execute(
                f"SELECT 1 FROM events "
                f"WHERE event_type = '{_PENDING_EVENT}' AND aggregate_id = ? "
                f"AND sequence > COALESCE((SELECT MAX(sequence) FROM events "
                f"WHERE event_type IN ({_OWNERSHIP_PLACEHOLDERS}) "
                "AND aggregate_id = ?), 0) LIMIT 1",
                (handoff_id, *_OWNERSHIP_EVENT_TYPES, handoff_id),
            ).fetchone()
            is not None
        )

    def _replacements_spent(self, cell_id: str, replacement_session: str) -> bool:
        """True when ``replacement_session`` is this rotation episode's
        LAST allowed replacement (``_MAX_REPLACEMENTS_PER_ATTEMPT``). The
        cap is counted from the journaled ``replacement_abandoned``
        events alone -- never from a registration check -- so no path
        can relaunch past it."""

        return (
            len(self._abandoned_replacements(cell_id, exclude=replacement_session))
            + 1
            >= _MAX_REPLACEMENTS_PER_ATTEMPT
        )

    def _relaunch_stop(
        self, cell_id: str, handoff_id: str, replacement_session: str
    ) -> str | None:
        """The pre-claim ``abandon_required`` stop in
        :meth:`_rotate_at_head` -- the same verdict
        :meth:`_bounded_relaunch` reached under the claim, re-derived
        read-only so every later tick refuses with zero writes (no
        takeover, no renewal, no pending marker, and no claim held for
        ``registration_wait_seconds`` to race ``--abandon``).

        ``"exhausted"``: the rotation's LAST allowed replacement spent its
        bound and still has not registered. ``"registered"``: the
        replacement spent its bound, holds an active channel
        registration, and its pid never matched its surface -- never
        relaunched whatever the replacement count; the caller still lets
        a read-only late pid match through to the claimed completion.
        ``None``: no stop (bound not spent, or an open dialog-confirmation
        receipt, which is never a stop)."""

        if (
            self._replacement_window_count(handoff_id, replacement_session)
            < _MAX_PENDING_PER_REPLACEMENT
            or self._newest_confirmation_receipt(cell_id, replacement_session)
            is not None
        ):
            return None
        if self._registered_now(replacement_session):
            return "registered"
        if self._replacements_spent(cell_id, replacement_session):
            return "exhausted"
        return None

    def _registered_now(self, session_id: str) -> bool:
        return (
            self._database.execute(
                "SELECT 1 FROM channel_registrations "
                "WHERE session_id = ? AND state = 'active' LIMIT 1",
                (session_id,),
            ).fetchone()
            is not None
        )

    def _newest_closer(self, handoff_id: str) -> str | None:
        row = self._database.execute(
            "SELECT event_type FROM events "
            f"WHERE event_type IN {_CLOSING_EVENT_SQL} AND aggregate_id = ? "
            "ORDER BY sequence DESC LIMIT 1",
            (handoff_id,),
        ).fetchone()
        return None if row is None else str(row["event_type"])

    def _abandon_required(
        self,
        cell_id: str,
        handoff_id: str,
        *,
        replacement_session: str,
        profile: str | None,
        registered: bool = False,
    ) -> RotationReport:
        """The ``abandon_required`` refusal, plus its one operator signal:
        the stuck rotation holds the queue head and blocks account
        switches, so the FIRST time it is reached a laneless, non-gating
        ``rotation_abandon_required`` operator decision is raised (keyed
        by handoff, checked in any status inside the insert's own
        transaction). Every replay finds that row and writes nothing.

        ``registered``: the replacement holds an active channel
        registration but its pid never matched its cmux surface; it is
        never relaunched (whatever the replacement count), so the stop
        names that instead of the spent cap."""

        self._raise_abandon_required(
            cell_id,
            handoff_id,
            replacement_session=replacement_session,
            registered=registered,
        )
        return _rotation_refused(
            "abandon_required",
            cell_id=cell_id,
            handoff_id=handoff_id,
            phase="abandon_required",
            replacement_session=replacement_session,
            profile=profile,
            failure=(
                f"{self._stuck_reason(replacement_session, registered=registered)}"
                "; the rotation stopped relaunching. Run "
                f"{self._abandon_command(cell_id, handoff_id)}"
            ),
        )

    @staticmethod
    def _abandon_command(cell_id: str, handoff_id: str) -> str:
        """The handoff-scoped abandon the ``abandon_required`` stop names:
        ``--handoff`` makes a stale copy of the command refuse
        ``no_open_attempt`` instead of abandoning a LATER rotation."""

        return f"rotate-lead --cell {cell_id} --abandon --handoff {handoff_id}"

    @staticmethod
    def _stuck_reason(replacement_session: str, *, registered: bool) -> str:
        if registered:
            return (
                f"replacement session {replacement_session} registered its "
                "channel, but its claude root could not be matched to its "
                f"cmux surface after {_MAX_PENDING_PER_REPLACEMENT} bounded "
                "windows; a registered replacement is never relaunched"
            )
        return (
            f"replacement session {replacement_session} never came up after "
            f"{_MAX_PENDING_PER_REPLACEMENT} bounded windows, and this "
            f"rotation already launched {_MAX_REPLACEMENTS_PER_ATTEMPT} "
            "replacements"
        )

    @staticmethod
    def _abandon_required_key(handoff_id: str) -> str:
        return f"{ROTATION_ABANDON_REQUIRED_CATEGORY}:{handoff_id}"

    def _raise_abandon_required(
        self,
        cell_id: str,
        handoff_id: str,
        *,
        replacement_session: str,
        registered: bool = False,
    ) -> None:
        row = self._cell_row(cell_id)
        if row is None:
            return
        project_key = str(row["project_key"])
        request_key = self._abandon_required_key(handoff_id)
        command = self._abandon_command(cell_id, handoff_id)
        stuck = self._stuck_reason(replacement_session, registered=registered)
        request = DecisionRequest(
            issue_id=f"lead-rotation:{project_key}",
            project_key=project_key,
            cell_id=cell_id,
            session_id=str(row["session_id"] or ""),
            requesting_role="harness",
            question=(
                f"The {project_key} lead rotation on cell {cell_id} "
                f"(handoff {handoff_id}) stopped: {stuck}. Abandon the "
                f"rotation with `{command}`?"
            ),
            authority_reason=(
                "abandoning retires the replacement seat and closes the "
                "rotation for good, so the harness never does it on its own"
            ),
            facts=(
                f"handoff {handoff_id}",
                stuck,
                "the stuck rotation holds the rotation queue head and "
                "blocks account switches for this cell until it is "
                "abandoned or its replacement registers",
                "running the command withdraws this notice itself, and so "
                "does any other end of this handoff's rotation (a late "
                "completion, a relaunch)",
            ),
            options=(
                DecisionOption(
                    label=f"Approve: run `{command}`",
                    tradeoffs=(
                        "releases the queue and the cell on its unchanged "
                        "incumbent; a later rotation starts fresh"
                    ),
                ),
                DecisionOption(
                    label="Reject: leave the rotation waiting",
                    tradeoffs=(
                        "the queue head stays held until the replacement "
                        "registers"
                    ),
                ),
            ),
            recommendation=f"Run `{command}`.",
            delay_impact=(
                "the rotation queue head and account switches for this "
                "cell stay held"
            ),
            paused_scope=f"cell:{cell_id}",
            urgency=URGENCY_HIGH,
            category=ROTATION_ABANDON_REQUIRED_CATEGORY,
            request_key=request_key,
        )
        with self._database.transaction() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM operator_decisions WHERE request_key = ? "
                    "LIMIT 1",
                    (request_key,),
                ).fetchone()
                is not None
            ):
                return
            OperatorDecisions(self._database).raise_request_in(connection, request)

    def _withdraw_abandon_required_in(
        self,
        connection: sqlite3.Connection,
        handoff_id: str,
        *,
        answer: str = "rotation abandoned by rotate-lead --abandon",
    ) -> None:
        """Withdraw ``handoff_id``'s pending ``rotation_abandon_required``
        decision on the caller's transaction -- every terminal close of
        that handoff's rotation calls this, so the notice never outlives
        the rotation it names."""

        pending = connection.execute(
            "SELECT decision_id FROM operator_decisions "
            "WHERE request_key = ? AND status = 'pending'",
            (self._abandon_required_key(handoff_id),),
        ).fetchone()
        if pending is None:
            return
        OperatorDecisions(self._database).withdraw_request_in(
            connection,
            decision_id=str(pending["decision_id"]),
            category=ROTATION_ABANDON_REQUIRED_CATEGORY,
            answer=answer,
        )

    def _cell_row(self, cell_id: str) -> object | None:
        return self._database.execute(
            "SELECT * FROM project_cells WHERE cell_id = ?",
            (cell_id,),
        ).fetchone()

    def _newest_handoff_id(self, cell_id: str) -> str | None:
        row = self._database.execute(
            "SELECT handoff_id FROM handoffs WHERE cell_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (cell_id,),
        ).fetchone()
        return None if row is None else str(row["handoff_id"])

    @staticmethod
    def _blocked(
        cell_id: str,
        handoff_id: str | None,
        *,
        phase: str,
        failure: str,
    ) -> RotationReport:
        return RotationReport(
            ok=False,
            phase=phase,
            cell_id=cell_id,
            handoff_id=handoff_id,
            failure=failure,
        )


def _newest_open_ownership_event(
    connection: sqlite3.Connection, handoff_id: str
) -> sqlite3.Row | None:
    """The newest OPEN ownership event (``lead_rotation.attempt`` or
    ``lead_rotation.takeover``) for ``handoff_id`` -- one not closed by
    a LATER ``lead_rotation.completed`` for the same aggregate -- or
    ``None`` when no attempt is open. The shared, read-only core of
    :meth:`LeadRotation._claim_attempt`'s own newest-ownership read,
    :meth:`LeadRotation._handoff_owner_is_live_in` and
    :func:`live_rotation_owner_in`'s "still owned" mirrors (Sol
    f43f4cad follow-up: factored here rather than copied a third time).
    Never appends or mutates anything."""

    return connection.execute(
        "SELECT sequence, occurred_at, payload_json FROM events "
        f"WHERE event_type IN ({_OWNERSHIP_PLACEHOLDERS}) "
        "AND aggregate_id = ? AND NOT EXISTS ("
        "SELECT 1 FROM events AS closed "
        f"WHERE closed.event_type IN {_CLOSING_EVENT_SQL} "
        "AND closed.aggregate_id = ? "
        "AND closed.sequence > events.sequence) "
        "ORDER BY sequence DESC LIMIT 1",
        (*_OWNERSHIP_EVENT_TYPES, handoff_id, handoff_id),
    ).fetchone()


def _owner_yielded(
    connection: sqlite3.Connection,
    handoff_id: str,
    *,
    owner_sequence: int,
    owner_token: str | None,
) -> bool:
    """True when the current owner already returned control to its
    caller: a ``lead_rotation.pending`` bounded wait or a
    ``lead_rotation.yielded`` seat failure journaled AFTER the owner's
    newest liveness proof (its ownership event or its newest renewal).
    Such an owner is expired at once (Merger correction 9c9f9386 packet
    4): the resumption takes the claim over atomically instead of
    waiting out the liveness bound, while a still-live owner that never
    yielded keeps refusing duplicates. Free function (no ``self``) so
    :func:`live_rotation_owner_in` can share it with
    :meth:`LeadRotation._claim_attempt` and
    :meth:`LeadRotation._handoff_owner_is_live_in`."""

    newest = owner_sequence
    if owner_token is not None:
        rows = connection.execute(
            "SELECT sequence, payload_json FROM events "
            "WHERE event_type = 'lead_rotation.renewed' "
            "AND aggregate_id = ? AND sequence > ? "
            "ORDER BY sequence DESC",
            (handoff_id, owner_sequence),
        ).fetchall()
        for row in rows:
            if _payload_token(row["payload_json"]) == owner_token:
                newest = int(row["sequence"])
                break
    return connection.execute(
        "SELECT 1 FROM events WHERE event_type IN (?, ?) "
        "AND aggregate_id = ? AND sequence > ? LIMIT 1",
        (_PENDING_EVENT, _YIELDED_EVENT, handoff_id, newest),
    ).fetchone() is not None


def _newest_liveness_stamp(
    connection: sqlite3.Connection,
    handoff_id: str,
    *,
    owner_sequence: int,
    owner_token: str | None,
    fallback: str,
) -> str:
    """The current owner's newest renewal timestamp, else its claim's.

    Only renewals appended AFTER the ownership event and carrying the
    owner's exact ``claim_token`` count — a legacy ownership event
    without a token (pre-protocol rows) can never be renewed and
    expires from its own ``occurred_at``. Free function (no ``self``)
    for the same reason as :func:`_owner_yielded`.
    """

    if owner_token is None:
        return fallback
    rows = connection.execute(
        "SELECT occurred_at, payload_json FROM events "
        "WHERE event_type = 'lead_rotation.renewed' "
        "AND aggregate_id = ? AND sequence > ? "
        "ORDER BY sequence DESC",
        (handoff_id, owner_sequence),
    ).fetchall()
    for row in rows:
        if _payload_token(row["payload_json"]) == owner_token:
            return str(row["occurred_at"])
    return fallback


def _owner_is_live(
    connection: sqlite3.Connection,
    handoff_id: str,
    *,
    now: datetime,
    bound: float,
) -> bool:
    """True while ``handoff_id`` has an open rotation attempt whose
    owner has neither yielded control nor aged past ``bound`` seconds
    as of ``now`` -- the exact "still owned" rule
    :meth:`LeadRotation._claim_attempt` uses to refuse a foreign live
    claim. Pure read; never appends or mutates anything. Shared by
    :meth:`LeadRotation._handoff_owner_is_live_in` and
    :func:`live_rotation_owner_in` (Sol f43f4cad follow-up)."""

    owner = _newest_open_ownership_event(connection, handoff_id)
    if owner is None:
        return False
    owner_sequence = int(owner["sequence"])
    owner_token = _payload_token(owner["payload_json"])
    liveness = _newest_liveness_stamp(
        connection,
        handoff_id,
        owner_sequence=owner_sequence,
        owner_token=owner_token,
        fallback=str(owner["occurred_at"]),
    )
    age = _seconds_since(liveness, now)
    if age is not None and age > bound:
        return False
    return not _owner_yielded(
        connection, handoff_id, owner_sequence=owner_sequence, owner_token=owner_token
    )


def live_rotation_owner_in(
    connection: sqlite3.Connection,
    *,
    now: datetime | None = None,
    bound: float | None = None,
) -> str | None:
    """The ``cell_id`` of the rotation that currently OWNS the
    host-wide claim/recovery slot, or ``None`` when no rotation does
    (Sol f43f4cad follow-up).

    A cell merely PARKED in ``rotation_queue`` -- including one durably
    retried at ``waiting_for_capacity`` or ``waiting_for_reseat``,
    whose ``waiting_since`` is stamped and re-stamped forever but is
    never an executability signal -- never appended an ownership event
    in the first place, so it correctly reads here as not owning
    anything. Ownership is proven the SAME way
    :meth:`LeadRotation._claim_attempt` proves it before refusing a
    foreign live claim: a queued cell's bound handoff has an OPEN
    ownership event (``lead_rotation.attempt`` or
    ``lead_rotation.takeover``, not closed by a later
    ``lead_rotation.completed``) whose newest liveness proof (its
    newest matching ``lead_rotation.renewed``, else the ownership event
    itself) is within ``bound`` seconds of ``now``, AND that owner has
    not yielded (no ``lead_rotation.pending``/``lead_rotation.yielded``
    event journaled after that proof).

    ``bound`` defaults to the same margin a default-configured
    ``LeadRotation`` applies
    (``_DEFAULT_REGISTRATION_WAIT_SECONDS + _CLAIM_AGE_MARGIN_SECONDS``,
    60s + 300s); a caller wired to an instance configured with a
    non-default ``registration_wait_seconds`` should pass that
    instance's own ``registration_wait_seconds + 300`` to stay exact.
    ``now`` defaults to ``datetime.now(UTC)``.

    Pure read on ``connection`` -- appends and mutates nothing -- so a
    caller (the failed-launch reseat's own admission transaction)
    composes it into its own transaction on the SAME connection rather
    than opening a second one.
    """

    effective_now = now if now is not None else datetime.now(UTC)
    effective_bound = (
        bound
        if bound is not None
        else _DEFAULT_REGISTRATION_WAIT_SECONDS + _CLAIM_AGE_MARGIN_SECONDS
    )
    rows = connection.execute(
        "SELECT cell_id, handoff_id FROM rotation_queue "
        "WHERE handoff_id IS NOT NULL ORDER BY position ASC"
    ).fetchall()
    for row in rows:
        handoff_id = str(row["handoff_id"])
        if _owner_is_live(
            connection, handoff_id, now=effective_now, bound=effective_bound
        ):
            return str(row["cell_id"])
    return None


def _names_subscription_limit(reason: object) -> bool:
    """True only for the exact ``subscription_limit`` handoff reason or its
    colon-delimited family (``subscription_limit:<kind>``).

    Sol correction (INFRA-180, 56395744 packet 2): a bare prefix match
    also accepted unrelated collisions such as ``subscription_limitary``
    as provider-cap proof for a MUTATING recovery path; every other
    prefix collision now fails closed.
    """

    if not isinstance(reason, str):
        return False
    return reason == "subscription_limit" or reason.startswith("subscription_limit:")


def _payload_object(payload_json: object) -> dict[str, object] | None:
    """One journaled event's payload as a JSON object, or ``None`` on
    malformed JSON or a non-object payload -- the shared fail-closed
    parse both ``_incumbent_provider_capped`` proofs use."""

    try:
        payload = json.loads(str(payload_json))
    except (TypeError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _payload_token(payload_json: object) -> str | None:
    """The ``claim_token`` carried by one journaled event, if any."""

    try:
        payload = json.loads(str(payload_json))
    except (TypeError, ValueError):
        return None
    token = payload.get("claim_token") if isinstance(payload, dict) else None
    return None if token is None else str(token)


def _parse_stamp(stamp: str) -> datetime:
    """One journaled ISO timestamp as an aware datetime (UTC when naive);
    an unparsable stamp reads as ``now`` so it never ages anything."""

    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return datetime.now(UTC)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _seconds_since(stamp: str, now: datetime) -> float | None:
    """Age of one ISO timestamp, or ``None`` when it cannot be parsed
    (the caller fails closed on ``None``)."""

    try:
        occurred = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if occurred.tzinfo is None:
        occurred = occurred.replace(tzinfo=UTC)
    return (now - occurred).total_seconds()
