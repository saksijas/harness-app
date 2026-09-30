"""Seats resumed without their harness channel (INFRA-534).

On 2026-09-24 cmux resumed every seat (two Builders, two Reviewers) as a
plain ``claude --resume <session> --permission-mode bypassPermissions``:
no ``--mcp-config``, so no harness-control sidecar. The hub closed each
registration ``hub_lost``, the Stop-hook fallback refused
(``channel_not_registered``), and ``channel-reconnect``/``recover-channel``
refused ``seat_not_alive``. Only hand-run ``restore-channel`` (Builders)
and ``start-lane --lane review`` (Reviewers) recovered them.

Nothing in the daemon noticed. :class:`CmuxDeadLeadSweep` and
:class:`ReviewSeatRecovery` probe liveness with
``managed_claude_worker_alive``, which counts a plain resume as alive;
:class:`LeadBindingHeal` only rebinds lost bindings; the channel fallback
refuses an unregistered seat. This module adds the one missing
observation and hands each role to the command that already recovers it:

* :func:`unmanaged_resume` -- the detector. A seat is an unmanaged
  resume when (1) its exact (cell, session) has a durable
  ``managed_launches`` row whose command carries ``--mcp-config`` (the
  opt-in proof: Harness launched it with a channel; a hand-launched
  seat is never adopted), (2) its newest channel registration for that
  exact (cell, session) is not active, and (3) the ONE live ``claude``
  process naming the session runs WITHOUT ``--mcp-config``. No process,
  two processes, or an unreadable table is not a finding (fail closed).
* :func:`record_unmanaged_resume` -- the notice. One
  :data:`UNMANAGED_RESUME_EVENT` per episode, keyed by the managed
  launch id (``unmanaged-resume:<launch_id>``). A restore records a new
  managed launch and a Reviewer relaunch mints a new session, so either
  starts a new episode; replayed ticks write nothing. The notice names
  the plain-resumed process's pid and a ``kill <pid>`` clearing hint:
  a Reviewer whose cmux binding was already lost is relaunched with no
  binding for ``ensure`` to retire, so the old process can survive.
* Reviewers: :meth:`ReviewSeatRecovery.recover` relaunches the seat
  through its existing ``_relaunch`` (the ``start-lane --lane review``
  path).
* Builders: :class:`UnmanagedResumeSweep` runs the existing
  ``restore-channel`` (:class:`~hermes_orchestrator.channel_restore.
  RestoreChannel`) once the session has no active children. A Builder
  with active children is never restarted; it waits.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from hermes_orchestrator.channel_hub import channel_registration_status
from hermes_orchestrator.channel_restore import (
    ChannelAlreadyActive,
    RestoreChannelRefused,
    restore_channel_command,
)
from hermes_orchestrator.cmux_surfaces import live_claude_argv
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.process_identity import live_claude_root

#: The one notice per unmanaged-resume episode.
UNMANAGED_RESUME_EVENT = "seat.unmanaged_resume"

#: The flag whose absence makes a live seat channel-less: Claude Code
#: hosts the harness-control sidecar only from its launch MCP config.
MCP_CONFIG_FLAG = "--mcp-config"

#: ``restore-channel`` refusals that mean "not yet": reported as
#: ``restore_waiting`` and retried next tick, same as before this
#: module gained a retry-after (never parked, never throttled -- the
#: race they name clears in at most one lease). Every other refusal is
#: reported as ``restore_refused``; see :data:`TRANSIENT_REFUSAL_REASONS`
#: for which of those are retried, and after how long.
RESTORE_WAIT_REASONS = frozenset(
    {"children_active", "restart_in_progress", "claim_lost"}
)

#: Refusal reasons that can clear on their own -- worth a retry rather
#: than an operator fix: ``cmux_unavailable`` right after the cmux
#: restart that causes this incident, ``binding_changed``,
#: ``seat_moved``, ``system_held`` and ``managed_env_unavailable``.
#: Every other reason (``seat_not_alive``, ``executable_missing``, a
#: malformed ``managed_launches`` command, ...) is durable: no amount
#: of retrying fixes it, so it is attempted and reported exactly once,
#: the same as :attr:`ReviewSeatRecovery._reported_failures` reports a
#: relaunch failure once per distinct cause rather than once per tick.
TRANSIENT_REFUSAL_REASONS = frozenset(
    {
        "cmux_unavailable",
        "binding_changed",
        "seat_moved",
        "system_held",
        "managed_env_unavailable",
    }
)

#: How long a *transient* refusal is left alone before the sweep tries
#: it again. ``RestoreChannel`` journals a ``channel_restore.refused``
#: per attempt, so the spacing also bounds that journal to one row per
#: interval instead of one row per tick. A durable refusal is never
#: retried, so this bound does not apply to it.
RESTORE_RETRY_SECONDS = 300


@dataclass(frozen=True, slots=True)
class UnmanagedResume:
    """One seat running its managed session without the channel."""

    cell_id: str
    session_id: str
    #: The newest managed launch of this exact (cell, session): the
    #: episode key and the proof Harness launched it with a channel.
    launch_id: str
    #: The newest registration for this exact (cell, session), if any.
    registration_id: str | None
    close_reason: str | None
    argv: tuple[str, ...]
    #: The plain-resumed process, when one unambiguous root is readable.
    pid: int | None = None


def _carries_mcp_config(tokens: Sequence[str]) -> bool:
    return any(
        token == MCP_CONFIG_FLAG or token.startswith(f"{MCP_CONFIG_FLAG}=")
        for token in tokens
    )


def _live_claude_pid(session_id: str) -> int | None:
    """The pid of the session's one live channel-less ``claude`` root,
    or ``None`` (none, ambiguous, or it carries ``--mcp-config``)."""

    root = live_claude_root(session_id)
    if root is None or _carries_mcp_config(root.argv):
        return None
    return int(root.pid)


def unmanaged_resume(
    database: Database,
    *,
    cell_id: str,
    session_id: str,
    argv_of: Callable[[str], Sequence[str]] | None = None,
    pid_of: Callable[[str], int | None] | None = None,
) -> UnmanagedResume | None:
    """The detector (see the module docstring). Pure reads; the process
    table is read last, only for a managed, unregistered seat."""

    row = database.execute(
        "SELECT launch_id, command FROM managed_launches "
        "WHERE cell_id = ? AND session_id = ? "
        "ORDER BY launched_at DESC, rowid DESC LIMIT 1",
        (cell_id, session_id),
    ).fetchone()
    if row is None or row["command"] is None:
        return None
    try:
        launched = shlex.split(str(row["command"]))
    except ValueError:
        return None
    if not _carries_mcp_config(launched):
        return None
    status = channel_registration_status(
        database, cell_id=cell_id, session_id=session_id
    )
    if status.active:
        return None
    try:
        argv = tuple(str(token) for token in (argv_of or live_claude_argv)(session_id))
    except Exception:
        return None
    if not argv or _carries_mcp_config(argv):
        return None
    pid: int | None = None
    with suppress(Exception):
        pid = (pid_of or _live_claude_pid)(session_id)
    return UnmanagedResume(
        cell_id=cell_id,
        session_id=session_id,
        launch_id=str(row["launch_id"]),
        registration_id=status.registration_id,
        close_reason=status.close_reason,
        argv=argv,
        pid=pid,
    )


def unmanaged_resume_event_id(finding: UnmanagedResume) -> str:
    return f"unmanaged-resume:{finding.launch_id}"


def record_unmanaged_resume(
    database: Database,
    finding: UnmanagedResume,
    *,
    project_key: str,
    role: str,
    action: str,
    active_children: int = 0,
    now: Callable[[], datetime] | None = None,
) -> bool:
    """Write the episode's one notice; ``False`` when it already exists."""

    event_id = unmanaged_resume_event_id(finding)
    occurred = (now or (lambda: datetime.now(UTC)))().isoformat()
    with database.transaction() as connection:
        if connection.execute(
            "SELECT 1 FROM events WHERE event_id = ?", (event_id,)
        ).fetchone():
            return False
        waiting = (
            f"; waiting for {active_children} active child(ren) to finish"
            if active_children
            else ""
        )
        EventStore(database).append(
            connection,
            EventInput(
                event_type=UNMANAGED_RESUME_EVENT,
                aggregate_type="project_cell",
                aggregate_id=finding.cell_id,
                event_id=event_id,
                occurred_at=occurred,
                payload={
                    "project_key": project_key,
                    "cell_id": finding.cell_id,
                    "session_id": finding.session_id,
                    "launch_id": finding.launch_id,
                    "registration_id": finding.registration_id,
                    "close_reason": finding.close_reason,
                    "role": role,
                    "action": action,
                    "active_children": active_children,
                    "live_argv": list(finding.argv),
                    "pid": finding.pid,
                    # The restore replaces the process in place, but a
                    # Reviewer relaunched through a lost binding has no
                    # binding for ``ensure`` to retire.
                    "clear": (
                        f"if pid {finding.pid} is still running after the "
                        f"{role} seat is restored, `kill {finding.pid}`"
                        if finding.pid is not None
                        else None
                    ),
                    "message": (
                        f"{role} seat {finding.cell_id} session "
                        f"{finding.session_id} resumed without its harness "
                        f"channel; restoring at next idle via {action}"
                        f"{waiting}"
                    ),
                },
            ),
        )
    return True


class _Restore(Protocol):
    async def run(self, cell_id: str, *, wait_seconds: int = ...) -> object: ...


class _Children(Protocol):
    def active_children(self, session_id: str) -> Sequence[Any]: ...


@dataclass(frozen=True, slots=True)
class UnmanagedResumeOutcome:
    cell_id: str
    session_id: str
    #: ``waiting_children``, ``held``, ``restored``, ``already_active``,
    #: ``restore_waiting``, ``restore_refused``, ``retry_later`` (a
    #: transient refusal inside its retry interval) or
    #: ``refused_earlier`` (a durable refusal, parked for good).
    status: str
    detail: str = ""


class UnmanagedResumeSweep:
    """Per maintenance tick: find each Builder seat resumed without its
    channel, surface it once, and run ``restore-channel`` at its next
    idle point.

    **Identity.** Each active ``role='lead'`` binding outside the review
    lane is checked by its exact (cell, session); the detector keys the
    managed launch and the registration on that pair, and
    ``RestoreChannel.run(cell_id)`` re-reads the same active binding and
    refuses ``binding_changed`` if it moved.

    **Idle.** ``restore-channel`` restarts only under the restart
    machinery's atomic no-active-children claim. This sweep reads the
    same ledger first and does not call it while children are active,
    so a busy Builder is waited on, never refused or killed.

    **Replay.** A restored seat runs with ``--mcp-config`` and an
    active registration, so the detector no longer matches it; a crash
    after the notice re-detects the same launch id and only retries the
    restore. Every refusal is journaled by ``RestoreChannel`` with its
    clearing command. A transient refusal (see
    :data:`TRANSIENT_REFUSAL_REASONS`) is retried after
    ``retry_seconds`` -- never re-journaled every tick -- and a durable
    one is attempted, journaled and reported exactly once (a daemon
    restart retries it once more), the same one-report-per-cause
    dedup :attr:`ReviewSeatRecovery._reported_failures` gives a failed
    Reviewer relaunch.

    **Deferred.** "Idle" means "no active children" only. A seat that
    still carries ``--mcp-config`` but whose registration stays
    ``hub_lost`` is not a finding. A restore blocks the maintenance tick
    for up to ``wait_seconds``.
    """

    def __init__(
        self,
        database: Database,
        *,
        children: _Children,
        restore: Callable[[], _Restore],
        argv_of: Callable[[str], Sequence[str]] | None = None,
        pid_of: Callable[[str], int | None] | None = None,
        wait_seconds: int = 90,
        retry_seconds: float = RESTORE_RETRY_SECONDS,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._database = database
        self._children = children
        self._restore = restore
        self._argv_of = argv_of
        self._pid_of = pid_of
        self._wait_seconds = wait_seconds
        self._retry = timedelta(seconds=retry_seconds)
        self._now = now
        #: launch id -> (last refusal reason, when to try again -- or
        #: ``None`` for a durable refusal, parked for good).
        self._refused: dict[str, tuple[str, datetime | None]] = {}

    def _clock(self) -> datetime:
        return (self._now or (lambda: datetime.now(UTC)))()

    def _builder_seats(self) -> list[tuple[str, str, str]]:
        rows = self._database.execute(
            "SELECT project_key, cell_id, session_id FROM cmux_surface_bindings "
            "WHERE role = 'lead' AND state = 'active' AND lane_role != 'review' "
            "AND session_id IS NOT NULL ORDER BY project_key, cell_id"
        ).fetchall()
        return [
            (str(row["project_key"]), str(row["cell_id"]), str(row["session_id"]))
            for row in rows
        ]

    async def tick(
        self, *, restore_allowed: bool = True
    ) -> tuple[UnmanagedResumeOutcome, ...]:
        outcomes: list[UnmanagedResumeOutcome] = []
        for project_key, cell_id, session_id in self._builder_seats():
            with suppress(Exception):
                outcome = await self._one(
                    project_key, cell_id, session_id, restore_allowed
                )
                if outcome is not None:
                    outcomes.append(outcome)
        return tuple(outcomes)

    async def _one(
        self,
        project_key: str,
        cell_id: str,
        session_id: str,
        restore_allowed: bool,
    ) -> UnmanagedResumeOutcome | None:
        finding = unmanaged_resume(
            self._database,
            cell_id=cell_id,
            session_id=session_id,
            argv_of=self._argv_of,
            pid_of=self._pid_of,
        )
        if finding is None:
            return None
        active = len(self._children.active_children(session_id))
        record_unmanaged_resume(
            self._database,
            finding,
            project_key=project_key,
            role="builder",
            action=shlex.join(restore_channel_command(project_key, session_id)),
            active_children=active,
            now=self._now,
        )
        if active:
            return UnmanagedResumeOutcome(
                cell_id, session_id, "waiting_children", f"{active} active"
            )
        if not restore_allowed:
            return UnmanagedResumeOutcome(cell_id, session_id, "held")
        parked = self._refused.get(finding.launch_id)
        if parked is not None:
            reason, retry_at = parked
            if retry_at is None:
                return UnmanagedResumeOutcome(
                    cell_id, session_id, "refused_earlier", reason
                )
            if self._clock() < retry_at:
                return UnmanagedResumeOutcome(
                    cell_id, session_id, "retry_later", reason
                )
        try:
            report = await self._restore().run(cell_id, wait_seconds=self._wait_seconds)
        except RestoreChannelRefused as refusal:
            if refusal.reason in RESTORE_WAIT_REASONS:
                # "Not yet", not a refusal: retried next tick, same as
                # before -- never parked, never throttled.
                return UnmanagedResumeOutcome(
                    cell_id, session_id, "restore_waiting", refusal.reason
                )
            retry_at = (
                self._clock() + self._retry
                if refusal.reason in TRANSIENT_REFUSAL_REASONS
                else None
            )
            self._refused[finding.launch_id] = (refusal.reason, retry_at)
            return UnmanagedResumeOutcome(
                cell_id, session_id, "restore_refused", refusal.reason
            )
        self._refused.pop(finding.launch_id, None)
        if isinstance(report, ChannelAlreadyActive):
            return UnmanagedResumeOutcome(cell_id, session_id, "already_active")
        return UnmanagedResumeOutcome(cell_id, session_id, "restored")
