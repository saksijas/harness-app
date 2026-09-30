"""INFRA-516: an orchestrator model change, adopted by the daemon itself.

INFRA-513 operation 6. A ``/console/profiles`` apply with scope
``orchestrator_replacement`` records ONE durable intent: a pending
``profile_rollouts`` row targeting the active orchestrator generation N
(and its session). The daemon's maintenance tick drives it IN PROCESS
(:meth:`OrchestratorReplacement.tick`), under the workspace lifecycle
fence (``daemon.lock``) the daemon already holds for its whole lifetime:

1. ``adopting``: the tick journals the step, then runs the existing
   ``adopt_binding(expected_generation=N)`` (INFRA-393/395), bounded by
   ``adopt_timeout``. It binds generation N+1 through the rollout's
   revision -- ``select_profile``'s orchestrator selection -- and
   rebuilds the workspace;
2. ``restarting``: the tick journals the step and the daemon exits with
   :data:`ORCHESTRATOR_RESTART_EXIT` (non-zero), which launchd's
   ``KeepAlive {SuccessfulExit: false}`` relaunches; the new daemon
   adopts the rebuilt workspace on startup;
3. the new daemon's tick finds the row at ``restarting`` and records
   ``done`` once a ``daemon.started`` event is newer than the step's
   stamp AND the active orchestrator generation above N is bound to the
   rollout's revision.

The daemon never stops to do this, so there is no down window for
anything to be stranded in: a daemon killed at any point is relaunched
by launchd (a signal or non-zero exit) and its tick resumes from the
row alone. An adoption that already landed is detected from the binding
and never re-run. A hung adopter is cancelled at ``adopt_timeout`` and
settles ``orchestrator_adopt_timeout`` with the daemon still running.
Every failure records the row ``failed`` with a typed code and an owner
note naming what clears it; an unexpected exception settles
``orchestrator_supervisor_error`` so no pending row is re-driven into
the same error every tick.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, NoReturn

from hermes_orchestrator.db import Database
from hermes_orchestrator.instance_profiles import (
    InstanceProfiles,
    LiveWorker,
    Rollout,
    current_orchestrator_rollout,
    orchestrator_seat,
    rollout_by_id,
)

#: The daemon's exit code after an in-process adoption: non-zero, so
#: launchd's ``KeepAlive {SuccessfulExit: false}`` relaunches it
#: (``os.EX_TEMPFAIL``: "try again").
ORCHESTRATOR_RESTART_EXIT = 75

#: How long one in-process ``adopt_binding`` may run before the tick
#: cancels it and settles ``orchestrator_adopt_timeout``.
ADOPT_TIMEOUT_SECONDS = 300.0


def retry_command(rollout_id: int) -> str:
    """The command that re-arms a failed orchestrator rollout -- the
    registry's own ``profile_retry`` template (``refusals._PROFILE_RETRY``)
    with the id filled in, so there is one representation of it."""

    from hermes_orchestrator.refusals import _PROFILE_RETRY, _Placeholders

    command = _PROFILE_RETRY.format_map(_Placeholders())
    return command.replace("<rollout_id>", str(rollout_id)) + " (or /console/profiles)"


#: ``adopter(expected_generation)``: the orchestrator's ``adopt_binding``,
#: composed by the daemon under its own fence. Raises an exception
#: carrying a typed ``.reason`` (``WorkspaceRefused``) on refusal.
Adopter = Callable[[int], Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class ReplacementReport:
    """What one tick did.

    ``outcome``: ``done``/``failed`` (settled this tick), ``restart``
    (the adoption landed and ``restarting`` is journaled: the daemon must
    exit with :data:`ORCHESTRATOR_RESTART_EXIT`), ``idle`` (no pending
    orchestrator row) or ``lost`` (a retry, revert or newer apply changed
    the row under this tick)."""

    outcome: str
    rollout_id: int | None = None
    code: str | None = None
    steps: tuple[str, ...] = ()
    note: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "rollout_id": self.rollout_id,
            "code": self.code,
            "steps": list(self.steps),
            "note": self.note,
        }


class _Settled(Exception):
    def __init__(self, report: ReplacementReport) -> None:
        super().__init__(report.outcome)
        self.report = report


@dataclass
class OrchestratorReplacement:
    """Drive the orchestrator scope's current pending row, one daemon
    tick at a time. Composed only by an ACTIVE daemon that holds the
    workspace fence (the adopter refuses otherwise).

    ``restart_requested`` is set once a tick journaled ``restarting``;
    the daemon then stops its loop and exits
    :data:`ORCHESTRATOR_RESTART_EXIT`, and every further tick of this
    process only repeats that request (the NEXT process verifies)."""

    database: Database
    profiles: InstanceProfiles
    adopter: Adopter
    adopt_timeout: float = ADOPT_TIMEOUT_SECONDS
    restart_requested: bool = field(default=False, init=False)
    _steps: list[str] = field(default_factory=list, init=False)
    _restart_rollout: int | None = field(default=None, init=False)

    async def tick(self) -> ReplacementReport:
        self._steps = []
        if self.restart_requested:
            return ReplacementReport("restart", self._restart_rollout)
        rollout = current_orchestrator_rollout(self.database)
        if rollout is None or rollout.state != "pending":
            return ReplacementReport(
                "idle", None if rollout is None else rollout.rollout_id
            )
        rollout_id = rollout.rollout_id
        try:
            if rollout.supervisor_step == "restarting":
                self._verify(rollout)
            if rollout.supervisor_step is None:
                rollout = self._begin(rollout)
            return await self._adopt(rollout)
        except _Settled as settled:
            return settled.report
        except Exception as error:
            return self._tick_error(rollout_id, error)

    # -- steps ---------------------------------------------------------
    def _begin(self, rollout: Rollout) -> Rollout:
        target = rollout.target
        assert target is not None
        seat = orchestrator_seat(self.database)
        if seat is not None and self._on_revision(seat, rollout):
            # Already running the revision (a replayed or re-armed row
            # whose adoption landed, or a revert to what runs): no restart.
            self._settle(rollout, None, "the orchestrator already runs it")
        if seat is None:
            self._settle(rollout, "orchestrator_unbound", _unbound_note(rollout))
        if seat.generation != target.generation or seat.session_id != target.session_id:
            self._settle(
                rollout,
                "binding_generation_stale",
                f"the rollout targets orchestrator generation "
                f"{target.generation} but generation {seat.generation} is "
                f"active; re-arm it for the active one: "
                f"{retry_command(rollout.rollout_id)}",
            )
        return self._journal(rollout, "adopting")

    async def _adopt(self, rollout: Rollout) -> ReplacementReport:
        target = rollout.target
        assert target is not None
        if not self._landed(rollout):
            # A resumed ``adopting`` row (the daemon died mid-adoption)
            # re-runs adopt_binding, whose own replay resumes a partial
            # rebuild; it refuses a generation that moved
            # (``binding_generation_stale``), settled below.
            try:
                await asyncio.wait_for(
                    self.adopter(target.generation), self.adopt_timeout
                )
            except TimeoutError:
                if not self._landed(rollout):
                    self._settle(
                        rollout,
                        "orchestrator_adopt_timeout",
                        f"adopt-binding did not finish within "
                        f"{self.adopt_timeout:.0f}s and was cancelled; the "
                        "daemon kept running. Check 'hermes-orchestrator "
                        "roles status', then retry (adopt-binding resumes a "
                        f"partial rebuild): {retry_command(rollout.rollout_id)}",
                    )
            except Exception as error:
                reason = getattr(error, "reason", None)
                self._settle(
                    rollout,
                    reason
                    if isinstance(reason, str) and reason
                    else "orchestrator_adopt_error",
                    f"adopt-binding refused: {_describe(error)}; the "
                    "orchestrator is unchanged. Retry: "
                    f"{retry_command(rollout.rollout_id)}",
                )
            if not self._landed(rollout):
                self._settle(
                    rollout,
                    "orchestrator_not_adopted",
                    "adopt-binding completed but no newer orchestrator "
                    "generation is bound to the rollout's revision. Retry: "
                    f"{retry_command(rollout.rollout_id)}",
                )
        # Landed now (or before a crash): restart onto it, never adopt
        # again. A daemon that crashed after the adoption restarts once
        # more here -- one extra restart, never a second adoption.
        self._journal(rollout, "restarting")
        self.restart_requested = True
        self._restart_rollout = rollout.rollout_id
        return ReplacementReport(
            "restart", rollout.rollout_id, None, tuple(self._steps)
        )

    def _verify(self, rollout: Rollout) -> NoReturn:
        """The row was left at ``restarting`` by an earlier daemon
        process: settle it from this process's startup proof."""

        since = rollout.supervisor_step_at or ""
        started = self._daemon_started(since)
        seat = orchestrator_seat(self.database)
        adopted = seat is not None and self._adopted(seat, rollout)
        if started and adopted:
            self._settle(rollout, None, None)
        if not adopted:
            self._settle(
                rollout,
                "orchestrator_not_adopted",
                "the daemon restarted but the active orchestrator "
                f"generation {'-' if seat is None else seat.generation} is "
                "not bound to the rollout's revision (the binding moved "
                "after the adoption). Check 'hermes-orchestrator roles "
                f"status', then {retry_command(rollout.rollout_id)}",
            )
        self._settle(
            rollout,
            "orchestrator_restart_unverified",
            "the orchestrator was replaced (generation "
            f"{'-' if seat is None else seat.generation}) but this daemon "
            f"journaled no daemon.started since {since or '-'}. Check "
            "'hermes-orchestrator roles status', then "
            f"{retry_command(rollout.rollout_id)} (it settles done when "
            "the orchestrator runs the revision)",
        )

    # -- helpers -------------------------------------------------------
    @staticmethod
    def _on_revision(seat: LiveWorker, rollout: Rollout) -> bool:
        return seat.bound and seat.profile_revision == rollout.revision_id

    def _adopted(self, seat: LiveWorker, rollout: Rollout) -> bool:
        target = rollout.target
        assert target is not None
        return seat.generation > target.generation and self._on_revision(seat, rollout)

    def _landed(self, rollout: Rollout) -> bool:
        seat = orchestrator_seat(self.database)
        return seat is not None and self._adopted(seat, rollout)

    def _daemon_started(self, since: str) -> bool:
        row = self.database.execute(
            "SELECT 1 FROM events WHERE event_type = 'daemon.started' "
            "AND occurred_at >= ? LIMIT 1",
            (since,),
        ).fetchone()
        return row is not None

    def _journal(self, rollout: Rollout, step: str) -> Rollout:
        moved = self.profiles.orchestrator_step(rollout, step)
        if moved.status != "advanced":
            raise _Settled(self._lost(rollout.rollout_id))
        self._steps.append(step)
        fresh = rollout_by_id(self.database, rollout.rollout_id)
        assert fresh is not None
        return fresh

    def _settle(
        self, rollout: Rollout, failure: str | None, note: str | None
    ) -> NoReturn:
        settled = self.profiles.settle_orchestrator(rollout, failure, note=note)
        if settled.status == "lost":
            raise _Settled(self._lost(rollout.rollout_id, note))
        raise _Settled(
            ReplacementReport(
                settled.status,
                rollout.rollout_id,
                failure,
                tuple(self._steps),
                note,
            )
        )

    def _lost(
        self, rollout_id: int, unrecorded: str | None = None
    ) -> ReplacementReport:
        """The row changed under this tick (retry, revert or a newer
        apply): record nothing and report what could not be recorded."""

        note = (
            "the row changed under the daemon tick (retry, revert or a "
            "newer apply); nothing further was done."
        )
        if unrecorded:
            note = _join(note, f"Not recorded: {unrecorded}")
        return ReplacementReport("lost", rollout_id, None, tuple(self._steps), note)

    def _tick_error(self, rollout_id: int, error: Exception) -> ReplacementReport:
        """An unexpected exception: settle the row failed through the same
        compare-and-set (on the row as it is now), so the next tick does
        not drive it into the same error again."""

        note = (
            f"the daemon's replacement tick failed unexpectedly "
            f"({_describe(error)}). Retry: {retry_command(rollout_id)}"
        )
        fresh = rollout_by_id(self.database, rollout_id)
        if fresh is None or fresh.state != "pending":
            return self._lost(rollout_id, note)
        settled = self.profiles.settle_orchestrator(
            fresh, "orchestrator_supervisor_error", note=note
        )
        if settled.status == "lost":
            return self._lost(rollout_id, note)
        return ReplacementReport(
            settled.status,
            rollout_id,
            "orchestrator_supervisor_error",
            tuple(self._steps),
            note,
        )


def _unbound_note(rollout: Rollout) -> str:
    return (
        "no active orchestrator binding; run 'hermes-orchestrator "
        "orchestrator-workspace ensure' (or start the daemon), then "
        f"{retry_command(rollout.rollout_id)}"
    )


def _describe(error: BaseException) -> str:
    return f"{type(error).__name__}: {error}"


def _join(note: str | None, more: str) -> str:
    if not more:
        return note or ""
    return more if not note else f"{note.rstrip()} {more}"
