"""The managed review lane: relaunch and rebind a dead Reviewer seat.

INFRA-396. After INFRA-393 a project's Claude Reviewer is a seat --
``worker_bindings`` on ``reviewer_seats.reviewer_seat_cell_id(project)``,
a ``reviewer_channels`` row bound to it, a merger role package and a
project-pair member -- but nothing ever LAUNCHED it and nothing ever
noticed it died. The seat was a hand-run terminal, and when it stopped,
``merger_session.SeatReviewDriver`` simply recorded ``waiting`` forever:
candidates queued silently until a human ran ``reviewer-seat
register``/``rotate`` by hand.

:class:`ReviewSeatRecovery` is the missing step, shaped like
``cells.DevSeatRecovery`` (per project, per tick, one attempt, never
raises) minus its issue half -- a Reviewer has no issue, no work claim
and no Linear row. Every piece it drives already existed; this module
only sequences them:

0. The MANAGED-LAUNCH PROOF: the seat cell's ACTIVE ``role='lead'``
   ``cmux_surface_bindings`` row must have a ``managed_launches`` row --
   the same durable evidence ``_managed_hooks_disabled``/
   ``newest_launch`` read. A seat without one was started by a human and
   is reported ``seat_unmanaged``, with zero writes and no probe-driven
   action at all. This is the whole opt-in: the daemon never adopts, and
   ``start-lane --project P --lane review`` (``adopt=True``) is the one
   command that does, one project at a time.
1. ``managed_claude_worker_alive(session_id)`` -- the same tri-state
   ``ps``-level probe the dead-lead sweep retires on. ``True`` or
   ``None`` leaves the seat completely alone (an unknown always fails
   closed toward "alive"); only a definitive ``False`` proceeds. This
   predicate was never a precondition of a hand registration, which is
   exactly why step 0 gates it.
2. ``ProfilePool.acquire(project, 'review', exclude_aliases=
   builder_profile_aliases(...))`` -- the lane-keyed lease the pool has
   always supported, with INFRA-396's one new keyword-only argument so a
   project's Reviewer is never OFFERED its Builder's account (which
   ``ReviewerSeatRegistry.register`` would then refuse, every tick,
   forever). No eligible alias is a WAIT, not a refusal: zero writes and
   the next tick tries again. ``refuse_builder_account`` -- a pure read
   -- re-proves the separation before anything is written or launched.
3. ``CmuxLeadSeater.ensure(lane_role='review', issue_id=None,
   launch_package=<merger package>)`` -- the managed-launch path, in the
   LANE'S own checkout. INFRA-495: the launch consumes the configured
   merger role package, materialized (content-addressed
   ``packages/<hash>/instructions.md``) BEFORE the lease, and handed to
   the seater explicitly -- the same snapshot step 4 binds to the new
   channel generation. It retires
   the dead seat's workspace itself and writes the ``managed_launches``
   row step 0 reads next time.
4. Then ONE transaction: ``ReviewerSeatRegistry.register_in(...,
   expected_generation=<old>)`` (the re-register compare-and-swap),
   ``SeatReviewerChannels.rotate_seat_in`` (or ``bind_seat_in`` for a
   project with no channel yet) and
   ``ProjectTeamService.replace_reviewer_member`` -- exactly what
   ``reviewer-seat rotate`` commits. The rotation bumps the channel
   generation by one and returns every unreviewed wake to ``pending``,
   so ``SeatReviewDriver`` redelivers to the new seat on its next tick
   with no further help.

The registration is deliberately BELOW the launch: a launch that raises
leaves the seat row, its generation, the bindings and the event total
untouched, so a not-logged-in profile or a folder-trust prompt costs one
attempt per tick and nothing durable.

**No ``project_cells`` row, ever.** ``reviewer_seats``' module docstring
enumerates what a cell row would switch on: ``lead_intake.next_offer``
would offer the Builder's corrections to the Reviewer,
``execution_occupancy.active_workers`` would charge it a Builder slot,
and the response watchdog's ``_seat_snapshot_on`` would enroll it in
``AccountSwitch``. The last is forbidden outright (INFRA-406: no
automatic account switch). A usage-limited Reviewer is therefore a
dead-or-idle seat relaunched on the SAME alias; if that alias is capped
the pool finds nothing eligible and this waits.

**Bounded**: at most one attempt per project per tick, no inner retry
loop, and every per-project failure is suppressed so one project never
blocks another. A launch that keeps failing writes NOTHING durable and
reports itself once per project per process
(:data:`SEAT_RELAUNCH_FAILED_EVENT`) -- that, not an attempt counter, is
the bound. No durable counter is invented, because it would be a new
fail-closed state needing its own clearing command. (This is NOT
``DevSeatRecovery``'s bound, whatever earlier notes said:
``DevSeatRecovery`` brakes on ``ProjectCellService.dispatch``'s durable
``failed`` cell and its ``failed_launch_recovery_pending`` refusal, and
this lane has no equivalent.)

**What is deliberately NOT here**: no account rotation (INFRA-406), no
reviewer pool (one seat per project, the existing
``reviewer_seat_cell_id`` identity), no in-flight review hand-off of
its own (``rotate_seat_in``'s existing requeue of the ``delivered``/
``claimed``/dispatched-``pending`` wakes, plus the
``admitted_unsettled_event_ids`` report, is the whole story here),
and no watchdog coverage: a seat that is ALIVE but wedged is not this
module's business and stays an operator observation. INFRA-398's Ponytail
gate is not here either, and deliberately so: it binds one level down, in
``cmux_surfaces._managed_launch_env`` -- the single function that composes
a managed launch environment, and therefore the one place the lane role
becomes ``HARNESS_LANE_ROLE`` in the launched seat's environment (the hook
itself is installed into every profile's ``settings.json`` by
``hook_install``, and decides at run time from that variable). So this
module's launch step carries the gate without naming it.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol, cast

from hermes_orchestrator.account_switch import open_switch_for_cell
from hermes_orchestrator.agent_seat_port import SeatRef
from hermes_orchestrator.cells import REVIEW_LANE
from hermes_orchestrator.cmux_surfaces import (
    classic_resume_command,
    managed_claude_worker_alive,
)
from hermes_orchestrator.command_names import render
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.launch_packages import LaunchPackage
from hermes_orchestrator.profiles import ProfilePool
from hermes_orchestrator.project_pauses import read_pause
from hermes_orchestrator.project_teams import ProjectTeamService
from hermes_orchestrator.provider_sessions import ProviderSessionReceipts
from hermes_orchestrator.reviewer_channel_store import (
    ReviewerChannel,
    SeatReviewerChannels,
    seat_matches_channel,
)
from hermes_orchestrator.reviewer_seats import (
    ReviewerSeatRefused,
    ReviewerSeatRegistry,
    builder_profile_aliases,
    cure_seat_coordinator_actions_in,
    refuse_builder_account,
    refuse_missing_review_gate,
    reviewer_seat_cell_id,
)
from hermes_orchestrator.role_packages import RolePackageSnapshot, RolePackageStore
from hermes_orchestrator.unmanaged_resume import (
    record_unmanaged_resume,
    unmanaged_resume,
)

__all__ = [
    "REVIEW_LANE",
    "SEAT_RELAUNCHED_EVENT",
    "SEAT_RELAUNCH_FAILED_EVENT",
    "ReviewSeatLauncher",
    "ReviewSeatOutcome",
    "ReviewSeatRecovery",
]

#: The one journal event a relaunch (or a completed interrupted
#: rotation) writes. Ids, generations and an alias NAME only -- never a
#: token, an email, or anything read out of a config directory.
SEAT_RELAUNCHED_EVENT = "review_seat.relaunched"

#: The one journal event a FAILED managed launch writes, at most once
#: per project per DISTINCT CAUSE per process
#: (:attr:`ReviewSeatRecovery._reported_failures`) -- never one per
#: tick. Ids, an alias NAME and a truncated exception text only.
SEAT_RELAUNCH_FAILED_EVENT = "review_seat.relaunch_failed"

#: The reviewer role, as ``reviewer-seat bind|rotate`` names it.
_MERGER_ROLE = "merger"

#: Every status :meth:`ReviewSeatRecovery.recover` can report. None is
#: a durable fail-closed state, so none needs a clearing command of its
#: own (see ``docs/infra-396-candidate-notes.md``). Only ``relaunched``
#: and ``rotated`` write a seat, channel or registration row;
#: ``relaunch_failed`` writes none of those but does leave the review
#: lease it took before the launch (INFRA-396 critique D-4).
STATUSES = (
    # Nothing to recover.
    "project_paused",  # an operator hold or the daemon's missing-path pause
    "channel_unbound",  # no reviewer channel and no seat registration
    "channel_not_seat_routed",  # a Codex (or other non-seat) thread
    "channel_not_ready",  # an operator-owned channel state
    "seat_alive",  # the bound seat's session is up
    "seat_probe_unknown",  # the probe could not answer; treated as alive
    "seat_unmanaged",  # a seat this mechanism never launched: opt-in only
    # Recovered.
    "rotated",  # a live seat the channel had not caught up with
    "relaunched",  # a dead seat relaunched and rebound
    # Waiting (retried next tick, zero writes).
    "profile_unavailable",
    "review_gate_missing",  # the leased profile is ungated; detail repairs it
    # INFRA-428 slice B: a foreign directory sits where the lane's own
    # checkout belongs. Zero writes -- it is decided before the lease,
    # the launch and every write -- and the detail names the directory
    # to move, which is the whole clearing step.
    "lane_checkout_refused",
    # INFRA-495: the configured merger role package cannot be
    # materialized for launch (no prompt file, an unreadable prompt, an
    # invalid model, an unsupported runtime adapter, a tampered file).
    # Zero writes -- decided before the lease, the launch and every row
    # -- and the detail carries the typed ``LaunchPackageError`` reason.
    # Cleared by fixing the merger role's configuration, then re-running
    # ``start-lane --project P --lane review``.
    "launch_package_refused",
    "relaunch_failed",  # the managed launch raised; the lease is held
    # INFRA-537: the seat has an unfinished account switch, which froze
    # its worker binding. Zero writes, nothing launched; retried every
    # tick and cleared by the switch's own ``account-switch resume`` or
    # ``abandon`` (named in the detail).
    "account_switch_in_progress",
)

#: The content hash a managed launch's pane command carries in its
#: materialized instructions path (``cmux_surfaces._INSTRUCTIONS_PATH_
#: PATTERN``'s package shape). Read back from the durable
#: ``managed_launches.command`` so the package a pane was LAUNCHED under
#: is checkable after a crash (INFRA-495).
_LAUNCHED_PACKAGE = re.compile(r"/packages/([0-9a-f]{64})/instructions\.md(?:\s|$)")


@dataclass(frozen=True, slots=True)
class ReviewLaunch:
    """INFRA-495: the merger package one Reviewer launch runs under.

    ``snapshot`` is the exact role-package snapshot; the registration
    transaction stores it and binds the new channel generation to its
    ``content_hash`` (the INFRA-302 frozen-package bind), never to a
    fresh re-resolution of the configuration. ``package`` is its
    materialized launch form handed to ``CmuxLeadSeater.ensure``;
    ``None`` only when an already-running orphan is being adopted with
    the snapshot it was launched under (nothing is launched then).
    """

    snapshot: RolePackageSnapshot
    package: LaunchPackage | None

    @property
    def content_hash(self) -> str:
        return self.snapshot.content_hash


#: Every status :meth:`ReviewSeatRecovery.release_lease` can report.
#: ``lease_held_by_live_seat`` is the one refusal (INFRA-396 critique
#: D-2) and is zero-write; its clearing command is in its own detail.
RELEASE_STATUSES = (
    "lease_released",
    "lease_absent",
    "lease_held_by_live_seat",
    # INFRA-537: the lease is part of an open account switch's frozen
    # linkage; deleting it would strand the switch (resume and abandon
    # both re-prove the lease). Zero writes; close the switch first.
    "account_switch_in_progress",
)


def managed_seat_session(executor: Any, cell_id: str) -> str | None:
    """The session of the seat cell's ACTIVE lead cmux binding, when
    that binding has a durable ``managed_launches`` row -- i.e. the
    session THIS mechanism (or ``start-lane --lane review``) last
    launched. ``None`` for a hand-launched Reviewer, which has no
    cmux binding at all.

    INFRA-396 critique C-1: this is the whole opt-in. The proof is
    the same durable row ``_managed_hooks_disabled``/
    ``newest_launch`` read, joined the same way
    ``CmuxLeadSeater._launch`` already joins it for a staged
    replacement's ownership check (its own ``SELECT 1 FROM
    managed_launches m JOIN cmux_surface_bindings b`` on cell,
    session and generation) -- never the live argv, never the
    ``ps`` probe. A pure read, shared with ``roles status``
    (``role_reconcile``), so ``executor`` is a
    :class:`~hermes_orchestrator.db.Database` or anything else with
    ``execute``.
    """

    row = executor.execute(
        "SELECT b.session_id FROM cmux_surface_bindings b "
        "JOIN managed_launches m ON m.cell_id = b.cell_id "
        "AND m.session_id = b.session_id AND m.generation = b.generation "
        "WHERE b.cell_id = ? AND b.role = 'lead' AND b.state = 'active' "
        "AND b.session_id IS NOT NULL LIMIT 1",
        (cell_id,),
    ).fetchone()
    return None if row is None else str(row["session_id"])


@dataclass(frozen=True, slots=True)
class ReviewSeatOutcome:
    """One project's outcome for one tick. ``status`` is one of
    :data:`STATUSES`; ``detail`` is operator text carrying ids,
    generations and alias names only."""

    project_key: str
    status: str
    detail: str | None = None
    session_id: str | None = None
    profile_alias: str | None = None
    #: The reviewer CHANNEL generation after this outcome, when it moved.
    channel_generation: int | None = None
    #: INFRA-396 (I-3): the ``admitted`` wakes a rotation deliberately
    #: leaves to settlement -- the exact report ``reviewer-seat
    #: bind|rotate`` prints, carried out of the automatic path too so an
    #: in-flight settlement is never invisible. INFRA-397: ``admitted``
    #: means a settlement is already running behind a submitted verdict,
    #: not that the Reviewer is reading. Reads only.
    admitted_unsettled_event_ids: tuple[str, ...] = ()

    @property
    def recovered(self) -> bool:
        return self.status in ("relaunched", "rotated")


class ReviewSeatLauncher(Protocol):
    """The exact ``CmuxLeadSeater.ensure`` surface the review lane uses
    -- ``issue_id`` and ``lane_role`` are already parameters of it, so
    nothing in the seater changes for this lane."""

    async def ensure(
        self,
        *,
        project_key: str,
        cell_id: str,
        session_id: str,
        profile_alias: str,
        issue_id: str | None = None,
        classic_command: str | None = None,
        lane_role: str = ...,
        launch_package: LaunchPackage | None = None,
    ) -> Any: ...


@dataclass(frozen=True, slots=True)
class _ActiveSeat:
    generation: int
    session_id: str
    profile_alias: str


class ReviewSeatRecovery:
    """Keep every seat-routed project's Reviewer seat alive.

    **Entry points.** ``cli``'s daemon maintenance tick (:meth:`tick`)
    and ``start-lane --project P --lane review`` (:meth:`recover`) --
    literally the same function, so an operator's first provisioning and
    the daemon's recovery can never diverge.

    **State change.** Nothing at all unless the project's reviewer seat
    is definitively down (or its channel has not caught up with a live
    seat). A relaunch writes, in order: the durable ``profile_leases``
    row for the ``review`` lane; the ``worker_bindings`` swap and
    ``reviewer_seat.registered`` event (``ReviewerSeatRegistry``); the
    cmux workspace, binding and ``managed_launches`` row
    (``CmuxLeadSeater``); and then, in ONE transaction, the channel
    rotation with its requeued wakes, the merger package binding, the
    project pair's reviewer member, any cured Merger coordinator
    actions, and one :data:`SEAT_RELAUNCHED_EVENT`.

    **Replay.** Every step is idempotent on its own durable identity, so
    a crash anywhere converges on the next tick with exactly one
    Reviewer: a registered-but-unrotated seat is observed ALIVE and only
    its channel is moved (``rotated``); an already-rotated channel that
    matches the active seat is ``seat_alive`` and writes nothing.

    **Refusal.** None that an operator must clear. A refusal raised by
    any collaborator is suppressed per project by :meth:`tick` and
    retried on the next one; :meth:`recover` (the CLI path) lets it
    surface so the operator sees the typed reason.
    """

    def __init__(
        self,
        *,
        database: Database,
        events: EventStore,
        channels: SeatReviewerChannels,
        teams: ProjectTeamService,
        seats: ReviewerSeatRegistry,
        profiles: ProfilePool,
        launcher: ReviewSeatLauncher,
        merger_runtime: Callable[[str], str],
        project_keys: Sequence[str] = (),
        launch_package: Callable[[str], ReviewLaunch] | None = None,
        package_store: RolePackageStore | None = None,
        provider_sessions: ProviderSessionReceipts | None = None,
        ensure_checkout: Callable[[str], object] | None = None,
        worker_alive: Callable[[str], bool | None] | None = None,
        now: Callable[[], datetime] | None = None,
        ids: Callable[[], str] | None = None,
        argv_of: Callable[[str], Sequence[str]] | None = None,
        pid_of: Callable[[str], int | None] | None = None,
    ) -> None:
        self._database = database
        # INFRA-534: the live argv and pid readers the unmanaged-resume
        # detector uses (``None`` = the real process table).
        self._argv_of = argv_of
        self._pid_of = pid_of
        self._events = events
        self._channels = channels
        self._teams = teams
        self._seats = seats
        self._profiles = profiles
        self._launcher = launcher
        self._merger_runtime = merger_runtime
        self._project_keys = tuple(project_keys)
        # INFRA-495: the materialized merger role package a FRESH
        # Reviewer launches under -- the same configured snapshot the
        # registration transaction then binds to the new reviewer
        # channel generation (``SeatReviewerChannels._prove_package_in``
        # resolves it through the same ``SeatPackageBinder``). Handed to
        # ``CmuxLeadSeater.ensure`` explicitly, because a Reviewer's
        # package is keyed by its CHANNEL generation and the seater's
        # own lookup keys by the seat cell's WORKER generation: that
        # mismatch is what refused both live projects (see
        # ``docs/infra-495-candidate-notes.md``). ``None`` keeps the
        # pre-INFRA-495 behaviour for every construction that has no
        # package store to resolve against (the unit doubles).
        self._launch_package = launch_package
        # INFRA-495: where the launched snapshot is stored (in the
        # registration transaction) and read back when an orphan is
        # adopted; required whenever ``launch_package`` is.
        if launch_package is not None and package_store is None:
            raise ValueError("a review launch package needs its package store")
        self._package_store = package_store
        # INFRA-495: the staged-aggregate provider-session receipt the
        # seater files for a launch that has no worker generation yet is
        # carried onto the registered generation in the install
        # transaction (``reattribute_staged_in``), exactly as a staged
        # visible takeover's is at its transfer.
        self._provider_sessions = provider_sessions
        # INFRA-428 slice B: validate-or-provision this project's review
        # lane checkout, called once per relaunch from :meth:`_relaunch`.
        # HERE rather than in the two compositions because this class is
        # the ONE thing both entry points share -- ``start-lane --lane
        # review`` and the daemon's maintenance tick are literally the
        # same method, so a checkout the CLI provisions and one the
        # daemon relaunches into can never be two different directories.
        # Optional so every existing construction (and every test) keeps
        # working unchanged; ``None`` means the caller has no repository
        # to provision against, exactly like an absent collaborator
        # anywhere else on this path.
        self._ensure_checkout = ensure_checkout
        # Resolved HERE, not as a default argument, so the module
        # attribute a test (or a future composition) replaces is the one
        # this instance probes with.
        self._worker_alive = (
            managed_claude_worker_alive if worker_alive is None else worker_alive
        )
        self._now = now or (lambda: datetime.now(UTC))
        self._ids = ids or (lambda: str(uuid.uuid4()))
        # INFRA-396 (C-2): project -> the signature of the managed
        # launch failure this process has already written its one
        # :data:`SEAT_RELAUNCH_FAILED_EVENT` for. In memory only -- it
        # is a report de-duplicator, never a durable brake, so it needs
        # no clearing command: a restart reports once more, and a
        # successful relaunch clears it.
        # INFRA-396 (D-3): keyed on the CAUSE, not just the project. A
        # daemon runs for days: "not logged in" is fixed, and a week
        # later cmux goes down in the same process. Latching on the
        # project alone left that second cause with zero journal
        # records. The bound is unchanged -- one event per distinct
        # cause per project per process.
        self._reported_failures: dict[str, str] = {}

    async def tick(
        self, project_keys: Sequence[str] | None = None
    ) -> tuple[ReviewSeatOutcome, ...]:
        """Recover at most one review lane per project, per tick.

        Fails closed per project exactly like ``DevSeatRecovery.tick``:
        an exception recovering one project never blocks the others and
        never breaks the maintenance tick.
        """

        outcomes: list[ReviewSeatOutcome] = []
        for project_key in self._project_keys if project_keys is None else project_keys:
            with suppress(Exception):
                outcomes.append(await self.recover(project_key))
        return tuple(outcomes)

    async def recover(
        self, project_key: str, *, adopt: bool = False
    ) -> ReviewSeatOutcome:
        """One project, one attempt.

        ``adopt`` is the whole opt-in (INFRA-396 critique C-1). The
        daemon tick calls this with ``adopt=False``, so it only ever
        acts on a seat THIS mechanism launched -- proven by the durable
        ``managed_launches`` row of the seat cell's active lead cmux
        binding (:meth:`_managed_session`). Every other Reviewer --
        every hand-launched one -- is reported ``seat_unmanaged`` and
        left completely alone, so the first tick after this merges is a
        strict no-op everywhere.

        ``start-lane --project P --lane review`` passes ``adopt=True``:
        the operator's explicit, per-project request to put that
        project's Reviewer under management. It still never launches
        over a live session -- a bound seat the probe proves alive is
        reported and left alone -- so the documented adoption procedure
        is "stop the hand-launched Reviewer first, then run the
        command".
        """

        # INFRA-591: a paused project (an operator hold, or the daemon's
        # own missing-path pause) is never probed or relaunched -- the
        # same durable ``project_pauses`` row every other pause surface
        # reads (``read_pause``) -- so a project whose repo_path is gone
        # stops retrying a ``git worktree list`` and a launch every tick
        # instead of failing it over and over until the path returns.
        # Zero writes; the daemon tick retries every tick and the
        # operator's own ``start-lane --lane review`` sees the same
        # typed reason.
        if read_pause(self._database, project_key) is not None:
            return ReviewSeatOutcome(
                project_key, "project_paused", "project is paused"
            )
        cell_id = reviewer_seat_cell_id(project_key)
        channel = self._channels.read_channel(project_key)
        if channel is not None:
            if channel.thread_id != cell_id:
                # A Codex (or any other non-seat) reviewer thread. This
                # lane never touches it -- runtime flips are INFRA-397.
                return ReviewSeatOutcome(
                    project_key,
                    "channel_not_seat_routed",
                    f"reviewer channel names {channel.thread_id!r}, not the "
                    f"seat {cell_id!r}",
                )
            if channel.state != "ready":
                # ``replacing``/``uncertain`` is an operator-owned
                # recovery with its own commands; never raced here.
                return ReviewSeatOutcome(
                    project_key,
                    "channel_not_ready",
                    f"reviewer channel is {channel.state!r}",
                )
        active = self._active_seat(cell_id)
        pending: str | None = None
        if active is not None:
            managed_session = self._managed_session(cell_id)
            managed = managed_session == active.session_id
            # A managed launch that was NEVER registered at all: THIS
            # mechanism's own crash window between ``ensure`` and the
            # install transaction. Its workspace is reused below rather
            # than a third one being created. A managed session that
            # once held a worker binding is not this -- it is a seat an
            # operator has since re-registered past, which is a
            # hand-run Reviewer like any other.
            orphan = (
                managed_session
                if not managed
                and managed_session is not None
                and not self._ever_registered(cell_id, managed_session)
                else None
            )
            # INFRA-396 critique D-5: an orphan's session is only
            # REUSED while it is still running. ``ensure`` adopts a
            # pending session's pane without probing it, so an orphan
            # that also died was registered as a corpse and the channel
            # rotated onto it (+1 generation, every unreviewed wake
            # requeued), converging only on the tick after. The same
            # tri-state probe used everywhere else, on a definitive
            # ``False`` only: the tick goes straight to a fresh
            # relaunch. ``orphan`` itself still answers the opt-in gate
            # below -- a dead orphan is this lane's own launch either
            # way, never someone else's Reviewer.
            pending = (
                orphan
                if orphan is not None and self._worker_alive(orphan) is not False
                else None
            )
            alive = self._worker_alive(active.session_id)
            if alive is not False:
                # INFRA-534: a live seat whose exact (cell, session) was
                # launched by Harness WITH ``--mcp-config`` but now runs
                # a plain resume without it (a cmux restore) has no
                # channel and never gets one back on its own. The
                # managed launch row is the opt-in proof, so this holds
                # even when its cmux binding was since marked lost. It
                # is relaunched exactly like a dead seat; the new
                # session carries the channel, so the next tick sees
                # ``seat_alive``. ``pending`` reuses this lane's own
                # launched-but-unregistered session after a crash.
                resumed = unmanaged_resume(
                    self._database,
                    cell_id=cell_id,
                    session_id=active.session_id,
                    argv_of=self._argv_of,
                    pid_of=self._pid_of,
                )
                if resumed is not None:
                    record_unmanaged_resume(
                        self._database,
                        resumed,
                        project_key=project_key,
                        role="reviewer",
                        action=render(
                            "start-lane", "--project", project_key, "--lane",
                            REVIEW_LANE,
                        ),
                        now=self._now,
                    )
                    return await self._relaunch(
                        project_key, cell_id, channel, active, pending
                    )
                # True, or an unknown that must fail closed toward
                # "alive" (``managed_claude_worker_alive``): never
                # relaunch over a seat that may still be running.
                if channel is not None and self._channel_names(channel, active):
                    return ReviewSeatOutcome(
                        project_key,
                        "seat_alive" if alive else "seat_probe_unknown",
                        session_id=active.session_id,
                        profile_alias=active.profile_alias,
                        channel_generation=channel.generation,
                    )
                if not managed and orphan is None:
                    # INFRA-396 critique I-2: a LIVE seat the channel
                    # does not name, that this mechanism never
                    # launched. The convergence branch below exists
                    # only for the crash window of this mechanism's own
                    # install; applying it here would rotate the
                    # channel away from -- and requeue the wake of -- a
                    # perfectly healthy hand-bound Reviewer that never
                    # died. ``reviewer-seat rotate`` is the operator
                    # command that moves a channel onto a live seat.
                    return self._unmanaged(project_key, cell_id, active)
                # The seat is live but the channel does not name it: an
                # earlier recovery was interrupted between the
                # registration and the channel move. Finish exactly
                # that step -- launching a second Reviewer here is what
                # would leave the project with two.
                installed, admitted = self._install(project_key, channel, active)
                return ReviewSeatOutcome(
                    project_key,
                    "rotated",
                    f"channel moved onto the live seat at worker generation "
                    f"{active.generation}",
                    session_id=active.session_id,
                    profile_alias=active.profile_alias,
                    channel_generation=installed.generation,
                    admitted_unsettled_event_ids=admitted,
                )
            if not managed and orphan is None and not adopt:
                return self._unmanaged(project_key, cell_id, active)
        elif channel is None:
            # No channel and no registration: there is nothing to
            # recover and no identity to launch against. The first bind
            # is still ``reviewer-seat register``/``bind``.
            return ReviewSeatOutcome(
                project_key,
                "channel_unbound",
                f"no reviewer channel and no seat registration for {cell_id!r}",
            )
        return await self._relaunch(project_key, cell_id, channel, active, pending)

    async def replace(
        self, project_key: str, *, session_id: str | None, generation: int
    ) -> ReviewSeatOutcome | None:
        """INFRA-515: replace the LIVE Reviewer of ``project_key`` -- the
        exact channel ``generation`` and seat ``session_id`` a profile
        rollout row targets -- through :meth:`_relaunch`, the same
        launch-then-install path (and ``replace_reviewer_member`` in its
        install transaction) INFRA-534 uses to relaunch a live seat.

        ``None``, with zero writes, when that exact generation no longer
        holds the seat (the caller re-observes). Otherwise the same
        vocabulary :meth:`recover` reports: a channel that is not
        seat-routed or not ready, or a seat this lane never launched
        (``seat_unmanaged``, whose detail names the command that puts it
        under management), is refused with zero writes; every other
        status is :meth:`_relaunch`'s own."""

        cell_id = reviewer_seat_cell_id(project_key)
        channel = self._channels.read_channel(project_key)
        if channel is None or channel.generation != generation:
            return None
        if channel.thread_id != cell_id:
            return ReviewSeatOutcome(
                project_key,
                "channel_not_seat_routed",
                f"reviewer channel names {channel.thread_id!r}, not the "
                f"seat {cell_id!r}",
            )
        if channel.state != "ready":
            return ReviewSeatOutcome(
                project_key,
                "channel_not_ready",
                f"reviewer channel is {channel.state!r}",
            )
        active = self._active_seat(cell_id)
        if active is None or active.session_id != session_id:
            return None
        # The same opt-in proof :meth:`recover` applies: the active seat
        # is this lane's own managed launch, or this lane's own
        # launched-but-unregistered orphan exists (a crash between a
        # previous replacement's ``ensure`` and its install), whose
        # session is reused while it still runs.
        managed_session = self._managed_session(cell_id)
        orphan = (
            managed_session
            if managed_session is not None
            and managed_session != active.session_id
            and not self._ever_registered(cell_id, managed_session)
            else None
        )
        if managed_session != active.session_id and orphan is None:
            return self._unmanaged(project_key, cell_id, active)
        pending = (
            orphan
            if orphan is not None and self._worker_alive(orphan) is not False
            else None
        )
        return await self._relaunch(project_key, cell_id, channel, active, pending)

    async def switch_in(
        self,
        project_key: str,
        *,
        expected_thread_id: str,
        expected_generation: int,
    ) -> ReviewSeatOutcome | None:
        """INFRA-579 S10: switch the review lane onto a managed Claude
        seat from the EXACT channel identity a role-drift reconcile
        episode drained -- ``(expected_thread_id, expected_generation)``.

        ``None``, with zero writes, when the channel no longer holds
        that identity (the reconciler re-observes the lane next tick). A
        seat-routed channel is :meth:`replace` (the same managed-seat
        opt-in proof); one whose seat cell has no active registration is
        ``seat_unregistered`` with zero writes, naming ``start-lane
        --lane review`` (the lane's own recovery), never ``None``. A
        non-seat (Codex) channel is launched through :meth:`_relaunch`,
        whose install transaction rotates the channel off the Codex
        thread (``rotate_seat_in`` accepts any current thread under the
        exact thread/generation compare-and-set), binds the launched
        package and replaces the pair's reviewer member -- the same
        launch-then-install path every relaunch uses. A seat cell
        registration that is still active refuses unless it is this
        lane's own managed launch and proven dead: a live or hand-bound
        seat off the channel is never relaunched over. This lane's own
        launched-but-unregistered orphan is reused while it still runs,
        exactly as :meth:`replace` reuses it."""

        cell_id = reviewer_seat_cell_id(project_key)
        channel = self._channels.read_channel(project_key)
        if (
            channel is None
            or channel.thread_id != expected_thread_id
            or channel.generation != expected_generation
        ):
            return None
        if channel.state != "ready":
            return ReviewSeatOutcome(
                project_key,
                "channel_not_ready",
                f"reviewer channel is {channel.state!r}",
            )
        active = self._active_seat(cell_id)
        if channel.thread_id == cell_id:
            if active is None:
                # ``replace`` answers ``None`` here ("the seat moved"),
                # which is not true: the channel still names the seat
                # cell, whose registration is gone. That is the lane's
                # ordinary recovery case, not a switch.
                return ReviewSeatOutcome(
                    project_key,
                    "seat_unregistered",
                    f"reviewer channel names the seat {cell_id!r} at "
                    f"generation {channel.generation}, but no session is "
                    "registered on it; nothing was launched or written. "
                    "Recover it with `hermes-orchestrator start-lane "
                    f"--project {project_key} --lane review` (the daemon's "
                    "review-lane recovery does the same); the recovered seat "
                    "moves the channel and the reconcile start completes",
                )
            return await self.replace(
                project_key,
                session_id=None if active is None else active.session_id,
                generation=expected_generation,
            )
        managed_session = self._managed_session(cell_id)
        if active is not None:
            if managed_session != active.session_id:
                return self._unmanaged(project_key, cell_id, active)
            if self._worker_alive(active.session_id) is not False:
                return ReviewSeatOutcome(
                    project_key,
                    "seat_live_off_channel",
                    f"seat {cell_id!r} session {active.session_id!r} is still "
                    f"registered and not proven stopped while the channel "
                    f"names {channel.thread_id!r}; stop that Reviewer (or run "
                    f"`hermes-orchestrator reviewer-seat rotate` to move the "
                    f"channel onto it by hand), then the daemon retries",
                    session_id=active.session_id,
                    profile_alias=active.profile_alias,
                )
        orphan = (
            managed_session
            if managed_session is not None
            and (active is None or managed_session != active.session_id)
            and not self._ever_registered(cell_id, managed_session)
            else None
        )
        pending = (
            orphan
            if orphan is not None and self._worker_alive(orphan) is not False
            else None
        )
        return await self._relaunch(project_key, cell_id, channel, active, pending)

    def _unmanaged(
        self, project_key: str, cell_id: str, active: _ActiveSeat
    ) -> ReviewSeatOutcome:
        """The zero-write opt-in outcome: a Reviewer seat this
        mechanism never launched. Nothing is probed further, nothing is
        written, no lease is taken -- and the detail names both
        clearing commands."""

        return ReviewSeatOutcome(
            project_key,
            "seat_unmanaged",
            f"seat {cell_id!r} session {active.session_id!r} has no managed "
            f"launch record, so it was not started by this lane; stop that "
            f"Reviewer and run `hermes-orchestrator start-lane --project "
            f"{project_key} --lane review` to put it under management (or "
            f"`hermes-orchestrator reviewer-seat rotate` to move the channel "
            f"onto it by hand)",
            session_id=active.session_id,
            profile_alias=active.profile_alias,
        )

    # -- steps -----------------------------------------------------------

    async def _relaunch(
        self,
        project_key: str,
        cell_id: str,
        channel: ReviewerChannel | None,
        active: _ActiveSeat | None,
        pending: str | None = None,
    ) -> ReviewSeatOutcome:
        """Launch FIRST, register only once the launch succeeded.

        INFRA-396 critique C-2. The order is: validate-or-provision the
        lane's own checkout (INFRA-428 slice B) -> acquire the lane
        lease -> pre-prove the Builder-account separation and the leased
        profile's review gate with the pure reads
        ``refuse_builder_account`` and
        ``refuse_missing_review_gate`` -> ``CmuxLeadSeater.ensure`` ->
        ONE transaction that registers the seat, moves the channel onto
        it, replaces the pair's reviewer member and journals the event.

        A launch that raises therefore leaves the seat row, its
        generation, the bindings and the event total UNCHANGED: a
        profile that is not logged in, an unaccepted folder-trust
        prompt or a cmux outage costs exactly one attempt per tick and
        no durable writes at all (the ONE
        :data:`SEAT_RELAUNCH_FAILED_EVENT` is written at most once per
        project per process). The candidate's earlier claim that this
        was "byte-for-byte ``DevSeatRecovery``'s bound" was wrong --
        ``DevSeatRecovery`` brakes on ``ProjectCellService.dispatch``'s
        durable ``failed`` cell and its ``failed_launch_recovery_
        pending`` refusal, which this lane has no equivalent of. Writing
        nothing on failure is the bound instead, and it needs no
        clearing command.

        ``pending`` is a managed workspace this lane launched but never
        got to register (a crash between ``ensure`` and the transaction
        below). Its session is REUSED -- ``ensure`` finds its own active
        lead binding and adopts the pane -- so the crash converges on
        exactly one Reviewer instead of creating a third workspace.
        """

        switch_wait = self._account_switch_wait(project_key, cell_id)
        if switch_wait is not None:
            return switch_wait
        if self._ensure_checkout is not None:
            # BEFORE the lease, the launch and every write: a foreign
            # directory sitting where the Reviewer's checkout belongs is
            # a zero-write, reported refusal whose detail names the
            # directory to move (``cells.ensure_lane_checkout``). Unset
            # ``worktree_root`` makes this a validation of ``repo_path``
            # itself, which is always registered, so it is a no-op for
            # every project that has not configured a project folder.
            try:
                self._ensure_checkout(project_key)
            except Exception as error:
                return ReviewSeatOutcome(
                    project_key, "lane_checkout_refused", str(error)
                )
        launch: ReviewLaunch | None = None
        if self._launch_package is not None:
            # INFRA-495: BEFORE the lease, the launch and every write --
            # a package that cannot launch is a zero-write, typed report
            # (the materializer writes only the content-addressed,
            # write-once instructions file, never a row).
            launched = None if pending is None else self._launched_hash(
                cell_id, pending
            )
            try:
                launch = self._launch_package(project_key)
            except Exception as error:
                reason = getattr(error, "reason", None)
                detail = (
                    f"{reason}: {error}"
                    if isinstance(reason, str)
                    else f"merger_package_unresolved: {type(error).__name__}: "
                    f"{error}"
                )
                # An orphan already running a STORED package is adopted
                # with exactly that package: a configuration broken
                # after its launch must not strand a live pane.
                launch = self._stored_launch(launched)
                if launch is None:
                    return ReviewSeatOutcome(
                        project_key, "launch_package_refused", detail
                    )
            else:
                if pending is not None and launch.content_hash != launched:
                    # The orphan runs another (or an unprovable) package
                    # than the one this launch would bind: never bind it
                    # under a hash it does not run. Launch fresh instead;
                    # ``ensure`` retires the orphan's workspace (its
                    # binding names another session).
                    pending = None
        excluded = builder_profile_aliases(self._database, project_key)
        lease = self._profiles.acquire(
            project_key, REVIEW_LANE, exclude_aliases=excluded
        )
        if lease is None:
            # WAIT, never a refusal: zero writes, retried every tick,
            # and cleared by freeing an alias -- `start-lane --project P
            # --lane review --release` frees THIS lane's own alias.
            return ReviewSeatOutcome(
                project_key,
                "profile_unavailable",
                self._profiles.last_refusal,
            )
        # The same two pure reads ``register`` re-proves inside its
        # transaction, run here BEFORE the lease row and the launch so
        # neither a Builder alias nor an ungated profile ever reaches
        # ``ensure`` at all. Without the second one (Reviewer correction
        # 7aab5ce7, packet 1) an ungated profile would be launched and
        # only then refused by the registration, leaving a real Claude
        # process this lane never registers.
        refuse_builder_account(self._database, project_key, lease.profile_alias)
        try:
            refuse_missing_review_gate(
                self._seats.profile_config_dir(lease.profile_alias),
                lease.profile_alias,
            )
        except ReviewerSeatRefused as error:
            # REPORTED, never raised (critique F3): on the managed lane
            # this is the same shape as ``profile_unavailable`` above --
            # a zero-write report whose detail names the operator's next
            # step. Raising gave ``start-lane --lane review`` a raw
            # traceback and gave the daemon tick (which suppresses
            # exceptions) no surface at all, every tick, forever.
            return ReviewSeatOutcome(
                project_key, "review_gate_missing", error.detail
            )
        session_id = self._ids() if pending is None else pending
        self._record_lease(project_key, lease.profile_alias)
        try:
            await self._launcher.ensure(
                project_key=project_key,
                cell_id=cell_id,
                session_id=session_id,
                profile_alias=lease.profile_alias,
                issue_id=None,
                classic_command=classic_resume_command(session_id, resume=False),
                lane_role=REVIEW_LANE,
                launch_package=None if launch is None else launch.package,
            )
        except Exception as error:
            return self._launch_failed(
                project_key, cell_id, lease.profile_alias, error
            )
        try:
            installed, admitted = self._install(
                project_key,
                channel,
                None,
                registration=(
                    session_id,
                    lease.profile_alias,
                    None if active is None else active.generation,
                ),
                launch=launch,
            )
        except ReviewerSeatRefused as error:
            # INFRA-537: a switch begun after the pre-check above. The
            # install rolled back; the launched pane is this lane's own
            # unregistered session, reused on the tick after the switch
            # closes (the ``pending`` orphan path).
            if error.reason != "account_switch_in_progress":
                raise
            return ReviewSeatOutcome(
                project_key, "account_switch_in_progress", error.detail
            )
        self._reported_failures.pop(project_key, None)
        seat = self._active_seat(cell_id)
        generation = 0 if seat is None else seat.generation
        return ReviewSeatOutcome(
            project_key,
            "relaunched",
            f"seat relaunched at worker generation {generation}",
            session_id=session_id,
            profile_alias=lease.profile_alias,
            channel_generation=installed.generation,
            admitted_unsettled_event_ids=admitted,
        )

    def _account_switch_wait(
        self, project_key: str, cell_id: str
    ) -> ReviewSeatOutcome | None:
        """INFRA-537: the zero-write WAIT while the seat has an unfinished
        account switch, whose frozen linkage names the seat's worker
        binding, lead pane binding and review lease. A relaunch would
        re-register the seat (``ReviewerSeatRegistry.register_in``
        refuses that, so checking first keeps the lane from launching a
        pane it cannot register) and ``release_lease`` would delete the
        lease; either would leave the switch unable to resume or abandon.
        """

        switch_id = open_switch_for_cell(self._database, cell_id)
        if switch_id is None:
            return None
        return ReviewSeatOutcome(
            project_key,
            "account_switch_in_progress",
            f"seat {cell_id!r} has an unfinished account switch {switch_id}; "
            "nothing was launched or written. Finish it with `account-switch "
            f"resume --switch-id {switch_id}` or close it with `account-switch "
            f"abandon --switch-id {switch_id} --by <who> --reason <why>`, "
            "then retry (the daemon retries a relaunch every tick)",
        )

    def _launch_failed(
        self, project_key: str, cell_id: str, profile_alias: str, error: Exception
    ) -> ReviewSeatOutcome:
        """The managed launch raised: nothing durable moved.

        At most ONE :data:`SEAT_RELAUNCH_FAILED_EVENT` per project per
        DISTINCT CAUSE per process -- a tick every 30s must not write an
        event every 30s forever, and a NEW cause later in the same
        process must not be silent (INFRA-396 critique D-3). The detail
        names the clearing step for each realistic cause; none of them
        is a durable fail-closed state."""

        # INFRA-396 critique D-4: truthful. The seat row, its bindings
        # and the channel are untouched, but the review lease was taken
        # BEFORE the launch (so the next attempt reuses the same alias),
        # and it outlives a failure. Say so, and name the command that
        # gives the account back.
        detail = (
            f"the managed launch for seat {cell_id!r} failed on profile "
            f"{profile_alias!r} ({type(error).__name__}: {error}); the seat "
            f"row, its bindings and the channel are unchanged, and the review "
            f"lease on {profile_alias!r} is held for the next attempt. Log in "
            f"on that profile (or restore cmux), then run `hermes-orchestrator "
            f"start-lane --project {project_key} --lane review` to retry now; "
            f"`hermes-orchestrator start-lane --project {project_key} --lane "
            f"review --release` gives the account back instead"
        )
        # The whole signature: ``ensure`` is the one step that can fail
        # here, so the exception's type name identifies both the cause
        # and the recovery step its detail names.
        signature = type(error).__name__
        if self._reported_failures.get(project_key) != signature:
            self._reported_failures[project_key] = signature
            with self._database.transaction() as connection:
                self._events.append(
                    connection,
                    EventInput(
                        event_type=SEAT_RELAUNCH_FAILED_EVENT,
                        aggregate_type="reviewer_seat",
                        aggregate_id=f"reviewer_seat:{project_key}",
                        correlation_id=project_key,
                        actor="review_seat_lane",
                        payload={
                            "project_key": project_key,
                            "cell_id": cell_id,
                            "profile_alias": profile_alias,
                            "lane_role": REVIEW_LANE,
                            "error": f"{type(error).__name__}: {str(error)[:200]}",
                        },
                    ),
                )
        return ReviewSeatOutcome(
            project_key,
            "relaunch_failed",
            detail,
            profile_alias=profile_alias,
        )

    def _record_lease(self, project_key: str, profile_alias: str) -> None:
        """The durable ``review``-lane ``profile_leases`` row, written
        the way ``cells`` writes a rotated lane's.

        Exactly ONE row per ``(project_key, 'review')`` -- migration
        0129's ``one_profile_lease_per_project_lane`` unique index --
        so this lane's own prior row (whatever alias it named) is
        released by the same DELETE that makes room for the new one: a
        relaunch that lands on a different alias frees the previous
        review lease here, in this transaction.

        INFRA-396 critique M-3: the DELETE carries BOTH the project and
        the lane predicate. The candidate's unqualified ``WHERE
        profile_alias = ?`` was the one write in this module that could
        touch another project's lease row; it is deleted rather than
        narrowed, because the project+lane predicate already removes
        every row this lane may own. Idempotent -- a replay rewrites
        the identical row."""

        stamp = self._now().isoformat()
        with self._database.transaction() as connection:
            connection.execute(
                "DELETE FROM profile_leases WHERE project_key = ? AND lane_role = ?",
                (project_key, REVIEW_LANE),
            )
            connection.execute(
                "INSERT INTO profile_leases("
                "profile_alias, project_key, lane_role, state, acquired_at"
                ") VALUES (?, ?, ?, 'active', ?)",
                (profile_alias, project_key, REVIEW_LANE, stamp),
            )

    def release_lease(self, project_key: str) -> ReviewSeatOutcome:
        """Free this project's review-lane alias: the clearing command
        for ``profile_unavailable`` (INFRA-396 critique I-4).

        Reached from ``start-lane --project P --lane review --release``
        -- one flag on the command that took the lease, not a second
        command. Releases the in-memory pool affinity through
        ``ProfilePool.release`` (the same call ``cells`` and
        ``CmuxDeadLeadSweep`` make when they retire a lane) and deletes
        the durable row with the same project+lane predicate
        :meth:`_record_lease` writes it under. Idempotent; the status is
        one of :data:`RELEASE_STATUSES`.

        INFRA-396 critique D-2: it REFUSES while this project's Reviewer
        is still running. The lease and the pool's
        ``active_project_count`` are the only two things keeping a
        Builder off that Max account (``builder_profile_aliases`` reads
        ``development`` rows only, so nothing on the Builder side
        excludes a Reviewer's alias), and releasing both under a live
        session would put two sessions on one subscription through a
        supported command. Fail-closed WITH a clearing command an agent
        can run: stop the Reviewer, then re-run ``--release``. The probe
        is the same tri-state one the tick uses, so an unknown answer
        fails closed toward "alive" too."""

        cell_id = reviewer_seat_cell_id(project_key)
        switch_wait = self._account_switch_wait(project_key, cell_id)
        if switch_wait is not None:
            return switch_wait
        seat = self._active_seat(cell_id)
        if seat is not None and self._worker_alive(seat.session_id) is not False:
            return ReviewSeatOutcome(
                project_key,
                "lease_held_by_live_seat",
                f"the review lane's seat {seat.session_id!r} on profile "
                f"{seat.profile_alias!r} is still running, so its account is "
                f"not free: stop that Reviewer, then re-run `start-lane "
                f"--lane review --release`",
                session_id=seat.session_id,
                profile_alias=seat.profile_alias,
            )
        row = self._database.execute(
            "SELECT profile_alias FROM profile_leases "
            "WHERE project_key = ? AND lane_role = ?",
            (project_key, REVIEW_LANE),
        ).fetchone()
        self._profiles.release(
            project_key, "review_lane_released", lane_role=REVIEW_LANE
        )
        if row is None:
            return ReviewSeatOutcome(
                project_key,
                "lease_absent",
                "the review lane held no profile lease",
            )
        alias = str(row["profile_alias"])
        with self._database.transaction() as connection:
            connection.execute(
                "DELETE FROM profile_leases WHERE project_key = ? AND lane_role = ?",
                (project_key, REVIEW_LANE),
            )
        return ReviewSeatOutcome(
            project_key, "lease_released", f"released {alias!r}", profile_alias=alias
        )

    def _install(
        self,
        project_key: str,
        channel: ReviewerChannel | None,
        seat: _ActiveSeat | None,
        *,
        registration: tuple[str, str, int | None] | None = None,
        launch: ReviewLaunch | None = None,
    ) -> tuple[ReviewerChannel, tuple[str, ...]]:
        """Register the seat, move the reviewer channel onto it and make
        it the project pair's reviewer member, in ONE transaction -- the
        exact sequence ``cli._reviewer_seat`` commits for
        ``reviewer-seat bind|rotate``, so the registration, the channel,
        its merger package proof, the requeued wakes, the pair and the
        cured coordinator actions land together or not at all.

        ``registration`` -- ``(session_id, profile_alias,
        expected_generation)`` -- is the compare-and-swap a relaunch
        performs here, AFTER its launch succeeded (critique C-2).
        Without it, ``seat`` is an already-registered active seat and
        only the channel half runs (the ``rotated`` convergence).

        Returns the installed channel and the ``admitted`` wakes this
        rotation deliberately left to settlement (critique I-3) --
        exactly what ``reviewer-seat bind|rotate`` prints.

        INFRA-397: that read is taken INSIDE the transaction, after the
        channel move, for the same reason ``cli._reviewer_seat`` takes
        it after its own commit -- the report, and the
        ``review_seat.relaunched`` payload built from it, must describe
        the state the rotation is leaving behind, not the one it found.
        ``Database`` is one connection, so the read sees this
        transaction's own writes.
        """

        # INFRA-396 critique M-2: the configured merger identity, read
        # BEFORE the transaction opens. The candidate asserted
        # ``installed.model is not None`` mid-transaction -- stripped
        # under ``-O``, an untyped ``AssertionError`` otherwise, and
        # raised after the channel had already been written. This is
        # the same rule ``_install_seat_in`` enforces, resolved through
        # the store's own typed reads, so a legacy channel row with a
        # NULL model no longer crashes the lane at all.
        configured_model, configured_provider = self._channels.configured_identity(
            project_key
        )
        if seat is None and registration is None:
            raise ValueError("a review seat install needs a seat or a registration")
        package_hash = None if launch is None else launch.content_hash
        with self._database.transaction() as connection:
            if launch is not None:
                # INFRA-495: the launched snapshot, stored in THIS
                # transaction so the channel binds it by its frozen hash
                # below (``content_hash=``) rather than re-resolving
                # configuration that may have changed since the launch.
                assert self._package_store is not None
                self._package_store.store_in(connection, launch.snapshot)
            if registration is not None:
                session_id, profile_alias, expected_generation = registration
                registered = self._seats.register_in(
                    connection,
                    project_key,
                    session_id=session_id,
                    profile_alias=profile_alias,
                    expected_generation=expected_generation,
                )
                bound = _ActiveSeat(
                    generation=registered.generation,
                    session_id=session_id,
                    profile_alias=profile_alias,
                )
            else:
                bound = cast(_ActiveSeat, seat)
            seat_ref = SeatRef(
                runtime=str(self._merger_runtime(project_key)),
                project_key=project_key,
                role=_MERGER_ROLE,
                seat_id=reviewer_seat_cell_id(project_key),
                generation=bound.generation,
                session_id=bound.session_id,
            )
            current = self._channels.read_channel(project_key)
            already = current is not None and self._channel_names(current, bound)
            if current is None:
                installed = self._channels.bind_seat_in(
                    connection,
                    project_key,
                    seat_ref=seat_ref,
                    package_hash=package_hash,
                )
                expected_previous: tuple[str, int] | None = None
            elif already:
                # The channel move already committed (a replay, or a
                # crash after it): only the pair may still need it.
                installed = current
                predecessor = (
                    None
                    if current.prior_thread_id is None
                    else (current.prior_thread_id, current.generation - 1)
                )
                expected_previous = (
                    predecessor
                    if self._pair_member(project_key) == predecessor
                    else None
                )
            else:
                replaced = (current.thread_id, current.generation)
                installed = self._channels.rotate_seat_in(
                    connection,
                    project_key,
                    expected_thread_id=current.thread_id,
                    expected_generation=current.generation,
                    seat_ref=seat_ref,
                    reason="review_seat_recovery",
                    package_hash=package_hash,
                )
                expected_previous = (
                    replaced if self._pair_member(project_key) == replaced else None
                )
            self._teams.replace_reviewer_member(
                connection,
                project_key,
                thread_id=installed.thread_id,
                generation=installed.generation,
                runtime=seat_ref.runtime,
                model=installed.model or configured_model,
                provider=installed.provider or configured_provider,
                expected_previous=expected_previous,
            )
            cure_seat_coordinator_actions_in(
                connection,
                self._events,
                self._database,
                project_key,
                cured_by="review seat recovery",
            )
            if registration is not None and self._provider_sessions is not None:
                self._provider_sessions.reattribute_staged_in(
                    connection,
                    cell_id=seat_ref.seat_id,
                    session_id=bound.session_id,
                    generation=bound.generation,
                )
            admitted = tuple(self._channels.admitted_unsettled_event_ids(project_key))
            self._events.append(
                connection,
                EventInput(
                    event_type=SEAT_RELAUNCHED_EVENT,
                    aggregate_type="reviewer_seat",
                    aggregate_id=f"reviewer_seat:{project_key}",
                    correlation_id=project_key,
                    actor="review_seat_lane",
                    payload={
                        "project_key": project_key,
                        "cell_id": seat_ref.seat_id,
                        "session_id": bound.session_id,
                        "profile_alias": bound.profile_alias,
                        "worker_generation": bound.generation,
                        "channel_generation": installed.generation,
                        "lane_role": REVIEW_LANE,
                        # INFRA-495: the package the pane was launched
                        # under and the channel generation now binds.
                        "package_hash": package_hash,
                        # INFRA-396 critique I-3: the in-flight
                        # settlements this rotation leaves running. A
                        # human rotation prints them; the automatic path
                        # must at least NAME them in the journal, or an
                        # admitted wake is orphaned with no record of
                        # which one it was.
                        "admitted_unsettled_event_ids": list(admitted),
                    },
                ),
            )
        return installed, admitted

    # -- reads -----------------------------------------------------------

    def _launched_hash(self, cell_id: str, session_id: str) -> str | None:
        """INFRA-495: the package hash ``session_id``'s managed launch
        carried in its pane command (``managed_launches.command``), or
        ``None`` when none is recorded."""

        row = self._database.execute(
            "SELECT command FROM managed_launches WHERE cell_id = ? "
            "AND session_id = ? AND command IS NOT NULL "
            "ORDER BY launched_at DESC, rowid DESC LIMIT 1",
            (cell_id, session_id),
        ).fetchone()
        if row is None:
            return None
        found = _LAUNCHED_PACKAGE.search(str(row["command"]))
        return None if found is None else found.group(1)

    def _stored_launch(self, content_hash: str | None) -> ReviewLaunch | None:
        """The stored snapshot an orphan was launched under, for
        adopting it without re-resolving configuration."""

        if content_hash is None or self._package_store is None:
            return None
        snapshot = self._package_store.snapshot(content_hash)
        return None if snapshot is None else ReviewLaunch(snapshot, None)

    def _active_seat(self, cell_id: str) -> _ActiveSeat | None:
        row = self._database.execute(
            "SELECT generation, session_id, profile_alias FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()
        if row is None:
            return None
        return _ActiveSeat(
            generation=int(row["generation"]),
            session_id=str(row["session_id"]),
            profile_alias=str(row["profile_alias"]),
        )

    def _managed_session(self, cell_id: str) -> str | None:
        """:func:`managed_seat_session` on this lane's database."""

        return managed_seat_session(self._database, cell_id)

    def _ever_registered(self, cell_id: str, session_id: str) -> bool:
        """Has this session EVER been a worker binding of the seat cell
        -- active or retired? A pure read. ``False`` is what separates
        this lane's own launched-but-unregistered workspace from a
        managed seat an operator has since re-registered past."""

        return (
            self._database.execute(
                "SELECT 1 FROM worker_bindings WHERE cell_id = ? "
                "AND session_id = ? LIMIT 1",
                (cell_id, session_id),
            ).fetchone()
            is not None
        )

    def _channel_names(self, channel: ReviewerChannel, seat: _ActiveSeat) -> bool:
        """Is ``channel`` bound to exactly this active seat? The same
        ``seat_matches_channel`` proof ``reviewer-seat bind|rotate`` and
        every delivery use.

        INFRA-579 S10: ``cell_id`` is the project's SEAT cell, never the
        channel's own thread. Every earlier caller only reached here on
        a seat-routed channel, where the two are equal; ``switch_in``
        installs from a Codex thread, where passing the thread as the
        cell made ``seat_matches_channel``'s legacy generation-equality
        fallback call a Codex channel "bound" to the new seat whenever
        their generations coincided."""

        return seat_matches_channel(
            self._database,
            channel.project_key,
            thread_id=channel.thread_id,
            channel_generation=channel.generation,
            cell_id=reviewer_seat_cell_id(channel.project_key),
            worker_generation=seat.generation,
            session_id=seat.session_id,
        )

    def _pair_member(self, project_key: str) -> tuple[str, int] | None:
        live = self._teams.live_team(project_key)
        if live is None or live.sol_thread_id is None:
            return None
        return (str(live.sol_thread_id), int(live.sol_generation))
