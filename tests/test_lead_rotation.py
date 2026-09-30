from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest

from hermes_orchestrator import cmux, process_identity
from hermes_orchestrator.cells import (
    ProjectCellService,
    RotationAlreadyInFlight,
    RotationBlocked,
    StaleRotationSession,
)
from hermes_orchestrator.channel_hub import ChannelCapabilities
from hermes_orchestrator.claude import ClaudeEvent, LeadTurnRequest
from hermes_orchestrator.cmux import CmuxSurfaceProcesses, CmuxSurfaceRef
from hermes_orchestrator.cmux_surfaces import (
    CmuxResidualSweep,
    CmuxSurfaceBindings,
    classic_resume_command,
)
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.domain import AdmissionRequest
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.handoffs import (
    HandoffDocument,
    HandoffService,
    HandoffTest,
    derived_handoff_document,
)
from hermes_orchestrator.lead_rotation import (
    CAPACITY_RETRY_SECONDS,
    LeadRotation,
    WorktreeState,
    live_rotation_owner_in,
)
from hermes_orchestrator.linear import LinearProjection
from hermes_orchestrator.managed_launches import newest_launch, record_managed_launch
from hermes_orchestrator.profiles import ProfileHealth, ProfilePool, ProfileRegistry
from hermes_orchestrator.queue import QueueService
from hermes_orchestrator.system_winddown import (
    complete_resume,
    request_resume,
    request_wind_down,
)
from hermes_orchestrator.worktrees import WIP_MESSAGE_TEMPLATE
from tests.test_cells import record_completed_first_action

SESSION_ID = UUID("11111111-1111-4111-8111-111111111111")
REPLACEMENT_SESSION = UUID("22222222-2222-4222-8222-222222222222")
THIRD_SESSION = UUID("33333333-3333-4333-8333-333333333333")
NOW = datetime(2026, 8, 30, 12, tzinfo=UTC)


class RecordingRunner:
    """Minimal lead runner boundary, in the style of test_cells.py."""

    def __init__(self) -> None:
        self.start_count = 0
        self.resume_count = 0
        self.emit_session_started = True
        self.emit_handoff_ack = False
        self.retired_sessions: list[UUID] = []
        self.database: Database | None = None

    def start_lead(self, request: LeadTurnRequest) -> AsyncIterator[ClaudeEvent]:
        self.start_count += 1
        return self._events(request)

    def resume_lead(
        self, session_id: UUID, request: LeadTurnRequest
    ) -> AsyncIterator[ClaudeEvent]:
        self.resume_count += 1
        return self._events(request)

    async def _events(self, request: LeadTurnRequest) -> AsyncIterator[ClaudeEvent]:
        if self.emit_session_started:
            yield ClaudeEvent(
                kind="session.started",
                original_type="system",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-30T12:00:00Z",
                usage={},
            )
        if self.emit_handoff_ack:
            record_completed_first_action(
                self.database, request.session_id, cwd=request.cwd
            )
            yield ClaudeEvent(
                kind="lead.action",
                original_type="assistant",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-30T12:00:00.5Z",
                usage={},
                action_tool="Bash",
                action_tool_use_id="toolu_first_action",
                action_summary="hermes-orchestrator candidate-ready",
            )
            yield ClaudeEvent(
                kind="handoff.acknowledged",
                original_type="result",
                session_id=request.session_id,
                parent_tool_use_id=None,
                timestamp="2026-08-30T12:00:01Z",
                usage={},
                restated_next_action="Run the failing test and finish INFRA-197.",
                first_action_started="Re-ran the failing INFRA-197 test.",
            )

    async def retire_session(self, session_id: UUID) -> None:
        self.retired_sessions.append(session_id)


class RecordingLinear:
    async def validate(self, project_key: str, issue_id: str) -> object:
        return object()

    async def project(
        self, issue_id: str, target: LinearProjection, effect_id: str
    ) -> object:
        return object()


def insert_active_registration(
    database: Database,
    *,
    session_id: str,
    project_key: str = "demo",
    cell_id: str = "cell-demo",
    profile_alias: str = "max-b",
) -> None:
    """Durably record one active ``channel_registrations`` row, exactly
    as the hermes-control sidecar does when it registers a freshly
    seated session (migration 0033_channel_hub.sql)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO channel_registrations("
            "registration_id, project_key, cell_id, session_id, "
            "profile_alias, generation, state, connected_at"
            ") VALUES (?, ?, ?, ?, ?, 1, 'active', ?)",
            (
                f"registration-{session_id}",
                project_key,
                cell_id,
                session_id,
                profile_alias,
                NOW.isoformat(),
            ),
        )


_TRUST_ANCHOR_IDS = iter(range(1, 1000))


def insert_active_trust_anchor(
    database: Database,
    *,
    session_id: str,
    workspace_uuid: str,
    surface_uuid: str,
    cell_id: str = "cell-demo",
    profile_alias: str = "max-b",
    event_type: str = "channel_trust_anchor.rebound",
    canonical_entry_path: str = "/fake/channel-pkg/dist/index.js",
) -> str:
    """Durably pin one ACTIVE ``channel_trust_anchors`` row to exactly
    (``session_id``, ``cell_id``, ``workspace_uuid``, ``surface_uuid``)
    -- what a real ``ChannelTrustConfirmer`` (a ``rebind`` carry-forward
    on unchanged content, or the hub's ``capture_after_confirmation``
    once the operator visibly confirms real drift) leaves behind once a
    managed rotation's replacement seat is trusted (INFRA-263). Any
    prior active anchor for ``cell_id`` is retired first, exactly as a
    real rotation/recovery would. Returns the new anchor's id."""

    events = EventStore(database)
    anchor_id = f"trust-anchor-{next(_TRUST_ANCHOR_IDS)}"
    stamp = NOW.isoformat()
    with database.transaction() as connection:
        existing = connection.execute(
            "SELECT anchor_id FROM channel_trust_anchors "
            "WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()
        if existing is not None:
            connection.execute(
                "UPDATE channel_trust_anchors SET state = 'retired', "
                "retired_at = ? WHERE anchor_id = ? AND state = 'active'",
                (stamp, str(existing["anchor_id"])),
            )
            events.append(
                connection,
                EventInput(
                    event_type="channel_trust_anchor.retired",
                    aggregate_type="channel_trust_anchor",
                    aggregate_id=str(existing["anchor_id"]),
                    payload={},
                ),
            )
        connection.execute(
            "INSERT INTO channel_trust_anchors("
            "anchor_id, cell_id, profile_alias, canonical_entry_path, "
            "entry_owner_uid, entry_sha256, dist_tree_sha256, "
            "manifest_name, manifest_version, channel_entry, "
            "build_mtime, launch_argv_template_json, workspace_uuid, "
            "surface_uuid, session_id, prompt_pattern, state, "
            "created_at, retired_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "'active', ?, NULL)",
            (
                anchor_id,
                cell_id,
                profile_alias,
                canonical_entry_path,
                501,
                "fake-entry-sha256",
                "fake-dist-tree-sha256",
                "hermes-control-channel",
                "1.0.0",
                "server:hermes-control",
                stamp,
                "[]",
                workspace_uuid,
                surface_uuid,
                session_id,
                "PROMPT-PATTERN",
                stamp,
            ),
        )
        events.append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type="channel_trust_anchor",
                aggregate_id=anchor_id,
                payload={"cell_id": cell_id, "session_id": session_id},
            ),
        )
    return anchor_id


class RecordingSeater:
    """A managed-seat fake that durably retires/binds through the REAL
    CmuxSurfaceBindings, so LeadRotation's own idempotency read of
    ``bindings.active_lead`` reflects genuine seat state across calls —
    exactly what the real CmuxLeadSeater.ensure() would leave behind."""

    def __init__(
        self,
        bindings: CmuxSurfaceBindings,
        database: Database,
        *,
        registers_channel: bool = True,
        establishes_trust: bool = True,
        trust_canonical_entry_path: str = "/fake/channel-pkg/dist/index.js",
    ) -> None:
        self._bindings = bindings
        self._database = database
        self._refs = iter(range(1, 1000))
        # INFRA-281: lets a test prove a rebind that also carries the
        # replacement onto a NEW immutable runtime generation's prompt
        # path (a legitimate canonical-path change, not drift) --
        # defaults to the same fixed path every other test relies on.
        self._trust_canonical_entry_path = trust_canonical_entry_path
        self.calls: list[dict[str, object]] = []
        # Every ``close_retired`` call, by the retired binding's own id
        # -- lets a test prove the incumbent's seat was actually closed
        # (and, via the durable ``cmux_binding.closed`` event it
        # journals, exactly WHEN relative to other durable writes).
        self.close_retired_calls: list[str] = []
        self.retire_failed_seat_calls: list[tuple[str, str, str]] = []
        # INFRA-579: awaited inside ``retire_failed_seat`` before any row
        # is touched -- lets a test act while a relaunch or an abandon is
        # mid-flight under its claim.
        self.retire_hook: Callable[[], Awaitable[None]] | None = None
        self.fail_next = False
        self.registers_channel = registers_channel
        # INFRA-263: separate from ``registers_channel`` -- production
        # trust confirmation (``ChannelTrustConfirmer``) is a distinct
        # collaborator from the hermes-control sidecar registration this
        # fake already simulates. Defaults True so every existing test
        # that never cared about trust still models a fully successful
        # managed seat -- registered AND trusted -- exactly as a real
        # rotation leaves behind; a dedicated test sets this False to
        # exercise the ``phase="channel_trust"`` wait/refusal on its own.
        self.establishes_trust = establishes_trust

    async def ensure(self, **identity: object) -> object:
        self.calls.append(dict(identity))
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("cmux seat activation crashed")
        cell_id = str(identity["cell_id"])
        session_id = str(identity["session_id"])
        existing = self._bindings.active_lead(cell_id)
        if existing is not None:
            if existing.session_id == session_id:
                return existing
            self._bindings.mark_closed(existing.binding_id, reason="session_rotated")
        n = next(self._refs)
        ref = CmuxSurfaceRef(workspace_uuid=f"ws-{n}", surface_uuid=f"sf-{n}")
        bound = self._bindings.bind_lead(
            project_key=str(identity["project_key"]),
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=str(identity["profile_alias"]),
            ref=ref,
        )
        if self.registers_channel:
            # Simulates the sidecar registering on the hermes-control
            # channel the moment the seat's pane comes up.
            insert_active_registration(
                self._database,
                session_id=session_id,
                project_key=str(identity["project_key"]),
                cell_id=cell_id,
                profile_alias=str(identity["profile_alias"]),
            )
            if self.establishes_trust:
                # Simulates ChannelTrustConfirmer pinning the exact
                # replacement anchor (rebind carry-forward, or a
                # captured replacement after visible confirmation) the
                # moment the seat comes up -- what INFRA-263 requires
                # before rotation ever reports complete.
                insert_active_trust_anchor(
                    self._database,
                    session_id=session_id,
                    workspace_uuid=ref.workspace_uuid,
                    surface_uuid=ref.surface_uuid,
                    cell_id=cell_id,
                    profile_alias=str(identity["profile_alias"]),
                    canonical_entry_path=self._trust_canonical_entry_path,
                )
        return bound

    async def stage(self, **identity: object) -> object:
        """Mirror ``CmuxLeadSeater.stage``: the replacement's seat is the
        REAL write-ahead residual binding beside the still-active
        incumbent; the transfer promotes it and only then is the
        incumbent's workspace closed (:meth:`close_retired`)."""

        self.calls.append(dict(identity))
        if self.fail_next:
            self.fail_next = False
            raise RuntimeError("cmux seat activation crashed")
        cell_id = str(identity["cell_id"])
        session_id = str(identity["session_id"])
        existing = self._bindings.lead_seat_for(cell_id, session_id)
        if existing is not None:
            return existing
        if self._bindings.active_lead(cell_id) is None:
            # Nothing to overlap: seated directly, as production does
            # (one recorded call, like the real seater).
            self.calls.pop()
            return await self.ensure(**identity)
        n = next(self._refs)
        ref = CmuxSurfaceRef(workspace_uuid=f"ws-{n}", surface_uuid=f"sf-{n}")
        intent = self._bindings.record_intent(
            project_key=str(identity["project_key"]),
            cell_id=cell_id,
            session_id=session_id,
            profile_alias=str(identity["profile_alias"]),
        )
        staged = self._bindings.bind_intent(intent.intent_id, ref=ref)
        self._register(identity, cell_id, session_id, ref)
        return staged

    async def close_retired(self, retired: object) -> bool:
        binding_id = str(retired.binding_id)
        self._bindings.mark_closed(binding_id, reason="takeover_retired")
        self.close_retired_calls.append(binding_id)
        return True

    async def retire_failed_seat(
        self, *, cell_id: str, session_id: str, reason: str
    ) -> bool:
        """Mirror ``CmuxLeadSeater.retire_failed_seat`` (INFRA-579 S6): close
        every still-open lead row of exactly this replacement session."""

        self.retire_failed_seat_calls.append((cell_id, session_id, reason))
        if self.retire_hook is not None:
            hook, self.retire_hook = self.retire_hook, None
            await hook()
        for row in self._bindings.lead_rows_for_session(cell_id, session_id):
            self._bindings.mark_closed(row.binding_id, reason=reason)
        return True

    async def relabel_promoted(self, binding: object) -> None:
        """No-op default (the seater protocol now requires this
        method); ``_RelabelingRecordingSeater`` below overrides it for
        tests that actually assert on the relabel call."""

    def _register(
        self,
        identity: dict[str, object],
        cell_id: str,
        session_id: str,
        ref: CmuxSurfaceRef,
    ) -> None:
        if not self.registers_channel:
            return
        insert_active_registration(
            self._database,
            session_id=session_id,
            project_key=str(identity["project_key"]),
            cell_id=cell_id,
            profile_alias=str(identity["profile_alias"]),
        )
        if self.establishes_trust:
            insert_active_trust_anchor(
                self._database,
                session_id=session_id,
                workspace_uuid=ref.workspace_uuid,
                surface_uuid=ref.surface_uuid,
                cell_id=cell_id,
                profile_alias=str(identity["profile_alias"]),
                canonical_entry_path=self._trust_canonical_entry_path,
            )


class LaunchRecordingSeater(RecordingSeater):
    """A :class:`RecordingSeater` that additionally records the SAME
    no-synchronous-pid managed launch row ``_activate_lead_seat`` would
    (INFRA-263 reopened): exactly once per genuinely fresh bind (never
    on an idempotent re-``ensure`` of an already-bound replacement),
    at the cmux seat binding's generation the bind just wrote -- so
    ``LeadRotation._associate_seat_pid`` has a real NULL-pid row to
    find, matching what ``newest_launch`` sees in production."""

    async def ensure(self, **identity: object) -> object:
        cell_id = str(identity["cell_id"])
        session_id = str(identity["session_id"])
        existing = self._bindings.active_lead(cell_id)
        fresh_bind = existing is None or existing.session_id != session_id
        bound = await super().ensure(**identity)
        if fresh_bind:
            # Reviewer correction a5f141c2 packet 1: production
            # (``_activate_lead_seat``) records the managed launch under
            # the cmux SEAT binding's generation -- never the worker-role
            # generation, which diverges after reseating.
            generation = int(
                self._database.execute(
                    "SELECT generation FROM cmux_surface_bindings "
                    "WHERE role = 'lead' AND cell_id = ? AND state = 'active'",
                    (cell_id,),
                ).fetchone()["generation"]
            )
            record_managed_launch(
                self._database,
                cell_id=cell_id,
                session_id=session_id,
                generation=generation,
                settings_sha256=None,
                env={},
            )
        return bound

    async def stage(self, **identity: object) -> object:
        cell_id = str(identity["cell_id"])
        session_id = str(identity["session_id"])
        staged = await super().stage(**identity)
        generation = int(staged.generation)
        # INFRA-302: ``RecordingSeater.stage()`` itself falls back to
        # ``self.ensure()`` when there is no incumbent to overlap --
        # which, on THIS class, already records its own managed launch
        # for a genuinely fresh bind. Deciding freshness from a durable
        # POST-check (was a launch already recorded for the binding
        # ``stage()`` actually returned, at ITS generation) rather than
        # a pre-check made before delegating is what keeps this
        # idempotent regardless of which path ``stage()`` took --
        # mirroring the real ``CmuxLeadSeater.stage``, which must itself
        # reuse an existing staged binding/launch rather than double it.
        if (
            newest_launch(
                self._database,
                cell_id=cell_id,
                session_id=session_id,
                generation=generation,
            )
            is None
        ):
            record_managed_launch(
                self._database,
                cell_id=cell_id,
                session_id=session_id,
                generation=generation,
                settings_sha256=None,
                env={},
            )
        return staged


class ProbeAttributingSurfaces:
    """Fake cmux per-surface process attribution (INFRA-319, C09 round
    3): every surface bound in the requested workspace reports the root
    the wrapped probe most recently answered, or nothing. ``owned``
    overrides that with an explicit pid list -- the shape of a surface
    running an UNRELATED process while a matching root exists elsewhere
    on the host."""

    def __init__(
        self,
        database: Database,
        probe: Callable[[str], object | None],
        *,
        owned: list[int] | None = None,
    ) -> None:
        self._database = database
        self._probe = probe
        self.owned = owned
        self.last: object | None = None
        self.calls: list[str] = []

    def probe(self, session_id: str) -> object | None:
        root = self._probe(session_id)
        self.last = root
        return root

    async def __call__(self, workspace_uuid: str) -> tuple[CmuxSurfaceProcesses, ...]:
        self.calls.append(workspace_uuid)
        if self.owned is not None:
            pids = tuple(self.owned)
        else:
            pid = getattr(self.last, "pid", None)
            pids = (int(pid),) if isinstance(pid, int) and pid > 0 else ()
        rows = self._database.execute(
            "SELECT surface_uuid FROM cmux_surface_bindings WHERE workspace_uuid = ?",
            (workspace_uuid,),
        ).fetchall()
        return tuple(
            CmuxSurfaceProcesses(
                pane_uuid="pane",
                surface_uuid=str(row["surface_uuid"]),
                process_names=tuple("claude" for _ in pids),
                process_ids=pids,
            )
            for row in rows
        )


class RecordingSeatRootProbe:
    """Fake ``seat_root_probe`` (INFRA-263 reopened) -- records every
    session_id it is asked about and returns a canned live root's pid,
    ``None`` (no single live root yet), or raises (an ambiguous
    probe), exactly the three shapes
    ``LeadRotation._associate_seat_pid`` treats distinctly."""

    def __init__(
        self,
        *,
        pid: int | None = None,
        raises: Exception | None = None,
    ) -> None:
        self._pid = pid
        self._raises = raises
        self.calls: list[str] = []

    def set_pid(self, pid: int | None) -> None:
        self._pid = pid
        self._raises = None

    def __call__(self, session_id: str) -> object | None:
        self.calls.append(session_id)
        if self._raises is not None:
            raise self._raises
        if self._pid is None:
            return None
        return _FakeSeatRoot(pid=self._pid)


class _FakeSeatRoot:
    """Minimal stand-in for ``process_identity``'s live-root record --
    ``_associate_seat_pid`` reads only ``.pid`` off it."""

    def __init__(self, *, pid: int) -> None:
        self.pid = pid


def make_worktree_state(
    *,
    dirty: bool = False,
    head: str = "deadbeef",
    origin_head: str = "deadbeef",
    head_is_integration_ancestor: bool = False,
    head_message: str = "",
) -> WorktreeState:
    return WorktreeState(
        branch="feature/infra-197",
        head=head,
        origin_head=origin_head,
        dirty=dirty,
        head_is_integration_ancestor=head_is_integration_ancestor,
        head_message=head_message,
    )


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def queue(database: Database) -> QueueService:
    return QueueService(database, EventStore(database), {"demo"})


@pytest.fixture
def registry(tmp_path: Path) -> ProfileRegistry:
    path = tmp_path / "profiles.yaml"
    path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {tmp_path / '.claude-max-a'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {tmp_path / '.claude-max-b'}\n"
        "  - alias: max-c\n"
        f"    config_dir: {tmp_path / '.claude-max-c'}\n"
        "  - alias: max-d\n"
        f"    config_dir: {tmp_path / '.claude-max-d'}\n",
        encoding="utf-8",
    )
    return ProfileRegistry.load(path)


@pytest.fixture
def profiles(registry: ProfileRegistry) -> ProfilePool:
    pool = ProfilePool(registry, now=lambda: NOW)
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=NOW,
            )
        )
    return pool


@pytest.fixture
def runner() -> RecordingRunner:
    return RecordingRunner()


class CountingHandoffs(HandoffService):
    """The real service, plus an acknowledgement-call counter so tests can
    assert recovery performs ZERO additional acknowledgement calls."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.acknowledge_calls = 0

    def acknowledge(self, *args: object, **kwargs: object) -> object:  # type: ignore[override]
        self.acknowledge_calls += 1
        return super().acknowledge(*args, **kwargs)  # type: ignore[arg-type]


@pytest.fixture
def handoffs(database: Database) -> CountingHandoffs:
    counter = iter(range(1, 1000))
    return CountingHandoffs(
        database,
        handoff_ids=lambda: f"handoff-{next(counter)}",
        now=lambda: NOW,
    )


@pytest.fixture
def cells(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    tmp_path: Path,
) -> ProjectCellService:
    runner.database = database
    return ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: NOW,
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
    )


@pytest.fixture
def bindings(database: Database) -> CmuxSurfaceBindings:
    counter = iter(range(1, 1000))
    return CmuxSurfaceBindings(
        database=database,
        events=EventStore(database),
        now=lambda: NOW,
        ids=lambda: f"binding-{next(counter)}",
    )


@pytest.fixture
def seater(bindings: CmuxSurfaceBindings, database: Database) -> RecordingSeater:
    return RecordingSeater(bindings, database)


def make_rotation(
    database: Database,
    handoffs: HandoffService,
    cells: ProjectCellService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    *,
    worktree: WorktreeState | None = None,
    worktree_state: Callable[[str], WorktreeState] | None = None,
    registration_wait_seconds: float = 0,
    capped_lane_checkpoint: Callable[[str, str], object] | None = None,
    seat_root_probe: Callable[[str], object | None] | None = None,
    seat_surface_processes: Callable[[str], Awaitable[Iterable[object]]] | None = None,
) -> LeadRotation:
    state = worktree or make_worktree_state()
    probe = seat_root_probe
    if probe is not None and seat_surface_processes is None:
        # INFRA-319 (C09 round 3): by default the fake seat's surface
        # OWNS whatever root the probe answers, exactly as cmux reports a
        # process it launched; a test proving the opposite wires its own
        # ``seat_surface_processes``.
        attributing = ProbeAttributingSurfaces(database, probe)
        probe = attributing.probe
        seat_surface_processes = attributing
    return LeadRotation(
        database=database,
        handoffs=handoffs,
        cells=cells,
        bindings=bindings,
        seater=seater,
        worktree_state=worktree_state or (lambda project_key: state),
        registration_wait_seconds=registration_wait_seconds,
        capped_lane_checkpoint=capped_lane_checkpoint,
        seat_root_probe=probe,
        seat_surface_processes=seat_surface_processes,
    )


def admit(queue: QueueService, issue_id: str) -> None:
    queue.admit(
        AdmissionRequest(
            issue_id=issue_id,
            project_key="demo",
            linear_priority=1,
            admitted_by="operator",
            instruction_id=f"chat-{issue_id}",
        )
    )


def submit_handoff(
    handoffs: HandoffService,
    *,
    branch: str = "feature/infra-197",
    commits: list[str] | None = None,
) -> str:
    """Submit a handoff document whose ``branch``/``commits`` match
    ``make_worktree_state()``'s default (branch ``feature/infra-197``,
    head ``deadbeef``) unless overridden — so this stays the "fresh"
    shape for the staleness gate (INFRA-184) in every test that does not
    explicitly want a stale one."""

    document = HandoffDocument(
        cell_id="cell-demo",
        objective="Finish INFRA-197 packet P1",
        status="ready to rotate",
        decisions=["compose from existing primitives"],
        branch=branch,
        commits=commits or ["deadbeef"],
        pull_request="https://example.invalid/pr/1",
        modified_files=["src/hermes_orchestrator/lead_rotation.py"],
        tests=[HandoffTest(command="pytest", outcome="passed")],
        blockers=[],
        remaining_steps=["seat the replacement"],
        commands=["pytest"],
        environment_notes=["none"],
        risks=[],
        next_action="run the seat phase",
    )
    return handoffs.submit(document).handoff_id


def submit_derived_handoff(
    handoffs: HandoffService,
    *,
    issue_id: str = "ENG-9",
    issue_state: str,
    branch: str = "feature/infra-197",
    head: str = "deadbeef",
    next_action: str = "run the seat phase",
) -> str:
    """Submit a handoff through the REAL ``derived_handoff_document``
    producer (the shape rotate-lead sees in production), so its
    ``status`` line is genuinely ``"issue {id} is {state}; ..."`` —
    :func:`submit_handoff`'s hand-authored ``status="ready to rotate"``
    never parses, and only a document built this way can exercise the
    staleness gate's issue criterion (INFRA-184 correction)."""

    document = derived_handoff_document(
        cell_id="cell-demo",
        project_key="demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        issue_id=issue_id,
        issue_state=issue_state,
        branch=branch,
        head=head,
        decisions=["derived"],
        caveats=[],
        risks=[],
        next_action=next_action,
    )
    return handoffs.submit(document).handoff_id


async def start_cell(cells: ProjectCellService, queue: QueueService) -> None:
    admit(queue, "ENG-9")
    result = await cells.dispatch("ENG-9")
    assert result.status == "working"


def insert_live_reseat(
    database: Database,
    *,
    cell_id: str,
    state: str,
    reseat_id: str = "reseat-1",
    project_key: str = "demo",
) -> None:
    """Insert a ``failed_launch_reseats`` row directly (Sol f43f4cad
    finding P3): exercises ``LeadRotation``'s reciprocal admission/claim
    guard against the durable row the reseat module itself would leave
    behind, without driving the reseat module. Only ``cell_id``, ``state``
    and ``reseat_id`` vary across tests -- every other NOT NULL column is
    a fixed, unrelated placeholder value."""

    now = NOW.isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO failed_launch_reseats("
            "reseat_id, project_key, cell_id, issue_id, "
            "incumbent_session_id, incumbent_profile_alias, "
            "incumbent_generation, replacement_session_id, "
            "replacement_profile_alias, assignment_id, state, "
            "created_at, updated_at"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                reseat_id,
                project_key,
                cell_id,
                "ENG-999",
                "11111111-1111-4111-8111-999999999999",
                "max-y",
                1,
                "22222222-2222-4222-8222-999999999999",
                "max-z",
                "assignment-999",
                state,
                now,
                now,
            ),
        )


@pytest.mark.asyncio
async def test_no_submitted_handoff_blocks_precondition(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    await start_cell(cells, queue)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert report.handoff_id is None
    assert "handoff" in (report.failure or "").lower()
    assert seater.calls == []


@pytest.mark.asyncio
async def test_dirty_worktree_blocks_precondition(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(dirty=True),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert "uncommitted" in (report.failure or "")
    assert seater.calls == []


@pytest.mark.asyncio
async def test_head_behind_origin_blocks_precondition(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(head="local1", origin_head="origin1"),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert "origin" in (report.failure or "").lower()
    assert seater.calls == []


@pytest.mark.asyncio
async def test_zero_work_head_is_integration_ancestor_passes_precondition(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """A leased seat with no remote issue branch (``origin_head == ""``)
    whose HEAD is a proven ancestor of the fetched integration head
    proves zero implementation delta — the gate must let it proceed
    past the worktree precondition rather than refuse for an unpushed
    head. The producer maps BOTH "HEAD is strictly behind the
    integration head" (generation 97's clean, older-integration-based
    worktree) and "HEAD exactly equals the integration head" (the
    trivial ancestor case) to ``head_is_integration_ancestor=True``, so
    this one case covers both."""
    await start_cell(cells, queue)
    # commits[0] matches the zero-work worktree's HEAD, so the staleness
    # gate (INFRA-184) reads this as fresh, not stale.
    handoff_id = submit_handoff(handoffs, commits=["integration1"])
    runner.emit_handoff_ack = True
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(
            head="integration1", origin_head="", head_is_integration_ancestor=True
        ),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.handoff_id == handoff_id


@pytest.mark.asyncio
async def test_zero_work_head_not_integration_ancestor_blocks(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """No remote issue branch, but local HEAD is NOT a proven ancestor
    of the fetched integration head — either it carries unpushed local
    implementation commits (which are never ancestors of
    ``origin/HEAD``), or the ancestor probe itself could not prove the
    relationship. Either way this is not the zero-work shape, so the
    strict refusal still applies."""
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(
            head="local1", origin_head="", head_is_integration_ancestor=False
        ),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert "origin" in (report.failure or "").lower()
    assert seater.calls == []


@pytest.mark.asyncio
async def test_remote_issue_branch_present_still_blocks_despite_ancestor_proof(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """A remote issue branch exists but disagrees with local HEAD: the
    zero-work exception only ever applies when ``origin_head == ""``,
    so this keeps today's strict refusal verbatim regardless of the
    ancestor proof."""
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(
            head="local1",
            origin_head="origin1",
            head_is_integration_ancestor=True,
        ),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert "origin" in (report.failure or "").lower()
    assert seater.calls == []


@pytest.mark.asyncio
async def test_dirty_zero_work_shaped_worktree_still_blocks_precondition(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """The dirty check runs before the zero-work exception is even
    considered: uncommitted changes refuse rotation even when the rest
    of the state otherwise matches the zero-work shape."""
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(
            dirty=True,
            head="integration1",
            origin_head="",
            head_is_integration_ancestor=True,
        ),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert "uncommitted" in (report.failure or "")
    assert seater.calls == []


def append_handoff_required(
    database: Database,
    *,
    cell_id: str = "cell-demo",
    reason: str,
    session_id: str,
) -> None:
    """Append a durable ``project_cell.handoff_required`` event exactly
    as ``cells._require_handoff`` does (same event type, same
    ``{"reason", "session_id"}`` payload shape), so
    ``LeadRotation._incumbent_provider_capped`` reads genuine evidence."""

    from hermes_orchestrator.events import EventInput, EventStore

    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="project_cell.handoff_required",
                aggregate_type="project_cell",
                aggregate_id=cell_id,
                payload={"reason": reason, "session_id": session_id},
            ),
        )


def count_capped_lane_checkpoint_events(
    database: Database, *, cell_id: str = "cell-demo"
) -> int:
    row = database.execute(
        "SELECT COUNT(*) AS n FROM events "
        "WHERE event_type = 'lead_rotation.capped_lane_checkpointed' "
        "AND aggregate_type = 'project_cell' AND aggregate_id = ?",
        (cell_id,),
    ).fetchone()
    return int(row["n"])


def capped_lane_checkpoint_event_shapes(
    database: Database, *, cell_id: str = "cell-demo"
) -> list[str]:
    """The ``shape`` recorded on every ``capped_lane_checkpointed`` event
    for ``cell_id``, oldest first."""

    rows = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'lead_rotation.capped_lane_checkpointed' "
        "AND aggregate_type = 'project_cell' AND aggregate_id = ? "
        "ORDER BY sequence ASC",
        (cell_id,),
    ).fetchall()
    return [str(json.loads(str(row["payload_json"]))["shape"]) for row in rows]


def append_provider_limit_seat_report(
    database: Database,
    *,
    cell_id: str = "cell-demo",
    session_id: str,
    profile_alias: str = "max-a",
    limit_kind: str = "monthly_spend",
) -> None:
    """Append a durable ``provider.limit`` "seat_report" event exactly as
    ``cells.report_provider_limit`` does (same event type, same
    ``{"phase", "profile_alias", "session_id", "limit_kind", "resets_at"}``
    payload shape), so ``LeadRotation._incumbent_provider_capped``'s D3
    seat-report proof reads genuine evidence."""

    from hermes_orchestrator.events import EventInput, EventStore

    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="provider.limit",
                aggregate_type="project_cell",
                aggregate_id=cell_id,
                payload={
                    "phase": "seat_report",
                    "profile_alias": profile_alias,
                    "session_id": session_id,
                    "limit_kind": limit_kind,
                    "resets_at": None,
                },
            ),
        )


@pytest.mark.asyncio
async def test_dirty_lane_of_a_provider_capped_incumbent_is_checkpointed_then_rotates(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Live defect (2026-09-04): a provider-capped incumbent can no
    longer commit its own dirty implementation. When the newest
    ``project_cell.handoff_required`` evidence proves THIS incumbent
    session was capped by the provider itself (a
    ``subscription_limit`` family reason), the dirty-worktree
    precondition takes one mechanical checkpoint through the injected
    callable and, once the worktree is proven clean again, proceeds
    exactly like the ordinary happy path -- no new rotation protocol."""
    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    append_handoff_required(
        database,
        reason="subscription_limit:monthly_spend",
        session_id=str(SESSION_ID),
    )

    calls = {"n": 0}

    def worktree_state(project_key: str) -> WorktreeState:
        calls["n"] += 1
        return make_worktree_state(dirty=calls["n"] == 1)

    checkpointed: list[str] = []

    def capped_lane_checkpoint(cell_id: str, incumbent_session: str) -> str:
        checkpointed.append(cell_id)
        return "wtck-1"

    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree_state=worktree_state,
        capped_lane_checkpoint=capped_lane_checkpoint,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.handoff_id == handoff_id
    assert checkpointed == ["cell-demo"]
    assert count_capped_lane_checkpoint_events(database) == 1


@pytest.mark.asyncio
async def test_dirty_lane_without_a_provider_cap_keeps_the_refusal(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """A dirty lane whose newest handoff_required reason is an ordinary
    context rotation (never a provider cap) must never trigger the
    mechanical checkpoint -- the existing refusal stays byte-identical
    and the checkpoint callable is never invoked."""
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    append_handoff_required(
        database,
        reason="context_rotation",
        session_id=str(SESSION_ID),
    )
    checkpointed: list[str] = []
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(dirty=True),
        capped_lane_checkpoint=lambda cell_id, incumbent_session: (
            checkpointed.append(cell_id)
        ),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert (
        report.failure == "project worktree has uncommitted changes; rotation refused"
    )
    assert checkpointed == []
    assert count_capped_lane_checkpoint_events(database) == 0


@pytest.mark.asyncio
async def test_capped_lane_checkpoint_failure_refuses_with_its_reason(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """A checkpoint that raises must refuse at the precondition with a
    failure naming both the mechanical nature of the attempt and the
    underlying error -- never a crash, and never a silent fall-through
    to the generic dirty-worktree text alone."""
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    append_handoff_required(
        database,
        reason="subscription_limit",
        session_id=str(SESSION_ID),
    )

    def capped_lane_checkpoint(cell_id: str, incumbent_session: str) -> object:
        raise RuntimeError("push rejected")

    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(dirty=True),
        capped_lane_checkpoint=capped_lane_checkpoint,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert "could not be checkpointed mechanically" in (report.failure or "")
    assert "push rejected" in (report.failure or "")
    assert count_capped_lane_checkpoint_events(database) == 0


@pytest.mark.asyncio
async def test_capped_lane_still_dirty_after_checkpoint_keeps_the_refusal(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """The checkpoint itself can succeed and the worktree can still be
    dirty afterwards (e.g. a partial commit, or new changes appearing
    concurrently) -- the gate must fall through to the existing
    refusal rather than proceeding, and must have run the checkpoint
    exactly once, never retried."""
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    append_handoff_required(
        database,
        reason="subscription_limit:monthly_spend",
        session_id=str(SESSION_ID),
    )
    checkpointed: list[str] = []

    def capped_lane_checkpoint(cell_id: str, incumbent_session: str) -> str:
        checkpointed.append(cell_id)
        return "wtck-1"

    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(dirty=True),  # every call stays dirty
        capped_lane_checkpoint=capped_lane_checkpoint,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert (
        report.failure == "project worktree has uncommitted changes; rotation refused"
    )
    assert checkpointed == ["cell-demo"]
    assert count_capped_lane_checkpoint_events(database) == 1


@pytest.mark.asyncio
async def test_capped_predicate_fails_closed_on_session_mismatch(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """A durable provider-cap event recorded against a DIFFERENT session
    (a stale cap left over from a since-rotated incumbent) must never
    authorize a mechanical checkpoint of the current incumbent's lane
    -- the predicate fails closed on any session mismatch."""
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    append_handoff_required(
        database,
        reason="subscription_limit:monthly_spend",
        session_id=str(REPLACEMENT_SESSION),  # not the incumbent (SESSION_ID)
    )
    checkpointed: list[str] = []
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(dirty=True),
        capped_lane_checkpoint=lambda cell_id, incumbent_session: (
            checkpointed.append(cell_id)
        ),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert (
        report.failure == "project worktree has uncommitted changes; rotation refused"
    )
    assert checkpointed == []
    assert count_capped_lane_checkpoint_events(database) == 0


@pytest.mark.asyncio
async def test_clean_unpushed_wip_checkpoint_of_a_capped_lane_is_retried_not_recommitted(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol correction (INFRA-180 packet C2): ``WorktreeCustodian.
    checkpoint`` commits BEFORE it pushes. If that push crashes, the
    NEXT rotation sees a CLEAN tree whose HEAD already carries this
    seat's own WIP commit -- exactly the shape the custodian's own
    repeat-safe retry recognizes (re-push, re-record, never a second
    commit). The finding: the current failure test raised without ever
    creating that local WIP commit, so the retry path was unreachable
    and the capped lane stuck forever.

    This test drives the REAL causal state transitions a crashed
    checkpoint leaves behind: rotation 1's checkpoint callable commits
    (mutating shared worktree state) then raises on push, and rotation
    2's callable -- invoked again on the resulting clean-but-unpushed
    tree -- pushes the SAME commit without creating another one."""
    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs, commits=["wip1"])
    runner.emit_handoff_ack = True
    append_handoff_required(
        database,
        reason="subscription_limit:monthly_spend",
        session_id=str(SESSION_ID),
    )

    wip_message = WIP_MESSAGE_TEMPLATE.format(issue="ENG-9")
    state = {
        "head": "deadbeef",
        "origin_head": "deadbeef",
        "dirty": True,
        "head_message": "",
    }
    commit_calls = {"n": 0}
    push_calls = {"n": 0}

    def worktree_state(project_key: str) -> WorktreeState:
        return make_worktree_state(
            dirty=state["dirty"],
            head=state["head"],
            origin_head=state["origin_head"],
            head_message=state["head_message"],
        )

    def capped_lane_checkpoint(cell_id: str, incumbent_session: str) -> str:
        if commit_calls["n"] == 0:
            # The custodian's checkpoint: commit lands locally, THEN
            # the push crashes -- the tree is clean, but unpushed.
            commit_calls["n"] += 1
            state["head"] = "wip1"
            state["head_message"] = wip_message
            state["dirty"] = False
            raise RuntimeError("push rejected")
        # The repeat-safe retry: a clean tree whose HEAD already IS
        # this issue's WIP commit is recognized, never recommitted --
        # only the push (and the durable record) is repeated.
        push_calls["n"] += 1
        state["origin_head"] = state["head"]
        return f"wtck-{push_calls['n']}@{state['head']}"

    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree_state=worktree_state,
        capped_lane_checkpoint=capped_lane_checkpoint,
    )

    first = await rotation.rotate("cell-demo")

    assert first.ok is False
    assert first.phase == "precondition"
    assert "could not be checkpointed mechanically" in (first.failure or "")
    assert "push rejected" in (first.failure or "")
    assert commit_calls["n"] == 1
    assert state["head"] == "wip1"
    assert state["head_message"] == wip_message
    assert count_capped_lane_checkpoint_events(database) == 0

    second = await rotation.rotate("cell-demo")

    assert commit_calls["n"] == 1  # never recommitted
    assert push_calls["n"] == 1  # retried exactly once
    assert state["head"] == "wip1"  # same commit sha, unchanged
    assert second.ok is True
    assert second.phase == "complete"
    assert second.handoff_id == handoff_id
    assert capped_lane_checkpoint_event_shapes(database) == ["clean_wip_retry"]


@pytest.mark.asyncio
async def test_unrelated_clean_unpushed_commit_is_never_auto_pushed_by_capped_lane_recovery(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """A clean, unpushed HEAD whose commit message is NOT this seat's
    WIP checkpoint (some ordinary local commit, capped incumbent and
    checkpoint callable notwithstanding) must keep the existing strict
    HEAD/origin refusal byte-identical -- the recovery shape is never
    generalized into auto-pushing an unrelated commit."""
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    append_handoff_required(
        database,
        reason="subscription_limit:monthly_spend",
        session_id=str(SESSION_ID),
    )
    checkpointed: list[str] = []
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(
            head="local1",
            origin_head="origin1",
            head_message="feat: something else",
        ),
        capped_lane_checkpoint=lambda cell_id, incumbent_session: (
            checkpointed.append(cell_id)
        ),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert report.failure == (
        "project HEAD does not match the pushed origin branch head; "
        "push before rotating"
    )
    assert checkpointed == []
    assert count_capped_lane_checkpoint_events(database) == 0


@pytest.mark.asyncio
async def test_clean_unpushed_wip_commit_without_a_provider_cap_keeps_the_refusal(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """A clean, unpushed HEAD carrying exactly this seat's WIP commit
    message is still refused when the incumbent is NOT proven
    provider-capped (no ``subscription_limit`` ``handoff_required``
    evidence) -- the recovery shape requires the SAME proof the dirty
    path already demands, never the WIP message alone."""
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    # Deliberately no append_handoff_required(...) call: no durable
    # provider-cap evidence exists for this incumbent at all.
    checkpointed: list[str] = []
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(
            head="wip1",
            origin_head="deadbeef",
            head_message=WIP_MESSAGE_TEMPLATE.format(issue="ENG-9"),
        ),
        capped_lane_checkpoint=lambda cell_id, incumbent_session: (
            checkpointed.append(cell_id)
        ),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert report.failure == (
        "project HEAD does not match the pushed origin branch head; "
        "push before rotating"
    )
    assert checkpointed == []
    assert count_capped_lane_checkpoint_events(database) == 0


@pytest.mark.asyncio
async def test_happy_path_runs_ack_transfer_and_seat_in_order(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Also exercises the INFRA-184 staleness gate's fresh path: the
    submitted handoff's branch/HEAD match the current worktree and the
    issue is still in-progress, so rotation proceeds exactly as before —
    a matching submitted handoff is never treated as stale."""
    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.cell_id == "cell-demo"
    assert report.handoff_id == handoff_id
    assert report.replacement_session == str(REPLACEMENT_SESSION)
    assert report.profile == "max-b"
    assert report.binding_id is not None

    # dispatch's own start only: INFRA-302 selects and seats the
    # replacement through a visible cmux takeover, never a headless
    # first turn, so the lead runner is never invoked for the rotation.
    assert runner.start_count == 1
    assert runner.retired_sessions == [SESSION_ID]
    acknowledged = handoffs.get(handoff_id)
    assert acknowledged.state == "acknowledged"
    # Sol b4b545f3 P2: the selected identities became durable with the
    # acknowledgement, so a crash from here on is recoverable.
    assert acknowledged.replacement_session_id == REPLACEMENT_SESSION
    assert acknowledged.replacement_profile_alias == "max-b"
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(REPLACEMENT_SESSION)

    [call] = seater.calls
    assert call["project_key"] == "demo"
    assert call["cell_id"] == "cell-demo"
    assert call["session_id"] == str(REPLACEMENT_SESSION)
    assert call["profile_alias"] == "max-b"
    assert call["classic_command"] == classic_resume_command(
        str(REPLACEMENT_SESSION), resume=False
    )
    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    assert binding.session_id == str(REPLACEMENT_SESSION)


@pytest.mark.asyncio
async def test_refuses_new_rotation_while_system_wound_down(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """INFRA-330: a NEW rotation refuses zero-write while execution is
    held, and proceeds once the operator explicitly resumes -- exactly
    the happy path above."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    events = EventStore(database)
    request_wind_down(database, events=events, actor="operator", reason="test off")

    def _counts() -> tuple[int, int, int, int]:
        return (
            int(database.scalar("SELECT count(*) FROM rotation_queue") or 0),
            int(database.scalar("SELECT count(*) FROM worker_bindings") or 0),
            int(
                database.scalar("SELECT count(*) FROM cmux_surface_bindings") or 0
            ),
            int(
                database.scalar(
                    "SELECT count(*) FROM channel_registrations"
                )
                or 0
            ),
        )

    before = _counts()
    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "system_held"
    assert report.handoff_id == handoff_id
    assert "winding_down" in (report.failure or "")
    assert seater.calls == []
    assert _counts() == before

    request_resume(database, events=events, actor="operator", reason="test on")
    # The dispatch fixture leaves its own pending Linear external effect
    # (the fake project-update adapter never settles it) -- unrelated to
    # this rotation gate, so settle it directly for ``complete_resume``
    # to reopen admission, mirroring the real adapter's own completion.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE external_effects SET state = 'completed' "
            "WHERE state = 'pending'"
        )
    complete_resume(database, events=events)

    resumed = await rotation.rotate("cell-demo")
    assert resumed.ok is True
    assert resumed.phase == "complete"
    assert resumed.handoff_id == handoff_id
    [call] = seater.calls
    assert call["cell_id"] == "cell-demo"


@pytest.mark.asyncio
async def test_transfer_phase_propagates_rotation_blocked(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    profiles: ProfilePool,
) -> None:
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    for alias in ("max-b", "max-c", "max-d"):
        profiles.record_health(
            ProfileHealth(
                profile_alias=alias, eligible=False, reason="down", last_checked_at=NOW
            )
        )
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    # INFRA-302: no free subscription holds the queue head durably
    # rather than failing the transfer terminally.
    assert report.phase == "waiting_for_capacity"
    assert "healthy profile" in (report.failure or "")
    assert seater.calls == []


@pytest.mark.asyncio
async def test_rotation_admission_defers_while_reseat_staged(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol f43f4cad finding P3, required test (a): a live
    ``failed_launch_reseats`` row for ANOTHER cell blocks THIS cell's
    rotation at admission -- ``waiting_for_reseat``, nothing launched --
    and, critically, leaves NO ``rotation_queue`` row behind for it, so
    the reseat's own ``ROTATION_BUSY`` check (``SELECT 1 FROM
    rotation_queue``) stays clear and the reseat can still finish."""
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    insert_live_reseat(database, cell_id="cell-other", state="staged")
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "waiting_for_reseat"
    assert seater.calls == []
    assert (
        database.execute(
            "SELECT 1 FROM rotation_queue WHERE cell_id = 'cell-demo'"
        ).fetchone()
        is None
    )
    # The reseat's own admission boundary reads exactly this: an empty
    # queue never refuses it as busy.
    assert (
        database.execute("SELECT 1 FROM rotation_queue LIMIT 1").fetchone() is None
    )


@pytest.mark.asyncio
async def test_rotation_claim_defers_while_account_switch_in_progress(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """INFRA-370: a cell with an unfinished ``AccountSwitch`` (a
    journaled ``account_switch.begun`` with no later
    ``account_switch.completed``) is not rotatable -- the smallest
    read-side check ``LeadRotation._claim_attempt`` adds via
    ``account_switch.open_switch_for_cell``, the same leaf-module read
    ``cells.py``'s dispatch admission gate also consults."""

    from hermes_orchestrator.events import EventInput, EventStore

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="account_switch.begun",
                aggregate_type="account_switch",
                aggregate_id="switch-in-flight",
                payload={
                    "cell_id": "cell-demo",
                    "session_id": str(SESSION_ID),
                    "worker_generation": 1,
                    "source_alias": "max-a",
                    "destination_alias": "max-b",
                    "nonce": "test-nonce",
                },
            ),
        )
    rotation = make_rotation(database, handoffs, cells, bindings, seater)
    events_before = int(database.scalar("SELECT count(*) FROM events"))

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "claim"
    assert "switch-in-flight" in (report.failure or "")
    # Sol correction da84180a packet 2: the claim transaction's own
    # re-check names the EXACT switch identity and writes nothing -- no
    # ``lead_rotation.attempt`` claim is journaled behind the refusal.
    assert f"session {SESSION_ID}" in (report.failure or "")
    assert "worker generation 1" in (report.failure or "")
    assert int(database.scalar("SELECT count(*) FROM events")) == events_before
    assert seater.calls == []


def test_remove_cell_from_queue_in_is_the_owned_primitive(
    database: Database,
) -> None:
    """``lead_rotation.remove_cell_from_queue_in`` is the ONE owned
    primitive INFRA-370's ``AccountSwitch.bind`` uses to clear a
    completed switch's rotation-queue row instead of a raw ``DELETE``
    outside this module -- idempotent, and scoped to exactly the given
    ``cell_id``."""

    from hermes_orchestrator.lead_rotation import remove_cell_from_queue_in

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue(cell_id, handoff_id) VALUES (?, NULL)",
            ("cell-demo",),
        )
        connection.execute(
            "INSERT INTO rotation_queue(cell_id, handoff_id) VALUES (?, NULL)",
            ("cell-other",),
        )
        remove_cell_from_queue_in(connection, "cell-demo")
        # Idempotent: removing again (nothing left) does not raise.
        remove_cell_from_queue_in(connection, "cell-demo")

    remaining = [
        str(row["cell_id"])
        for row in database.execute("SELECT cell_id FROM rotation_queue").fetchall()
    ]
    assert remaining == ["cell-other"]


@pytest.mark.asyncio
async def test_rotation_admits_once_reseat_completed(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol f43f4cad finding P3, required test (b): once the reseat row
    is ``completed``, the same rotation admits normally and becomes
    head -- proceeding all the way to a genuine ``complete`` report."""
    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    insert_live_reseat(database, cell_id="cell-other", state="completed")
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.handoff_id == handoff_id
    assert seater.calls != []


@pytest.mark.asyncio
async def test_rotation_admits_with_abandoned_reseat(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol f43f4cad finding P3, required test (c): an ``abandoned``
    reseat row never defers a rotation either -- only ``staged`` and
    ``transferred`` are "live"."""
    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    insert_live_reseat(database, cell_id="cell-other", state="abandoned")
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.handoff_id == handoff_id


@pytest.mark.asyncio
async def test_rotation_claim_defers_when_reseat_stages_after_admission(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol f43f4cad finding P3, required test (d): this cell is admitted
    to the queue head with no reseat live yet -- but one stages for
    another cell in the window between admission and the head-claim
    transaction (simulated through the injectable ``worktree_state``
    seam, read after admission and before the claim). The claim path
    re-reads ``failed_launch_reseats`` inside its own transaction and
    defers too: ``waiting_for_reseat``, nothing launched, and the head
    item is RETAINED (not released) so the daemon retries it in place."""
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    staged = {"done": False}

    def worktree_state_staging_reseat(project_key: str) -> WorktreeState:
        if not staged["done"]:
            staged["done"] = True
            insert_live_reseat(database, cell_id="cell-other", state="staged")
        return make_worktree_state()

    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree_state=worktree_state_staging_reseat,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "waiting_for_reseat"
    assert seater.calls == []
    assert (
        database.execute(
            "SELECT 1 FROM rotation_queue WHERE cell_id = 'cell-demo'"
        ).fetchone()
        is not None
    )
    assert (
        database.scalar(
            "SELECT waiting_since FROM rotation_queue WHERE cell_id = 'cell-demo'"
        )
        is not None
    )


def _insert_queue_row(
    database: Database, *, cell_id: str = "cell-demo", handoff_id: str = "handoff-1"
) -> None:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue (cell_id, handoff_id) VALUES (?, ?)",
            (cell_id, handoff_id),
        )


def _append_ownership_event(
    database: Database,
    *,
    event_type: str,
    handoff_id: str = "handoff-1",
    cell_id: str = "cell-demo",
    claim_token: str = "tok-1",
    occurred_at: datetime,
) -> None:
    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type=event_type,
                aggregate_type="handoff",
                aggregate_id=handoff_id,
                payload={"cell_id": cell_id, "claim_token": claim_token},
                occurred_at=occurred_at.isoformat(),
            ),
        )


def test_live_rotation_owner_in_returns_owning_cell_for_a_live_claim(
    database: Database,
) -> None:
    """Sol f43f4cad follow-up: ``live_rotation_owner_in`` reads the SAME
    "still owned" rule ``LeadRotation._claim_attempt`` uses to refuse a
    foreign live claim -- a queue row bound to a handoff with a fresh,
    unclosed, unyielded ownership claim names its cell_id."""

    _insert_queue_row(database, cell_id="cell-demo", handoff_id="handoff-1")
    _append_ownership_event(
        database,
        event_type="lead_rotation.attempt",
        handoff_id="handoff-1",
        cell_id="cell-demo",
        occurred_at=NOW,
    )

    with database.transaction() as connection:
        owner = live_rotation_owner_in(connection, now=NOW)

    assert owner == "cell-demo"


def test_live_rotation_owner_in_expired_claim_returns_none(
    database: Database,
) -> None:
    """A queue row whose bound handoff's newest claim aged past the
    liveness bound (default 360s = 60s registration wait + 300s margin,
    never renewed) is not a live owner."""

    _insert_queue_row(database, cell_id="cell-demo", handoff_id="handoff-1")
    _append_ownership_event(
        database,
        event_type="lead_rotation.attempt",
        handoff_id="handoff-1",
        cell_id="cell-demo",
        occurred_at=NOW - timedelta(seconds=1000),
    )

    with database.transaction() as connection:
        owner = live_rotation_owner_in(connection, now=NOW)

    assert owner is None


def test_live_rotation_owner_in_closed_by_completion_returns_none(
    database: Database,
) -> None:
    """A queue row whose bound handoff's claim was already closed by a
    LATER ``lead_rotation.completed`` never owns the slot, no matter how
    fresh the claim itself was."""

    events = EventStore(database)
    _insert_queue_row(database, cell_id="cell-demo", handoff_id="handoff-1")
    _append_ownership_event(
        database,
        event_type="lead_rotation.attempt",
        handoff_id="handoff-1",
        cell_id="cell-demo",
        occurred_at=NOW,
    )
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="lead_rotation.completed",
                aggregate_type="handoff",
                aggregate_id="handoff-1",
                payload={"outcome": "complete"},
                occurred_at=NOW.isoformat(),
            ),
        )

    with database.transaction() as connection:
        owner = live_rotation_owner_in(connection, now=NOW)

    assert owner is None


def test_live_rotation_owner_in_no_rows_returns_none(database: Database) -> None:
    """An empty ``rotation_queue`` (nothing ever admitted, or a cell
    merely parked with no bound handoff yet) owns nothing."""

    with database.transaction() as connection:
        owner = live_rotation_owner_in(connection, now=NOW)

    assert owner is None


def test_live_rotation_owner_in_never_writes(database: Database) -> None:
    """Pure read: a live-claim lookup leaves every row exactly as it
    found it -- no event appended, no queue row touched -- so a caller
    (the failed-launch reseat's own admission transaction) can compose
    it into its own transaction without side effects."""

    _insert_queue_row(database, cell_id="cell-demo", handoff_id="handoff-1")
    _append_ownership_event(
        database,
        event_type="lead_rotation.attempt",
        handoff_id="handoff-1",
        cell_id="cell-demo",
        occurred_at=NOW,
    )
    before_events = database.scalar("SELECT COUNT(*) FROM events")
    before_queue = database.execute(
        "SELECT cell_id, handoff_id, position, waiting_since FROM rotation_queue"
    ).fetchall()

    with database.transaction() as connection:
        owner = live_rotation_owner_in(connection, now=NOW)
        # Called twice, inside and outside an already-open transaction,
        # to prove neither call appends anything of its own.
        assert live_rotation_owner_in(connection, now=NOW) == owner

    after_events = database.scalar("SELECT COUNT(*) FROM events")
    after_queue = database.execute(
        "SELECT cell_id, handoff_id, position, waiting_since FROM rotation_queue"
    ).fetchall()

    assert owner == "cell-demo"
    assert after_events == before_events
    assert [dict(row) for row in after_queue] == [dict(row) for row in before_queue]


@pytest.mark.asyncio
async def test_resume_after_crash_handoff_acknowledged_cell_not_yet_rotated(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """A prior run durably acknowledged the handoff (persisting the selected
    replacement session AND profile) but crashed before cells.rotate ever
    committed its transactional transfer: cell.session_id is still the
    incumbent. Recovery reconstructs the persisted identities and completes
    the transfer with ZERO additional runner or acknowledgement calls
    (Sol correction b4b545f3 packet 2, required test 1)."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    handoffs.acknowledge(
        handoff_id,
        REPLACEMENT_SESSION,
        "Run the failing test and finish INFRA-197.",
        profile_alias="max-b",
    )
    assert runner.start_count == 1  # only the initial dispatch so far
    ack_calls_after_durable = handoffs.acknowledge_calls
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.replacement_session == str(REPLACEMENT_SESSION)
    assert report.profile == "max-b"
    # ZERO additional runner or acknowledgement calls during recovery.
    assert runner.start_count == 1
    assert runner.resume_count == 0
    assert handoffs.acknowledge_calls == ack_calls_after_durable
    assert runner.retired_sessions == [SESSION_ID]
    assert len(seater.calls) == 1
    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    assert binding.session_id == str(REPLACEMENT_SESSION)
    assert database.scalar(
        "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "max-b"


@pytest.mark.asyncio
async def test_recovery_preserves_the_originally_selected_profile(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: CountingHandoffs,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
    profiles: ProfilePool,
) -> None:
    """Sol b4b545f3 P2, required test 2: recovery must complete with the
    profile persisted at acknowledgement even when current availability and
    selection ordering have changed since — a fresh selection today would
    pick max-b and would refuse the now-ineligible max-c."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    handoffs.acknowledge(
        handoff_id,
        REPLACEMENT_SESSION,
        "Run the failing test and finish INFRA-197.",
        profile_alias="max-c",
    )
    # Availability changed after the durable selection.
    profiles.record_health(
        ProfileHealth(
            profile_alias="max-c",
            eligible=False,
            reason="auth probe failed after selection",
            last_checked_at=NOW,
        )
    )
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.profile == "max-c"
    assert report.replacement_session == str(REPLACEMENT_SESSION)
    assert runner.start_count == 1  # no reselection turn, no new runner call
    assert database.scalar(
        "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "max-c"
    assert database.scalar(
        "SELECT profile_alias FROM profile_leases WHERE project_key = 'demo'"
    ) == "max-c"


@pytest.mark.asyncio
async def test_repeated_recovery_produces_one_replacement_and_one_execution(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: CountingHandoffs,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol b4b545f3 P2, required test 3: repeated recovery across the
    acknowledgement, transfer, and seating boundaries yields exactly one
    replacement lead and one effective handoff execution."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    # Boundary 1: acknowledgement is durable, transfer never ran.
    handoffs.acknowledge(
        handoff_id,
        REPLACEMENT_SESSION,
        "Run the failing test and finish INFRA-197.",
        profile_alias="max-b",
    )
    ack_calls_after_durable = handoffs.acknowledge_calls
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    # Boundary 2: the visible takeover seat fails to stage; the transfer
    # itself never runs (INFRA-302: the seat is staged and proven BEFORE
    # the cell transfer commits), so the cell still names the incumbent.
    seater.fail_next = True
    first = await rotation.rotate("cell-demo")
    assert first.ok is False
    assert first.phase == "seat"
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)

    # Boundary 3: recovery completes seating. A further call is a NEW
    # rotation request; the consumed handoff never satisfies it — the
    # rotation files the fresh-handoff request and reports awaiting
    # instead of transferring anything (Sol 3c1651df / 52d15493).
    second = await rotation.rotate("cell-demo")
    assert second.ok is True
    assert second.phase == "complete"
    third = await rotation.rotate("cell-demo")
    assert third.ok is False
    assert third.phase == "awaiting_handoff"
    assert third.failure is None
    assert third.request_id is not None

    # One replacement lead, one effective handoff execution.
    assert runner.start_count == 1  # the initial dispatch only
    assert handoffs.acknowledge_calls == ack_calls_after_durable
    assert runner.retired_sessions == [SESSION_ID]
    assert database.scalar(
        "SELECT count(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1
    lease_rows = database.execute(
        "SELECT profile_alias, project_key FROM profile_leases"
    ).fetchall()
    assert [
        (str(row["profile_alias"]), str(row["project_key"])) for row in lease_rows
    ] == [("max-b", "demo")]
    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    assert binding.session_id == str(REPLACEMENT_SESSION)


@pytest.mark.asyncio
async def test_resume_after_crash_cell_rotated_seat_still_incumbent(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """A prior run completed cells.rotate() in full (the transactional
    transfer committed) but crashed before the seat phase: the incumbent
    session's seat is still active. Only the seat phase may run."""

    await start_cell(cells, queue)
    bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    journal_rotation_attempt(database, handoff_id)
    cells.prepare_takeover("cell-demo", handoff_id)
    rotated = await cells.rotate("cell-demo", handoff_id)
    assert rotated.session_id == REPLACEMENT_SESSION
    start_count_after_transfer = runner.start_count
    # 28fdca75 packet 3: post-transfer seating is an owned effect too. The
    # crashed run never yielded, so its claim is recovered only once it
    # has aged past the liveness bound -- exactly like the pre-transfer
    # window (see test_aged_claim_from_a_crashed_winner_still_rotates).
    backdate_rotation_attempts(database, seconds=3600.0)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.replacement_session == str(REPLACEMENT_SESSION)
    # No second ack turn / transfer: cells.rotate() was not invoked again.
    assert runner.start_count == start_count_after_transfer
    assert len(seater.calls) == 1
    incumbent_binding = bindings.get("binding-1")
    assert incumbent_binding.state == "closed"
    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert active.session_id == str(REPLACEMENT_SESSION)


@pytest.mark.asyncio
async def test_completed_rotation_handoff_never_satisfies_a_new_request(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol 3c1651df: after a rotation reports ``complete``, its handoff is
    consumed. A later rotate-lead call is a NEW request: nothing may
    transfer off the stale handoff — and instead of a terminal operator
    instruction the rotation files the fresh durable handoff request and
    reports awaiting (Sol 52d15493)."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    first = await rotation.rotate("cell-demo")
    assert first.ok is True
    assert first.phase == "complete"
    start_count_after_first = runner.start_count
    calls_after_first = len(seater.calls)

    second = await rotation.rotate("cell-demo")

    assert second.ok is False
    assert second.phase == "awaiting_handoff"
    assert second.failure is None
    assert second.request_id is not None
    # INFRA-269: a completion delivered in the foreground journals no
    # pending marker, so this rerun is a new request, never a retry.
    assert rotation_event_count(database, "lead_rotation.pending") == 0
    # Nothing moved: no second ack turn, lease, or seat activation.
    assert runner.start_count == start_count_after_first
    assert len(seater.calls) == calls_after_first
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(REPLACEMENT_SESSION)


@pytest.mark.asyncio
async def test_pre_journal_stale_handoff_fails_closed(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """The live-defect shape itself: an acknowledged handoff whose
    replacement already equals the durable incumbent, with NO journaled
    attempt (it predates the attempt journal — e.g. handoff c194833f).
    rotate-lead must not report ok and must not transfer off the stale
    handoff; it files the fresh-handoff request and reports awaiting
    (Sol 52d15493)."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    handoffs.acknowledge(
        handoff_id,
        SESSION_ID,
        "stale: replacement is the incumbent",
        profile_alias="max-a",
    )
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "awaiting_handoff"
    assert report.failure is None
    assert report.request_id is not None
    assert runner.start_count == 1  # only the initial dispatch
    assert seater.calls == []
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)


def journal_rotation_attempt(database: Database, handoff_id: str) -> None:
    """Lay down the write-ahead ``lead_rotation.attempt`` a crashed real
    run would have journaled before its transactional transfer."""

    from hermes_orchestrator.events import EventInput, EventStore

    events = EventStore(database)
    with database.transaction() as connection:
        events.append(
            connection,
            EventInput(
                event_type="lead_rotation.attempt",
                aggregate_type="handoff",
                aggregate_id=handoff_id,
                payload={"cell_id": "cell-demo"},
            ),
        )


def null_out_replacement_profile(database: Database, handoff_id: str) -> None:
    """Regress an acknowledged row to its migration-era shape: rows
    acknowledged before migration 0051 carry no replacement profile."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE handoffs SET replacement_profile_alias = NULL "
            "WHERE handoff_id = ?",
            (handoff_id,),
        )


@pytest.mark.asyncio
async def test_legacy_acknowledged_handoff_without_profile_makes_zero_runner_calls(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: CountingHandoffs,
    runner: RecordingRunner,
) -> None:
    """Sol f0a5a403 P1, required test 1: an acknowledged handoff whose
    replacement_profile_alias is NULL (migration-era row) must fail closed
    with an actionable backfill message — never repeat selection and
    acknowledgement by relaunching a lead."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    handoffs.acknowledge(
        handoff_id,
        REPLACEMENT_SESSION,
        "Run the failing test and finish INFRA-197.",
        profile_alias="max-b",
    )
    null_out_replacement_profile(database, handoff_id)
    ack_calls_after_durable = handoffs.acknowledge_calls
    assert runner.start_count == 1  # only the initial dispatch so far

    with pytest.raises(RotationBlocked, match="re-acknowledg"):
        await cells.rotate("cell-demo", handoff_id)

    # ZERO runner calls: no relaunch, no resume, no retirement.
    assert runner.start_count == 1
    assert runner.resume_count == 0
    assert runner.retired_sessions == []
    assert handoffs.acknowledge_calls == ack_calls_after_durable
    # The cell is untouched: still the incumbent session and profile.
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    assert database.scalar(
        "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "max-a"


@pytest.mark.asyncio
async def test_legacy_acknowledged_handoff_reserves_no_capacity_and_moves_no_lease(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: CountingHandoffs,
    profiles: ProfilePool,
) -> None:
    """Sol f0a5a403 P1, required test 2: the same legacy row must produce
    zero replacement-profile reservations and zero lease changes."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    handoffs.acknowledge(
        handoff_id,
        REPLACEMENT_SESSION,
        "Run the failing test and finish INFRA-197.",
        profile_alias="max-b",
    )
    null_out_replacement_profile(database, handoff_id)
    reserve_calls: list[tuple[str, str]] = []
    original_reserve = profiles.reserve_replacement

    def counting_reserve(project_key: str, exclude_alias: str) -> object:
        reserve_calls.append((project_key, exclude_alias))
        return original_reserve(project_key, exclude_alias)

    profiles.reserve_replacement = counting_reserve  # type: ignore[method-assign]

    with pytest.raises(RotationBlocked):
        await cells.rotate("cell-demo", handoff_id)

    assert reserve_calls == []
    lease_rows = database.execute(
        "SELECT profile_alias, project_key FROM profile_leases"
    ).fetchall()
    assert [
        (str(row["profile_alias"]), str(row["project_key"])) for row in lease_rows
    ] == [("max-a", "demo")]
    assert profiles.acquire("demo").profile_alias == "max-a"


@pytest.mark.asyncio
async def test_fully_identified_acknowledged_handoff_still_recovers_without_relaunch(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: CountingHandoffs,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol f0a5a403 P1, required test 3: an acknowledged handoff with BOTH
    persisted identities keeps the direct transfer-and-seating recovery
    path — zero relaunches, exactly one seat activation."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    handoffs.acknowledge(
        handoff_id,
        REPLACEMENT_SESSION,
        "Run the failing test and finish INFRA-197.",
        profile_alias="max-b",
    )
    ack_calls_after_durable = handoffs.acknowledge_calls
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.replacement_session == str(REPLACEMENT_SESSION)
    assert report.profile == "max-b"
    assert runner.start_count == 1  # the initial dispatch only — no relaunch
    assert runner.resume_count == 0
    assert handoffs.acknowledge_calls == ack_calls_after_durable
    assert runner.retired_sessions == [SESSION_ID]
    assert len(seater.calls) == 1
    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    assert binding.session_id == str(REPLACEMENT_SESSION)
    assert database.scalar(
        "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "max-b"


@pytest.mark.asyncio
async def test_completion_report_names_the_pinned_trust_outcome(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """INFRA-263: a rotation reports the exact-replacement-seat trust
    outcome once seating is attempted -- ``"rebound"`` for an
    already-proven anchor carried forward to this seat's exact identity
    (unchanged content), the normal automatic path."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.trust == "rebound"
    assert report.trust_receipt is None


@pytest.mark.asyncio
async def test_rotation_refuses_channel_trust_and_rerun_completes_exactly_once_once_pinned(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """INFRA-263: a replacement seat that registers on the hermes-control
    channel but whose exact channel-trust anchor is not yet pinned is
    reported ``ok=False`` at ``phase="channel_trust"`` -- never
    ``complete`` -- naming the receipt an operator must resolve, and
    ``lead_rotation.completed`` is deliberately not journaled: the seat
    stays bound and recoverable, and the PRIOR (incumbent) session's own
    anchor is left completely untouched (requirement 5). Once the exact
    anchor is pinned, a rerun re-enters the same idempotent path and
    completes exactly once."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    # The incumbent seat's own proven anchor -- must survive a rotation
    # whose replacement trust never resolves.
    incumbent_anchor_id = insert_active_trust_anchor(
        database,
        session_id=str(SESSION_ID),
        workspace_uuid="ws-incumbent",
        surface_uuid="sf-incumbent",
    )
    seater = RecordingSeater(bindings, database, establishes_trust=False)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, registration_wait_seconds=0
    )
    control = ControlOperations(database, events=EventStore(database))
    receipt = control.record(
        kind="channel.approval_required",
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        result={
            "first_failure": "canonical_path",
            "session_id": str(REPLACEMENT_SESSION),
            "stale_anchor_id": incumbent_anchor_id,
        },
        reason=(
            "CHANNEL CONFIRMATION REQUIRED: canonical_path check did not "
            "match the trusted anchor"
        ),
    )

    first = await rotation.rotate("cell-demo")

    assert first.ok is False
    assert first.phase == "channel_trust"
    assert first.trust == "confirmation_required"
    assert first.trust_receipt == receipt.operation_id
    assert str(REPLACEMENT_SESSION) in (first.failure or "")
    assert "cell-demo" in (first.failure or "")
    assert rotation_event_count(database, "lead_rotation.completed") == 0
    # The seat itself is bound and recoverable, never retired or closed.
    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    assert binding.session_id == str(REPLACEMENT_SESSION)
    # The incumbent's own anchor is left completely untouched.
    assert database.execute(
        "SELECT state FROM channel_trust_anchors WHERE anchor_id = ?",
        (incumbent_anchor_id,),
    ).fetchone()["state"] == "active"

    insert_active_trust_anchor(
        database,
        session_id=str(REPLACEMENT_SESSION),
        workspace_uuid=binding.workspace_uuid,
        surface_uuid=binding.surface_uuid,
        event_type="channel_trust_anchor.captured",
    )

    second = await rotation.rotate("cell-demo")

    assert second.ok is True
    assert second.phase == "complete"
    assert second.trust == "captured"
    assert second.binding_id == first.binding_id
    assert rotation_event_count(database, "lead_rotation.completed") == 1
    assert handoffs.get(handoff_id).state == "acknowledged"


@pytest.mark.asyncio
async def test_replacement_without_channel_registration_blocks_until_it_lands(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """INFRA-207: a seat with no active hermes-control registration is
    reported blocked (never complete); transfer, handoff, and the bound
    seat are untouched, and a rerun after the registration lands
    completes idempotently with no extra seater calls or runner starts."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = RecordingSeater(bindings, database, registers_channel=False)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    first = await rotation.rotate("cell-demo")

    assert first.ok is False
    assert first.phase == "channel_registration"
    assert first.cell_id == "cell-demo"
    assert first.handoff_id == handoff_id
    assert first.replacement_session == str(REPLACEMENT_SESSION)
    assert first.profile == "max-b"
    assert first.binding_id is not None
    assert str(REPLACEMENT_SESSION) in (first.failure or "")
    # INFRA-302: the visible seat is staged and proven BEFORE the cell
    # transfer commits, so the cell still names the incumbent while the
    # registration is pending.
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    assert handoffs.get(handoff_id).state == "acknowledged"
    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    assert binding.session_id == str(REPLACEMENT_SESSION)
    assert binding.binding_id == first.binding_id
    calls_after_first = len(seater.calls)
    start_count_after_first = runner.start_count

    insert_active_registration(database, session_id=str(REPLACEMENT_SESSION))
    insert_active_trust_anchor(
        database,
        session_id=str(REPLACEMENT_SESSION),
        workspace_uuid=binding.workspace_uuid,
        surface_uuid=binding.surface_uuid,
    )
    second = await rotation.rotate("cell-demo")

    assert second.ok is True
    assert second.phase == "complete"
    assert second.binding_id == first.binding_id
    assert len(seater.calls) == calls_after_first + 1
    assert runner.start_count == start_count_after_first


# -- atomic rotation attempt claim (Sol 524a38ed finding 3) ---------------


def rotation_event_count(database: Database, event_type: str) -> int:
    return int(
        database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = ?", (event_type,)
        )
    )


def backdate_rotation_attempts(database: Database, *, seconds: float) -> None:
    """Age every journaled rotation attempt past the claim-age bound, as
    if its claimant crashed long ago."""

    stamp = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE events SET occurred_at = ? "
            "WHERE event_type = 'lead_rotation.attempt'",
            (stamp,),
        )


class CountingCells:
    """Duck-typed pass-through over the real cell service that can stall
    exactly one transfer between the atomic claim and ``cells.rotate``,
    so a test deterministically interleaves a second rotate-lead while
    the first durably holds the journaled claim."""

    def __init__(self, inner: ProjectCellService) -> None:
        self._inner = inner
        self.rotate_calls = 0
        self.stall_next = False
        self.release = asyncio.Event()

    async def rotate(self, cell_id: str, handoff_id: str, **kwargs: object) -> object:
        self.rotate_calls += 1
        if self.stall_next:
            self.stall_next = False
            await self.release.wait()
        return await self._inner.rotate(cell_id, handoff_id, **kwargs)

    def __getattr__(self, name: str) -> object:
        # INFRA-302: LeadRotation calls ``prepare_takeover`` (and
        # ``rotation_cwd``) on ``self._cells`` before ``rotate`` is ever
        # reached; forward every other attribute to the real service so
        # this stall fake stays a faithful stand-in rather than an
        # ``AttributeError`` a polling test loop would wait on forever.
        return getattr(self._inner, name)


class StallThenRefuseCells(CountingCells):
    """A :class:`CountingCells` whose stalled FIRST call, once released,
    refuses the transfer commit itself (``RotationBlocked``) instead of
    forwarding to the real ``rotate`` -- models a transfer refused for
    reasons the staged identities never explain (e.g. a permit consumed
    elsewhere), distinct from the seat/acknowledgement-shaped failures
    exercised elsewhere. Every later call forwards to the real service
    unchanged, so a subsequent retry can genuinely succeed."""

    def __init__(self, inner: ProjectCellService, *, refusal: str) -> None:
        super().__init__(inner)
        self._refusal = refusal

    async def rotate(self, cell_id: str, handoff_id: str, **kwargs: object) -> object:
        self.rotate_calls += 1
        if self.stall_next:
            self.stall_next = False
            await self.release.wait()
            raise RotationBlocked(self._refusal)
        return await self._inner.rotate(cell_id, handoff_id, **kwargs)


@pytest.mark.asyncio
async def test_concurrent_rotations_one_claim_one_launch_loser_fails_closed(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol 524a38ed finding 3, required test 5: two concurrent
    rotate-lead calls over one handoff produce exactly one claim, one
    transfer, and one completion.

    Merger correction ec3302f2 packet 7 (INFRA-302 operator
    correction): the exclusive ``_claim_attempt`` gate guards the WHOLE
    rotation, including resuming an in-flight visible takeover whose
    owning invocation has never yet yielded control (see
    ``LeadRotation._owner_yielded``). A second caller arriving
    AFTER the replacement is durably selected and staged but BEFORE the
    transfer commits -- as here, where the stall is deliberately placed
    just ahead of it -- is a duplicate racing the still-unstalled
    owner: refused at phase "claim", side-effect free, exactly like a
    duplicate arriving before selection. Only once the owner itself
    returns does its claim close (on completion) and the cell show the
    replacement."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    winner_cells = CountingCells(cells)
    winner_cells.stall_next = True
    winner = make_rotation(database, handoffs, winner_cells, bindings, seater)
    loser_cells = CountingCells(cells)
    loser_seater = RecordingSeater(bindings, database)
    loser = make_rotation(
        database, handoffs, loser_cells, bindings, loser_seater
    )

    task = asyncio.create_task(winner.rotate("cell-demo"))
    while winner_cells.rotate_calls == 0:
        await asyncio.sleep(0)
    # The winner already durably selected and acknowledged the
    # replacement, staged its visible seat, and proved it -- exactly
    # one claim exists -- and now stalls just ahead of the cell
    # transfer commit.
    assert rotation_event_count(database, "lead_rotation.attempt") == 1

    second = await loser.rotate("cell-demo")

    # The second caller is refused at phase "claim": it never touches
    # the seater or the cell transfer at all.
    assert second.ok is False
    assert second.phase == "claim"
    assert loser_cells.rotate_calls == 0
    assert loser_seater.calls == []
    assert rotation_event_count(database, "lead_rotation.attempt") == 1
    assert rotation_event_count(database, "lead_rotation.completed") == 0
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)

    winner_cells.release.set()
    report = await task

    # The winner's own ``cells.rotate`` call is the one that physically
    # commits the transfer, since it was the sole owner throughout.
    assert report.ok is True
    assert report.phase == "complete"
    assert report.replacement_session == str(REPLACEMENT_SESSION)
    # One claim, one transfer, one completion, one staged seat — total.
    assert rotation_event_count(database, "lead_rotation.attempt") == 1
    assert rotation_event_count(database, "lead_rotation.completed") == 1
    assert winner_cells.rotate_calls == 1
    assert len(seater.calls) == 1
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(REPLACEMENT_SESSION)


@pytest.mark.asyncio
async def test_a_live_claim_blocks_a_new_request_until_it_ages(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """An open attempt YOUNGER than the claim-age bound presumes a live
    claimant: a competing rotate-lead fails closed — no transfer, no
    launch, no second attempt journaled."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    journal_rotation_attempt(database, handoff_id)  # fresh: presumed live
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "claim"
    assert "rotation attempt already in progress" in (report.failure or "")
    assert seater.calls == []
    assert runner.start_count == 1  # the initial dispatch only
    assert rotation_event_count(database, "lead_rotation.attempt") == 1
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)


@pytest.mark.asyncio
async def test_aged_claim_from_a_crashed_winner_still_rotates(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Crash-resume survives the claim: the winner journaled its attempt
    and died before the transfer committed. A retry past the expiry
    bound presumes the claimant dead and adopts ownership through the
    atomic takeover CAS (Sol 04d013b0 finding 4) — exactly one takeover
    event references the expired claim, never a second attempt — then
    completes the rotation."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    journal_rotation_attempt(database, handoff_id)
    backdate_rotation_attempts(database, seconds=3600.0)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.replacement_session == str(REPLACEMENT_SESSION)
    # Takeover, not duplication: one attempt, one takeover, one close.
    assert rotation_event_count(database, "lead_rotation.attempt") == 1
    assert rotation_event_count(database, "lead_rotation.takeover") == 1
    assert rotation_event_count(database, "lead_rotation.completed") == 1
    assert len(seater.calls) == 1
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(REPLACEMENT_SESSION)


@pytest.mark.asyncio
async def test_concurrent_rotations_take_exactly_one_capped_lane_checkpoint(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol D2 (INFRA-180 packet rework): the checkpoint mutation runs
    behind the exclusive rotation claim, before the replacement is ever
    selected -- so two concurrent ``rotate()`` calls over one
    provider-capped, dirty lane produce exactly one checkpoint call and
    exactly one ``lead_rotation.capped_lane_checkpointed`` event, no
    matter how the later transfer race resolves.

    Merger correction ec3302f2 packet 7 (INFRA-302 operator
    correction): by the time this test's stall window opens (just
    ahead of the cell transfer commit, as ``CountingCells`` requires),
    the winner has already durably selected and acknowledged the
    replacement and staged+proven its visible seat -- the checkpoint
    itself ran earlier, strictly inside the claim/precondition gate.
    The second caller is therefore refused at phase "claim" (the
    winner's own still-unstalled transfer commit is a live owner, not a
    yielded one -- see
    ``test_concurrent_rotations_one_claim_one_launch_loser_fails_closed``
    for that mechanics), and in particular never touches the checkpoint
    callable a second time."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    append_handoff_required(
        database,
        reason="subscription_limit:monthly_spend",
        session_id=str(SESSION_ID),
    )

    # A shared mutable flag the checkpoint callable itself flips on
    # success -- exactly one call can ever observe ``dirty is True`` and
    # take the checkpoint shape's claim, mirroring the real custodian
    # (a mechanical git commit/push actually clears the worktree).
    state = {"dirty": True}

    def worktree_state(project_key: str) -> WorktreeState:
        return make_worktree_state(dirty=state["dirty"])

    checkpointed: list[tuple[str, str]] = []

    def capped_lane_checkpoint(cell_id: str, incumbent_session: str) -> str:
        checkpointed.append((cell_id, incumbent_session))
        state["dirty"] = False
        return "wtck-1"

    winner_cells = CountingCells(cells)
    winner_cells.stall_next = True
    winner = make_rotation(
        database,
        handoffs,
        winner_cells,
        bindings,
        seater,
        worktree_state=worktree_state,
        capped_lane_checkpoint=capped_lane_checkpoint,
    )
    loser_cells = CountingCells(cells)
    loser_seater = RecordingSeater(bindings, database)
    loser = make_rotation(
        database,
        handoffs,
        loser_cells,
        bindings,
        loser_seater,
        worktree_state=worktree_state,
        capped_lane_checkpoint=capped_lane_checkpoint,
    )

    task = asyncio.create_task(winner.rotate("cell-demo"))
    while winner_cells.rotate_calls == 0:
        await asyncio.sleep(0)
    # The winner's checkpoint already ran (it happens BEFORE
    # cells.rotate is ever called) and its claim is still open, stalled
    # just ahead of the transactional transfer.
    assert checkpointed == [("cell-demo", str(SESSION_ID))]
    assert count_capped_lane_checkpoint_events(database) == 1

    second = await loser.rotate("cell-demo")

    # The second caller is refused at phase "claim": it never touches
    # the seater, the cell transfer, or the checkpoint callable again.
    assert second.ok is False
    assert second.phase == "claim"
    assert loser_cells.rotate_calls == 0
    assert loser_seater.calls == []
    assert checkpointed == [("cell-demo", str(SESSION_ID))]
    assert count_capped_lane_checkpoint_events(database) == 1

    winner_cells.release.set()
    report = await task

    # The winner's own ``cells.rotate`` call is the one that physically
    # commits the transfer, since it was the sole owner throughout.
    assert report.ok is True
    assert report.phase == "complete"
    # Total, across both concurrent callers: one checkpoint call, one
    # checkpoint event.
    assert checkpointed == [("cell-demo", str(SESSION_ID))]
    assert count_capped_lane_checkpoint_events(database) == 1


@pytest.mark.asyncio
async def test_capped_lane_checkpoint_refuses_a_sol_owned_or_rebound_lane(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """Sol D2: the checkpoint callable's own fail-closed proof (the CLI
    callback re-verifying the cell row still binds the incumbent AND the
    seat's lane lease is Fable-owned and live, before it ever git-adds
    anything) is simulated here by a double that raises. LeadRotation
    must treat that exactly like any other mechanical checkpoint
    failure -- blocked at the precondition, naming both the mechanical
    nature of the refusal and the underlying reason, no checkpoint
    event -- AND must close the claim it acquired before invoking the
    callable, so a Sol-owned/rebound lane never leaves the next rotation
    wrongly refused at phase "claim" until the claim ages out."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    append_handoff_required(
        database,
        reason="subscription_limit:monthly_spend",
        session_id=str(SESSION_ID),
    )

    def capped_lane_checkpoint(cell_id: str, incumbent_session: str) -> object:
        raise ValueError("lane is Sol-owned")

    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(dirty=True),
        capped_lane_checkpoint=capped_lane_checkpoint,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert "could not be checkpointed mechanically" in (report.failure or "")
    assert "Sol-owned" in (report.failure or "")
    assert count_capped_lane_checkpoint_events(database) == 0

    # The claim opened before the checkpoint callable ran was closed on
    # this same refusal -- a fresh rotate() is refused at "precondition"
    # (the same still-Sol-owned checkpoint) again, never at "claim" with
    # a live-owner message the now-closed attempt could never justify.
    again = await rotation.rotate("cell-demo")

    assert again.ok is False
    assert again.phase == "precondition"
    assert "could not be checkpointed mechanically" in (again.failure or "")


@pytest.mark.asyncio
async def test_checkpoint_callable_receives_the_incumbent_session(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """The callable contract is ``checkpoint(cell_id, incumbent_session)``
    -- assert the double actually receives the incumbent SESSION id (not
    the profile, not ``None``), so a CLI callback verifying "the cell row
    still binds this session" has the fact it needs."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    append_handoff_required(
        database,
        reason="subscription_limit:monthly_spend",
        session_id=str(SESSION_ID),
    )

    calls = {"n": 0}

    def worktree_state(project_key: str) -> WorktreeState:
        calls["n"] += 1
        return make_worktree_state(dirty=calls["n"] == 1)

    received: list[tuple[str, str]] = []

    def capped_lane_checkpoint(cell_id: str, incumbent_session: str) -> str:
        received.append((cell_id, incumbent_session))
        return "wtck-1"

    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree_state=worktree_state,
        capped_lane_checkpoint=capped_lane_checkpoint,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert received == [("cell-demo", str(SESSION_ID))]


@pytest.mark.asyncio
async def test_current_session_seat_report_makes_capped_recovery_eligible_after_a_context_handoff(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol D3: ``cells.report_provider_limit`` skips appending a fresh
    ``project_cell.handoff_required`` event when the cell is ALREADY
    ``handoff_required`` (e.g. for an earlier, unrelated context/stall
    handoff) -- so the newest ``handoff_required`` event alone can stay
    stuck on that earlier non-cap reason forever, even after the
    monthly-spend limit is durably observed. The newest ``provider.limit``
    "seat_report" event for THIS incumbent must alone be sufficient
    proof: append a ``context_rotation`` handoff_required for the
    incumbent, then its ``provider.limit`` seat_report -- the dirty lane
    is checkpointed and rotation proceeds exactly as the ordinary capped
    path does."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    append_handoff_required(
        database,
        reason="context_rotation",
        session_id=str(SESSION_ID),
    )
    append_provider_limit_seat_report(database, session_id=str(SESSION_ID))

    calls = {"n": 0}

    def worktree_state(project_key: str) -> WorktreeState:
        calls["n"] += 1
        return make_worktree_state(dirty=calls["n"] == 1)

    checkpointed: list[str] = []

    def capped_lane_checkpoint(cell_id: str, incumbent_session: str) -> str:
        checkpointed.append(cell_id)
        return "wtck-1"

    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree_state=worktree_state,
        capped_lane_checkpoint=capped_lane_checkpoint,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert checkpointed == ["cell-demo"]
    assert count_capped_lane_checkpoint_events(database) == 1


@pytest.mark.asyncio
async def test_current_session_fable_seat_report_makes_capped_recovery_eligible_after_a_context_handoff(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """INFRA-302: the D3 seat-report proof accepts a ``limit_kind ==
    "fable"`` seat_report exactly like a ``"monthly_spend"`` one -- both
    are durable capacity families ``cells.report_provider_limit`` can
    append through the classic-seat path."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    append_handoff_required(
        database,
        reason="context_rotation",
        session_id=str(SESSION_ID),
    )
    append_provider_limit_seat_report(
        database, session_id=str(SESSION_ID), limit_kind="fable"
    )

    calls = {"n": 0}

    def worktree_state(project_key: str) -> WorktreeState:
        calls["n"] += 1
        return make_worktree_state(dirty=calls["n"] == 1)

    checkpointed: list[str] = []

    def capped_lane_checkpoint(cell_id: str, incumbent_session: str) -> str:
        checkpointed.append(cell_id)
        return "wtck-1"

    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree_state=worktree_state,
        capped_lane_checkpoint=capped_lane_checkpoint,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert checkpointed == ["cell-demo"]
    assert count_capped_lane_checkpoint_events(database) == 1


@pytest.mark.asyncio
async def test_current_session_session_kind_seat_report_never_authorizes_capped_recovery(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """A ``limit_kind == "session"`` seat_report names no durable
    capacity family -- unlike ``"fable"`` and ``"monthly_spend"``, the D3
    proof must fail closed on it even for the exact current incumbent
    session."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    append_handoff_required(
        database,
        reason="context_rotation",
        session_id=str(SESSION_ID),
    )
    append_provider_limit_seat_report(
        database, session_id=str(SESSION_ID), limit_kind="session"
    )
    checkpointed: list[str] = []
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(dirty=True),
        capped_lane_checkpoint=lambda cell_id, incumbent_session: (
            checkpointed.append(cell_id)
        ),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert (
        report.failure == "project worktree has uncommitted changes; rotation refused"
    )
    assert checkpointed == []
    assert count_capped_lane_checkpoint_events(database) == 0


@pytest.mark.asyncio
async def test_a_foreign_session_seat_report_never_authorizes_capped_recovery(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """A ``provider.limit`` seat_report recorded against a DIFFERENT
    session (a stale report left over from a since-rotated incumbent, or
    simply a foreign cell/session mixup) must never authorize a
    mechanical checkpoint of the CURRENT incumbent's lane -- the D3 proof
    fails closed on any session mismatch exactly like the original D2
    proof does."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    append_handoff_required(
        database,
        reason="context_rotation",
        session_id=str(SESSION_ID),
    )
    append_provider_limit_seat_report(
        database, session_id=str(REPLACEMENT_SESSION)  # not the incumbent
    )
    checkpointed: list[str] = []
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(dirty=True),
        capped_lane_checkpoint=lambda cell_id, incumbent_session: (
            checkpointed.append(cell_id)
        ),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert (
        report.failure == "project worktree has uncommitted changes; rotation refused"
    )
    assert checkpointed == []
    assert count_capped_lane_checkpoint_events(database) == 0


@pytest.mark.asyncio
async def test_capped_recovery_requires_the_newest_seat_report_to_match_the_incumbent(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    """The D3 proof reads only the NEWEST ``provider.limit`` event -- an
    OLDER seat_report genuinely recorded for the incumbent must not leak
    through once a NEWER seat_report exists for a different session (the
    session check is exact, on the newest row, never "any row ever
    recorded for this session")."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    append_handoff_required(
        database,
        reason="context_rotation",
        session_id=str(SESSION_ID),
    )
    append_provider_limit_seat_report(database, session_id=str(SESSION_ID))
    # A NEWER seat_report for a different session supersedes the
    # incumbent's older one as "the newest".
    append_provider_limit_seat_report(
        database, session_id=str(REPLACEMENT_SESSION)
    )
    checkpointed: list[str] = []
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(dirty=True),
        capped_lane_checkpoint=lambda cell_id, incumbent_session: (
            checkpointed.append(cell_id)
        ),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "precondition"
    assert (
        report.failure == "project worktree has uncommitted changes; rotation refused"
    )
    assert checkpointed == []
    assert count_capped_lane_checkpoint_events(database) == 0


# -- durable exclusive ownership over the claim (Sol 04d013b0 f4/f5) ------


@pytest.mark.asyncio
async def test_concurrent_recovery_over_one_expired_attempt_admits_one_adopter(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol 04d013b0 finding 4, required test 4 (first half): two
    concurrent recovery callers over one EXPIRED attempt race the
    takeover CAS — exactly one appends the takeover.

    Merger correction ec3302f2 packet 7: the loser's own fresh
    ``_claim_attempt`` DOES run here (the winner has staged and proven
    its seat but never yet yielded control -- see
    ``LeadRotation._owner_yielded`` and the note on
    ``test_concurrent_rotations_one_claim_one_launch_loser_fails_closed``)
    and is refused: the winner's takeover just journaled a fresh,
    live ownership event, so the loser is refused at phase "claim" --
    never a second, competing takeover CAS on the same (now-adopted)
    claim, which is the old defect this test guards against."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    journal_rotation_attempt(database, handoff_id)
    backdate_rotation_attempts(database, seconds=3600.0)
    winner_cells = CountingCells(cells)
    winner_cells.stall_next = True
    winner = make_rotation(database, handoffs, winner_cells, bindings, seater)
    loser_cells = CountingCells(cells)
    loser_seater = RecordingSeater(bindings, database)
    loser = make_rotation(database, handoffs, loser_cells, bindings, loser_seater)

    task = asyncio.create_task(winner.rotate("cell-demo"))
    while winner_cells.rotate_calls == 0:
        await asyncio.sleep(0)
    # The winner's takeover CAS committed ownership of the expired
    # claim, durably selected and acknowledged the replacement, staged
    # and proved its seat, and now stalls BEFORE the transfer commit.
    assert rotation_event_count(database, "lead_rotation.takeover") == 1

    second = await loser.rotate("cell-demo")

    # The second caller is refused at phase "claim": exactly one
    # takeover ever happened -- a second, competing takeover CAS on the
    # SAME expired claim (the old defect) is what this test actually
    # guards against, and it never occurs.
    assert second.ok is False
    assert second.phase == "claim"
    assert loser_cells.rotate_calls == 0
    assert loser_seater.calls == []
    assert rotation_event_count(database, "lead_rotation.attempt") == 1
    assert rotation_event_count(database, "lead_rotation.takeover") == 1
    assert rotation_event_count(database, "lead_rotation.completed") == 0
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)

    winner_cells.release.set()
    report = await task

    # The winner's own ``cells.rotate`` call is the one that physically
    # commits the transfer, since it was the sole owner throughout.
    assert report.ok is True
    assert report.phase == "complete"
    assert winner_cells.rotate_calls == 1
    assert rotation_event_count(database, "lead_rotation.takeover") == 1
    assert rotation_event_count(database, "lead_rotation.completed") == 1
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(REPLACEMENT_SESSION)


@pytest.mark.asyncio
async def test_a_live_slow_acknowledgement_stream_is_not_stolen_on_age(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Sol 04d013b0 finding 4, required test 4 (second half): a live
    owner's claim survives the phase-transition renewal recorded once
    the replacement is durably acknowledged.

    Merger correction ec3302f2 packet 7: a "thief" arriving after that
    point (the owner has staged and proven its seat but never yet
    yielded control -- see ``LeadRotation._owner_yielded``) still
    takes the SAME exclusive claim a fresh rotation would. What this
    test proves: aging the claim's ORIGINAL ownership event alone,
    after a renewal was already recorded for it, never causes a
    takeover -- the renewal alone is enough to prove the owner live, so
    the thief is refused at phase "claim" (an ordinary live-owner
    refusal, not a competing takeover CAS) -- exactly one attempt, one
    completion, still owned by the original owner."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    owner_cells = CountingCells(cells)
    owner_cells.stall_next = True
    owner = LeadRotation(
        database=database,
        handoffs=handoffs,
        cells=owner_cells,
        bindings=bindings,
        seater=seater,
        worktree_state=lambda project_key: make_worktree_state(),
        registration_wait_seconds=0,
        renewal_interval_seconds=0.005,
    )
    thief_cells = CountingCells(cells)
    thief_seater = RecordingSeater(bindings, database)
    thief = make_rotation(database, handoffs, thief_cells, bindings, thief_seater)

    task = asyncio.create_task(owner.rotate("cell-demo"))
    while rotation_event_count(database, "lead_rotation.renewed") == 0:
        await asyncio.sleep(0.005)
    # Age the CLAIM far past the expiry bound while the owner is alive
    # (stalled ahead of the transfer commit) and already renewed once,
    # at the "staged" phase transition.
    backdate_rotation_attempts(database, seconds=3600.0)

    second = await thief.rotate("cell-demo")

    # The thief is refused at phase "claim": the owner's own renewal
    # (unaffected by backdating the ORIGINAL attempt event) proves it
    # live, so no takeover is ever attempted -- exactly the old
    # heuristic's defect (stealing on the original claim's age alone)
    # this test guards against.
    assert second.ok is False
    assert second.phase == "claim"
    assert thief_cells.rotate_calls == 0
    assert thief_seater.calls == []
    assert rotation_event_count(database, "lead_rotation.takeover") == 0
    assert rotation_event_count(database, "lead_rotation.attempt") == 1
    assert rotation_event_count(database, "lead_rotation.completed") == 0
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)

    owner_cells.release.set()
    report = await task

    # The owner's own ``cells.rotate`` call is the one that physically
    # commits the transfer, since it was the sole owner throughout.
    assert report.ok is True
    assert report.phase == "complete"
    assert rotation_event_count(database, "lead_rotation.attempt") == 1
    assert rotation_event_count(database, "lead_rotation.completed") == 1
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(REPLACEMENT_SESSION)


@pytest.mark.asyncio
async def test_concurrent_post_transfer_recovery_completes_exactly_once(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """Sol 04d013b0 finding 5, required test 5, under Merger correction
    28fdca75 packet 3: two concurrent post-transfer recovery calls
    converge on ONE ``lead_rotation.completed`` event and ONE complete
    report. Post-transfer seating is an owned effect: the first
    recovery takes the crashed (aged) attempt over and parks in the
    registration wait as the live owner; the second is refused at
    phase "claim" with zero seat, launch, transfer or completion
    effects while that owner is live -- it never even reaches the
    registration wait."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    journal_rotation_attempt(database, handoff_id)
    cells.prepare_takeover("cell-demo", handoff_id)
    rotated = await cells.rotate("cell-demo", handoff_id)
    assert rotated.session_id == REPLACEMENT_SESSION
    start_count_after_transfer = runner.start_count
    backdate_rotation_attempts(database, seconds=3600.0)

    gate = asyncio.Event()
    parked = {"count": 0}

    def unexpected_worktree_probe(project_key: str) -> WorktreeState:
        raise AssertionError("post-transfer recovery must not inspect a worktree")

    async def parked_sleep(seconds: float) -> None:
        parked["count"] += 1
        await gate.wait()

    def recovery(seat: RecordingSeater) -> LeadRotation:
        return LeadRotation(
            database=database,
            handoffs=handoffs,
            cells=cells,
            bindings=bindings,
            seater=seat,
            worktree_state=unexpected_worktree_probe,
            registration_wait_seconds=5,
            sleep=parked_sleep,
        )

    seater_a = RecordingSeater(bindings, database, registers_channel=False)
    seater_b = RecordingSeater(bindings, database, registers_channel=False)
    task_a = asyncio.create_task(recovery(seater_a).rotate("cell-demo"))
    while parked["count"] == 0:
        await asyncio.sleep(0)
    # The first recovery owns the attempt (took the aged claim over) and
    # is parked in the registration wait. A second recovery arriving now
    # is a duplicate against that live owner: refused at phase "claim",
    # never parked, and never on the seater.
    report_b = await recovery(seater_b).rotate("cell-demo")
    assert report_b.ok is False
    assert report_b.phase == "claim"
    assert seater_b.calls == []
    assert parked["count"] == 1
    insert_active_registration(database, session_id=str(REPLACEMENT_SESSION))
    seated_binding = bindings.active_lead("cell-demo")
    assert seated_binding is not None
    insert_active_trust_anchor(
        database,
        session_id=str(REPLACEMENT_SESSION),
        workspace_uuid=seated_binding.workspace_uuid,
        surface_uuid=seated_binding.surface_uuid,
    )
    gate.set()
    report_a = await task_a

    assert report_a.ok is True
    assert report_a.phase == "complete"
    assert report_a.replacement_session == str(REPLACEMENT_SESSION)
    assert rotation_event_count(database, "lead_rotation.completed") == 1
    # Only the owner passes through the idempotent seat owner; the refused
    # duplicate never touches it and no second binding is created.
    assert len(seater_a.calls) == 1
    assert seater_b.calls == []
    assert database.scalar(
        "SELECT COUNT(*) FROM cmux_surface_bindings "
        "WHERE cell_id = 'cell-demo' AND state = 'active'"
    ) == 1
    assert runner.start_count == start_count_after_transfer
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1
    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    assert binding.session_id == str(REPLACEMENT_SESSION)


# -- fresh-handoff request and event-driven continuation (Sol 52d15493) ----


def make_cells_with_replacements(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    tmp_path: Path,
    replacement_ids: Iterator[UUID],
) -> ProjectCellService:
    """The fixture cell service, but with a replacement-session SEQUENCE:
    the continuation's second rotation must mint a session different from
    the first rotation's replacement (now the incumbent)."""

    from hermes_orchestrator.events import EventStore

    return ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        # Real wall clock, not the frozen ``NOW``: the SECOND rotation
        # here stages a residual seat beside the first rotation's now-
        # active incumbent, and ``cells.rotate``'s own ``_swap_seats_in``
        # proves that staged seat's first-turn permit against real
        # wall-clock time (``CmuxSurfaceBindings``'s default clock), not
        # whatever ``now`` this service uses -- a frozen historical
        # ``NOW`` would make the permit look already expired. Nothing
        # in this test depends on the exact timestamp values.
        now=lambda: datetime.now(UTC),
        handoffs=handoffs,
        replacement_session_ids=lambda: next(replacement_ids),
    )


async def consume_one_full_rotation(
    cells: ProjectCellService,
    queue: QueueService,
    handoffs: HandoffService,
    runner: RecordingRunner,
    rotation: LeadRotation,
) -> str:
    """Dispatch, submit, and fully rotate once: the handoff is consumed
    and the incumbent is now the first rotation's replacement."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    first = await rotation.rotate("cell-demo")
    assert first.ok is True
    assert first.phase == "complete"
    return handoff_id


@pytest.mark.asyncio
async def test_consumed_handoff_files_the_fresh_request_with_derived_fields(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """INFRA-198 required test 1: a rotate-lead over the consumed newest
    handoff files the durable fresh-handoff request through the existing
    channel — the ``handoff_requests`` row and the deduplicated
    ``handoff_required`` wake carry the mechanically derived facts, the
    incumbent is asked ONLY for the non-derivable content — and the
    report is awaiting/requested, never the terminal operator
    instruction. A repeat call duplicates nothing."""

    rotation = make_rotation(database, handoffs, cells, bindings, seater)
    consumed = await consume_one_full_rotation(
        cells, queue, handoffs, runner, rotation
    )
    start_count_after_first = runner.start_count
    calls_after_first = len(seater.calls)

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "awaiting_handoff"
    assert report.failure is None
    assert report.handoff_id == consumed
    assert report.request_id is not None

    # The durable request row, on the EXISTING handoff_requests channel,
    # carries every mechanically derived fact ...
    request = database.execute(
        "SELECT request_id, state, reason FROM handoff_requests "
        "WHERE cell_id = 'cell-demo'"
    ).fetchone()
    assert request is not None
    assert str(request["request_id"]) == report.request_id
    assert str(request["state"]) == "requested"
    reason = str(request["reason"])
    assert f"consumed={consumed}" in reason
    assert "cell=cell-demo" in reason
    assert "project=demo" in reason
    assert f"session={REPLACEMENT_SESSION}" in reason
    assert "profile=max-b" in reason
    assert "issue=ENG-9" in reason
    assert "branch=feature/infra-197" in reason
    assert "head=deadbeef" in reason
    # ... and asks the incumbent ONLY for the non-derivable content.
    assert (
        "provide only decisions, caveats/blockers, risks, "
        "and the exact next action" in reason
    )

    # The incumbent is woken through the existing terminal-wake outbox,
    # bound to the handoff_required evidence identity.
    wake = database.execute(
        "SELECT kind, session_id, profile_alias, reason, state, turn_key "
        "FROM lead_terminal_wakes WHERE cell_id = 'cell-demo'"
    ).fetchall()
    assert len(wake) == 1
    assert str(wake[0]["kind"]) == "handoff_required"
    assert str(wake[0]["session_id"]) == str(REPLACEMENT_SESSION)
    assert str(wake[0]["profile_alias"]) == "max-b"
    assert str(wake[0]["reason"]) == reason
    assert str(wake[0]["turn_key"]).startswith("handoff:")
    assert database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "handoff_required"

    # Nothing transferred or launched, and a repeat call is idempotent:
    # same awaiting report, no duplicate request, wake, or marker.
    repeat = await rotation.rotate("cell-demo")
    assert repeat.phase == "awaiting_handoff"
    assert repeat.request_id == report.request_id
    assert runner.start_count == start_count_after_first
    assert len(seater.calls) == calls_after_first
    assert database.scalar(
        "SELECT count(*) FROM handoff_requests WHERE cell_id = 'cell-demo'"
    ) == 1
    assert database.scalar(
        "SELECT count(*) FROM lead_terminal_wakes WHERE cell_id = 'cell-demo'"
    ) == 1
    assert rotation_event_count(database, "lead_rotation.awaiting_handoff") == 1


@pytest.mark.asyncio
async def test_explicit_rotation_retry_rearms_a_delivered_handoff_wake(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """A recoverable incumbent failure can consume the first wake without
    submitting a handoff. A later explicit rotate command rearms that request
    once; daemon recovery retains the existing no-duplicate behavior."""
    from hermes_orchestrator.lead_wakes import LeadTerminalWakes

    rotation = make_rotation(database, handoffs, cells, bindings, seater)
    await consume_one_full_rotation(cells, queue, handoffs, runner, rotation)
    first = await rotation.rotate("cell-demo")
    wakes = database.execute(
        "SELECT wake_id, state FROM lead_terminal_wakes "
        "WHERE cell_id = 'cell-demo' ORDER BY rowid"
    ).fetchall()
    assert len(wakes) == 1
    LeadTerminalWakes(
        database=database, events=EventStore(database)
    ).mark_delivered(str(wakes[0]["wake_id"]))

    retry = await rotation.rotate("cell-demo", rearm_delivered_handoff=True)

    assert retry.request_id == first.request_id
    wakes = database.execute(
        "SELECT wake_id, state, turn_key FROM lead_terminal_wakes "
        "WHERE cell_id = 'cell-demo' ORDER BY rowid"
    ).fetchall()
    assert len(wakes) == 2
    assert str(wakes[0]["state"]) == "delivered"
    assert str(wakes[1]["state"]) == "pending"
    assert str(wakes[1]["turn_key"]) == (
        f"handoff-retry:{first.request_id}:{wakes[0]['wake_id']}"
    )

    # Repeating while that retry is still pending never creates another.
    await rotation.rotate("cell-demo", rearm_delivered_handoff=True)
    assert database.scalar(
        "SELECT count(*) FROM lead_terminal_wakes WHERE cell_id = 'cell-demo'"
    ) == 2

    # If that retry is also consumed without a handoff (for example, the
    # lead ran a stale local CLI), the next explicit retry chains from the
    # latest delivery instead of deduplicating forever against the first.
    LeadTerminalWakes(
        database=database, events=EventStore(database)
    ).mark_delivered(str(wakes[1]["wake_id"]))
    await rotation.rotate("cell-demo", rearm_delivered_handoff=True)
    wakes = database.execute(
        "SELECT wake_id, state, turn_key FROM lead_terminal_wakes "
        "WHERE cell_id = 'cell-demo' ORDER BY rowid"
    ).fetchall()
    assert len(wakes) == 3
    assert str(wakes[2]["state"]) == "pending"
    assert str(wakes[2]["turn_key"]) == (
        f"handoff-retry:{first.request_id}:{wakes[1]['wake_id']}"
    )

    await rotation.rotate("cell-demo", rearm_delivered_handoff=True)
    assert database.scalar(
        "SELECT count(*) FROM lead_terminal_wakes WHERE cell_id = 'cell-demo'"
    ) == 3


@pytest.mark.asyncio
async def test_fresh_submission_resumes_the_same_rotation_changing_both(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    handoffs: CountingHandoffs,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """INFRA-198 required test 2: once the incumbent submits the fresh
    handoff, the SAME awaiting rotation resumes automatically through the
    post-commit listener continuation — exactly as the submission path
    drives it — and the completed rotation changes BOTH the profile and
    the session; the incumbent is retired."""

    from hermes_orchestrator.handoffs import HandoffRecord

    replacement_ids = iter([REPLACEMENT_SESSION, THIRD_SESSION])
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path, replacement_ids
    )
    rotation = make_rotation(database, handoffs, cells, bindings, seater)
    await consume_one_full_rotation(cells, queue, handoffs, runner, rotation)

    awaiting = await rotation.rotate("cell-demo")
    assert awaiting.phase == "awaiting_handoff"

    # The event-driven continuation, wired the way the submission path
    # wires it: the post-commit signal hands the durable record to
    # resume_on_submission.
    submitted: list[HandoffRecord] = []
    handoffs.subscribe(submitted.append)
    fresh_id = submit_handoff(handoffs)
    assert [record.handoff_id for record in submitted] == [fresh_id]

    resumed = await rotation.resume_on_submission(submitted[0])

    assert resumed is not None
    assert resumed.ok is True
    assert resumed.phase == "complete"
    assert resumed.handoff_id == fresh_id
    # BOTH identities changed relative to the incumbent the awaiting
    # rotation found (the first rotation's replacement, max-b).
    assert resumed.replacement_session == str(THIRD_SESSION)
    assert resumed.replacement_session != str(REPLACEMENT_SESSION)
    assert resumed.profile is not None
    assert resumed.profile != "max-b"
    cell = database.execute(
        "SELECT state, session_id, profile_alias FROM project_cells "
        "WHERE cell_id = 'cell-demo'"
    ).fetchone()
    assert str(cell["state"]) == "active"
    assert str(cell["session_id"]) == str(THIRD_SESSION)
    assert str(cell["profile_alias"]) == resumed.profile
    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    assert binding.session_id == str(THIRD_SESSION)
    assert runner.retired_sessions == [SESSION_ID, REPLACEMENT_SESSION]

    # Ownership-claim invariants held across both rotations: one open
    # attempt per handoff, each closed by exactly one completion; the
    # one awaiting marker was resumed exactly once.
    assert rotation_event_count(database, "lead_rotation.attempt") == 2
    assert rotation_event_count(database, "lead_rotation.completed") == 2
    assert rotation_event_count(database, "lead_rotation.awaiting_handoff") == 1
    assert rotation_event_count(database, "lead_rotation.awaiting_resumed") == 1

    # A replayed signal for the same record never re-drives anything.
    assert await rotation.resume_on_submission(submitted[0]) is None


@pytest.mark.asyncio
async def test_ordinary_handoff_submission_never_triggers_the_continuation(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """An ordinary handoff request (stall remedy / red pressure) followed
    by a submission carries NO awaiting marker: the continuation returns
    None, journals nothing, and rotates nothing."""

    await start_cell(cells, queue)
    assert cells.request_checkpoint("cell-demo", "stall:no_material_change")
    fresh_id = submit_handoff(handoffs)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    assert await rotation.resume_on_submission(handoffs.get(fresh_id)) is None

    assert rotation_event_count(database, "lead_rotation.attempt") == 0
    assert rotation_event_count(database, "lead_rotation.awaiting_resumed") == 0
    assert seater.calls == []
    assert runner.start_count == 1  # the initial dispatch only
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)


# -- session vs. account rotation kind, derived end to end (INFRA-184) -----


@pytest.mark.asyncio
async def test_provider_limit_cause_derives_account_rotation_kind(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """A provider-limit-caused handoff episode (``request_checkpoint``
    with the ``"subscription_limit"`` reason ``_require_handoff``'s own
    ``provider.limit`` callers write) derives the ACCOUNT rotation kind
    end to end: the completed rotation lands on a genuinely different
    profile from the incumbent's, exactly as before this issue."""

    await start_cell(cells, queue)
    assert cells.request_checkpoint("cell-demo", "subscription_limit") is True
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.profile == "max-b"


@pytest.mark.asyncio
async def test_context_and_ordinary_handoff_causes_derive_session_rotation_kind(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """A context-threshold cause derives the SESSION rotation kind end to
    end: the completed rotation stays on the incumbent's own healthy
    profile with only a fresh session. An ordinary operator handoff
    request (a ``request_checkpoint`` reason that names neither a
    provider limit nor the rotation's own internal fresh-handoff
    bookkeeping -- e.g. a six-hour-renewal or stall-remedy request)
    derives the very same session kind."""

    await start_cell(cells, queue)
    assert cells.request_checkpoint("cell-demo", "context_rotation") is True
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.profile == "max-a"
    assert report.replacement_session == str(REPLACEMENT_SESSION)


@pytest.mark.asyncio
async def test_context_rotation_cause_leaves_the_incumbent_lease_uncapped(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
) -> None:
    """INFRA-457: a session-kind cause (``"context_rotation"``, same as
    a stall remedy's ``"stall:..."``) must never cap the incumbent's
    ``profile_leases`` row -- capping is a credential-side fact
    (provider capacity exhausted) that a session-only rotation has
    nothing to do with. Before this fix, ``_require_handoff`` capped
    every reason unconditionally."""

    await start_cell(cells, queue)

    assert cells.request_checkpoint("cell-demo", "context_rotation") is True

    lease = database.execute(
        "SELECT state, cooldown_until FROM profile_leases "
        "WHERE profile_alias = 'max-a'"
    ).fetchone()
    assert str(lease["state"]) == "active"
    assert lease["cooldown_until"] is None


# -- INFRA-457: operator-explicit request_rotation kind choice -------------


@pytest.mark.asyncio
async def test_request_rotation_kind_session_derives_session_kind_uncapped(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """The new operator entry point, ``request_rotation(cell_id,
    "session")``, reaches the SAME session branch as a code-owned
    ``context_rotation`` cause: the completed rotation stays on the
    incumbent's own profile with a fresh session, and the incumbent's
    lease is never capped. Bound to the cell's own live session, exactly
    as the real CLI always supplies it."""

    await start_cell(cells, queue)
    assert (
        cells.request_rotation("cell-demo", "session", session_id=str(SESSION_ID))
        is True
    )

    lease = database.execute(
        "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
    ).fetchone()
    assert str(lease["state"]) == "active"

    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    assert rotation.rotation_kind("cell-demo") == "session"
    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.profile == "max-a"
    assert report.replacement_session == str(REPLACEMENT_SESSION)


@pytest.mark.asyncio
async def test_request_rotation_kind_account_derives_account_kind(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """``request_rotation(cell_id, "account")`` behaves exactly as
    today's account branch (the no-event default): the completed
    rotation lands on a genuinely different profile, and -- since an
    account-kind cause -- the incumbent's lease is capped, same as
    before this issue. Bound to the cell's own live session, exactly as
    the real CLI always supplies it."""

    await start_cell(cells, queue)
    assert (
        cells.request_rotation("cell-demo", "account", session_id=str(SESSION_ID))
        is True
    )

    lease = database.execute(
        "SELECT state FROM profile_leases WHERE profile_alias = 'max-a'"
    ).fetchone()
    assert str(lease["state"]) == "capped"

    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    assert rotation.rotation_kind("cell-demo") == "account"
    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.profile == "max-b"


@pytest.mark.asyncio
async def test_request_rotation_refuses_a_session_reason_colliding_with_account(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
) -> None:
    """A ``kind="session"`` request whose free-text ``reason`` happens to
    start with a reserved account marker (here, the rotation engine's
    own ``lead_rotation:`` bookkeeping prefix) would silently derive
    ``"account"`` if composed as given -- refused with ``ValueError``,
    zero writes (the live cell and lease untouched down to the byte),
    rather than landing on the wrong branch."""

    await start_cell(cells, queue)
    events_before = database.scalar("SELECT COUNT(*) FROM events")
    cell_before = dict(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    lease_before = dict(
        database.execute(
            "SELECT * FROM profile_leases WHERE profile_alias = 'max-a'"
        ).fetchone()
    )

    with pytest.raises(ValueError, match="would derive rotation kind"):
        cells.request_rotation(
            "cell-demo", "session", reason="lead_rotation:operator_note"
        )

    assert database.scalar("SELECT COUNT(*) FROM events") == events_before
    row = database.execute(
        "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
    ).fetchone()
    assert dict(row) == cell_before
    lease_row = database.execute(
        "SELECT * FROM profile_leases WHERE profile_alias = 'max-a'"
    ).fetchone()
    assert dict(lease_row) == lease_before


@pytest.mark.asyncio
async def test_request_rotation_refuses_a_stale_observed_session(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
) -> None:
    """INFRA-457 critique fix: ``_require_handoff``'s compare-and-set was
    ``cell_id`` alone, so an operator's request for the session they
    observed would silently land on whatever session is live NOW if the
    cell rotated in between -- mirroring ``report_provider_limit``'s own
    cell_id+session_id CAS closes it. A ``session_id`` that does not name
    the cell's actual live session refuses with
    :class:`StaleRotationSession`, zero writes."""

    await start_cell(cells, queue)
    events_before = database.scalar("SELECT COUNT(*) FROM events")
    cell_before = dict(
        database.execute(
            "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
    )
    lease_before = dict(
        database.execute(
            "SELECT * FROM profile_leases WHERE profile_alias = 'max-a'"
        ).fetchone()
    )
    stale_session = "99999999-9999-4999-8999-999999999999"

    with pytest.raises(StaleRotationSession) as excinfo:
        cells.request_rotation("cell-demo", "session", session_id=stale_session)
    assert excinfo.value.reason == "stale_session"
    assert excinfo.value.cell_id == "cell-demo"
    assert excinfo.value.expected_session_id == stale_session
    assert excinfo.value.actual_session_id == str(SESSION_ID)

    assert database.scalar("SELECT COUNT(*) FROM events") == events_before
    row = database.execute(
        "SELECT * FROM project_cells WHERE cell_id = 'cell-demo'"
    ).fetchone()
    assert dict(row) == cell_before
    lease_row = database.execute(
        "SELECT * FROM profile_leases WHERE profile_alias = 'max-a'"
    ).fetchone()
    assert dict(lease_row) == lease_before


@pytest.mark.asyncio
async def test_request_rotation_refuses_an_already_in_flight_episode(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
) -> None:
    """A second ``request_rotation`` while the cell already has an
    open ``handoff_required`` episode refuses with
    :class:`RotationAlreadyInFlight`, naming the in-flight kind and the
    supported next step, rather than the generic ``False`` every other
    non-live state gets -- and writes nothing new."""

    await start_cell(cells, queue)
    assert (
        cells.request_rotation("cell-demo", "session", session_id=str(SESSION_ID))
        is True
    )
    events_before = database.scalar("SELECT COUNT(*) FROM events")

    with pytest.raises(RotationAlreadyInFlight) as excinfo:
        cells.request_rotation("cell-demo", "session", session_id=str(SESSION_ID))
    assert excinfo.value.reason == "already_in_flight"
    assert excinfo.value.cell_id == "cell-demo"
    assert excinfo.value.kind == "session"
    assert "rotate-lead" in str(excinfo.value)

    assert database.scalar("SELECT COUNT(*) FROM events") == events_before


# -- submitted-but-stale handoff staleness gate (INFRA-184 / INFRA-192) ----


def handoff_request_reason(database: Database) -> str:
    return str(
        database.execute(
            "SELECT reason FROM handoff_requests WHERE cell_id = 'cell-demo'"
        ).fetchone()["reason"]
    )


@pytest.mark.asyncio
async def test_submitted_but_stale_handoff_requests_fresh_handoff(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """Reproduces the observed INFRA-192 regression: rotate-lead consumed
    a still-``submitted`` handoff whose recorded status named an issue
    that was ``in_development`` at submission, but the issue has since
    merged to ``done`` while the handoff's next action still presumes
    ongoing implementation. Branch and HEAD otherwise MATCH the current
    worktree — isolating the issue criterion (INFRA-184 correction: this
    must be detected by looking up the SPECIFIC issue the handoff
    recorded, never "the project's most recently updated admitted
    issue"). rotate-lead must never transfer the cell onto it: it routes
    into the SAME fresh-handoff request path the already-consumed
    handoff uses, journals the stale evidence on the existing durable
    request/wake channel, and leaves the stale handoff untouched and
    reusable (still ``submitted``)."""

    await start_cell(cells, queue)
    handoff_id = submit_derived_handoff(handoffs, issue_state="in_development")
    queue.complete("ENG-9", reason="merged upstream", evidence="pr merged")
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "awaiting_handoff"
    assert report.failure is None
    assert report.handoff_id == handoff_id
    assert report.request_id is not None

    # Nothing transferred, launched, or acknowledged.
    assert runner.start_count == 1  # only the initial dispatch
    assert runner.resume_count == 0
    assert seater.calls == []
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)

    # The stale handoff stays reusable: never acknowledged or superseded.
    stale = handoffs.get(handoff_id)
    assert stale.state == "submitted"
    assert stale.replacement_session_id is None

    # The compact evidence dict is durably journaled through the
    # existing request/wake channel — branch/HEAD matched, so only the
    # issue criterion (recorded in_development, now done) is why.
    reason = handoff_request_reason(database)
    assert "lead_rotation:stale_handoff_detected" in reason
    assert "handoff_head=deadbeef" in reason
    assert "current_head=deadbeef" in reason
    assert "handoff_branch=feature/infra-197" in reason
    assert "current_branch=feature/infra-197" in reason
    assert "issue_state=done" in reason
    assert rotation_event_count(database, "lead_rotation.attempt") == 0


@pytest.mark.asyncio
async def test_completed_issue_handoff_with_matching_head_is_fresh(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """INFRA-184 correction: a legitimate handoff whose status correctly
    records the issue as ALREADY ``done`` (a cell can carry several
    issue lanes — "issue X is done; next action: dispatch the next
    admitted issue" is exactly the shape that rotated successfully in
    production) must never be treated as stale. The recorded state was
    never in-progress, so the issue criterion does not apply at all;
    branch and HEAD match, so rotation proceeds through the normal path
    with no fresh-handoff request filed."""

    await start_cell(cells, queue)
    queue.complete("ENG-9", reason="merged upstream", evidence="pr merged")
    handoff_id = submit_derived_handoff(
        handoffs,
        issue_state="done",
        next_action="dispatch the next admitted issue",
    )
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.handoff_id == handoff_id
    assert report.replacement_session == str(REPLACEMENT_SESSION)
    # No fresh-handoff request was ever filed: the normal path ran.
    assert database.scalar(
        "SELECT COUNT(*) FROM handoff_requests WHERE cell_id = 'cell-demo'"
    ) == 0


@pytest.mark.asyncio
async def test_newly_admitted_sibling_issue_does_not_mark_handoff_stale(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """INFRA-184 correction: the issue criterion must look up the
    SPECIFIC issue the handoff's status recorded, by id — never "the
    project's most recently updated admitted_issues row". A newly
    admitted sibling issue (state ``queued``, admitted and thus updated
    AFTER the recorded issue) must never poison that lookup: the
    recorded issue (ENG-9) is genuinely still ``in_development``, branch
    and HEAD match, so rotation proceeds through the normal path."""

    await start_cell(cells, queue)
    handoff_id = submit_derived_handoff(handoffs, issue_state="in_development")
    admit(queue, "ENG-10")  # a later-admitted, later-updated sibling issue
    assert (
        database.scalar(
            "SELECT state FROM admitted_issues WHERE issue_id = 'ENG-10'"
        )
        == "queued"
    )
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.handoff_id == handoff_id
    assert report.replacement_session == str(REPLACEMENT_SESSION)
    assert database.scalar(
        "SELECT COUNT(*) FROM handoff_requests WHERE cell_id = 'cell-demo'"
    ) == 0


@pytest.mark.asyncio
async def test_stale_head_alone_with_issue_in_progress_requests_fresh_handoff(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """A stale HEAD alone is enough, even while the issue is still
    genuinely in progress: the branch matches and the issue is
    ``in_development``, but the submitted handoff's HEAD no longer
    matches the current worktree HEAD (the worktree moved on since
    submission) — that alone routes into the fresh-handoff request path,
    exactly like the already-consumed case."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)  # commits=["deadbeef"] by default
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(head="movedon", origin_head="movedon"),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "awaiting_handoff"
    assert report.failure is None
    assert report.request_id is not None
    assert seater.calls == []
    assert runner.start_count == 1  # only the initial dispatch
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)

    stale = handoffs.get(handoff_id)
    assert stale.state == "submitted"

    reason = handoff_request_reason(database)
    assert "lead_rotation:stale_handoff_detected" in reason
    assert "handoff_head=deadbeef" in reason
    assert "current_head=movedon" in reason
    # The issue itself is genuinely still in progress — the HEAD
    # mismatch alone is what made this stale.
    assert "issue_state=in_development" in reason


# -- pre-transfer currency probe and launch cwd (INFRA-222) -----------------


def _sequential_worktree_states(
    *states: WorktreeState,
) -> object:
    """A ``worktree_state`` callable that returns each of ``states`` in
    order, then repeats the last one -- so a test can give the
    precondition gate's probe and the pre-transfer CAS probe two
    DIFFERENT answers, exactly as two real calls separated in time
    could observe (e.g. a branch renamed between them)."""

    values = iter(states)
    held = states[-1]

    def _call(_key: str) -> WorktreeState:
        nonlocal held
        with contextlib.suppress(StopIteration):
            held = next(values)
        return held

    return _call


@pytest.mark.asyncio
async def test_pre_transfer_probe_refreshes_a_head_that_advanced_while_waiting(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """INFRA-222 (the live 2026-09-01 rotation defect): an already-
    acknowledged handoff whose transfer never committed can still name
    an older head than the leased branch now carries -- every handoff's
    head is mechanically derived in the first place, so the transfer
    CAS refreshes it rather than transferring a stale document."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)  # branch=infra-197, head=deadbeef
    handoffs.acknowledge(
        handoff_id,
        REPLACEMENT_SESSION,
        "Run the failing test and finish INFRA-197.",
        profile_alias="max-b",
    )
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(head="newhead", origin_head="newhead"),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    # zero additional runner calls -- this is the SAME acknowledged-
    # recovery path ``test_resume_after_crash_handoff_acknowledged_cell_
    # not_yet_rotated`` exercises, only with a stale head this time.
    assert runner.start_count == 1

    refreshed = handoffs.get(handoff_id)
    assert refreshed.document.branch == "feature/infra-197"
    assert refreshed.document.commits == ["newhead"]
    assert any(
        "deadbeef" in note and "newhead" in note
        for note in refreshed.document.environment_notes
    )
    # the acknowledgement itself survives the mechanical refresh untouched.
    assert refreshed.state == "acknowledged"
    assert refreshed.replacement_session_id == REPLACEMENT_SESSION
    assert refreshed.replacement_profile_alias == "max-b"


@pytest.mark.asyncio
async def test_pre_transfer_probe_refuses_a_branch_mismatch(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """A leased branch that no longer matches the handoff's recorded
    branch can never be repaired by refreshing the head alone: unlike a
    head that merely advanced, this refuses outright rather than
    transferring onto the wrong lane."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)  # branch=infra-197, head=deadbeef
    handoffs.acknowledge(
        handoff_id,
        REPLACEMENT_SESSION,
        "Run the failing test and finish INFRA-197.",
        profile_alias="max-b",
    )
    rotation = LeadRotation(
        database=database,
        handoffs=handoffs,
        cells=cells,
        bindings=bindings,
        seater=seater,
        # First call is the ordinary worktree precondition gate (a
        # clean, pushed leased worktree); the SECOND call is this
        # packet's pre-transfer probe, observing that the branch was
        # renamed in between.
        worktree_state=_sequential_worktree_states(
            make_worktree_state(head="newhead", origin_head="newhead"),
            WorktreeState(
                branch="feature/renamed",
                head="newhead",
                origin_head="newhead",
                dirty=False,
            ),
        ),
        registration_wait_seconds=0,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "transfer"
    assert "branch" in (report.failure or "").lower()
    assert seater.calls == []
    # nothing was transferred and the handoff document is untouched.
    still = handoffs.get(handoff_id)
    assert still.document.branch == "feature/infra-197"
    assert still.document.commits == ["deadbeef"]
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)


@pytest.mark.asyncio
async def test_pre_transfer_probe_refuses_a_failed_worktree_probe(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """A probe that could not resolve a branch/head at all (the
    worktree probe's own fail-closed shape: empty strings) refuses
    exactly like a genuine branch mismatch -- never mistaken for "no
    work to refresh"."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    handoffs.acknowledge(
        handoff_id,
        REPLACEMENT_SESSION,
        "Run the failing test and finish INFRA-197.",
        profile_alias="max-b",
    )
    rotation = LeadRotation(
        database=database,
        handoffs=handoffs,
        cells=cells,
        bindings=bindings,
        seater=seater,
        worktree_state=_sequential_worktree_states(
            make_worktree_state(head="newhead", origin_head="newhead"),
            WorktreeState(branch="", head="", origin_head="", dirty=False),
        ),
        registration_wait_seconds=0,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "transfer"
    assert seater.calls == []


@pytest.mark.asyncio
async def test_completion_report_names_the_launch_cwd_and_binding_generation(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """INFRA-222: the completion report names the exact cwd the
    replacement launched in and the cell's post-rotation
    ``worker_bindings`` generation."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.cwd == str(tmp_path)
    assert report.binding_generation == 2


@pytest.mark.parametrize(
    ("reason", "qualifies"),
    [
        ("subscription_limit", True),
        ("subscription_limit:monthly_spend", True),
        ("subscription_limit:fable", True),
        ("subscription_limitary", False),
        ("subscription_limits", False),
        ("subscription_limit_", False),
        ("context_rotation", False),
    ],
)
@pytest.mark.asyncio
async def test_only_the_exact_subscription_limit_family_authorizes_the_checkpoint(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    reason: str,
    qualifies: bool,
) -> None:
    """Sol correction (INFRA-180, 56395744 packet 2): prefix collisions on
    the handoff reason never authorize the mutating capped-lane
    recovery."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    append_handoff_required(database, reason=reason, session_id=str(SESSION_ID))
    checkpointed: list[tuple[str, str]] = []

    def capped_lane_checkpoint(cell_id: str, incumbent_session: str) -> str:
        checkpointed.append((cell_id, incumbent_session))
        return "wtck-1"

    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=make_worktree_state(dirty=True),
        capped_lane_checkpoint=capped_lane_checkpoint,
    )
    report = await rotation.rotate("cell-demo")

    if qualifies:
        assert checkpointed == [("cell-demo", str(SESSION_ID))]
    else:
        assert report.handoff_id == handoff_id
        assert checkpointed == []
        assert report.phase == "precondition"
        assert "uncommitted changes" in (report.failure or "")


# -- INFRA-269: pending reports and automatic-completion retries ----------


def completed_outcome(database: Database, handoff_id: str) -> str:
    payload = json.loads(
        str(
            database.scalar(
                "SELECT payload_json FROM events WHERE event_type = "
                "'lead_rotation.completed' AND aggregate_id = ? "
                "ORDER BY sequence DESC LIMIT 1",
                (handoff_id,),
            )
        )
    )
    return str(payload["outcome"])


def durable_rotation_snapshot(
    database: Database, seater: RecordingSeater, runner: RecordingRunner
) -> tuple[object, ...]:
    """Every durable fact a post-completion retry must leave untouched."""

    return (
        database.scalar("SELECT COUNT(*) FROM events"),
        database.scalar("SELECT COUNT(*) FROM handoff_requests"),
        database.scalar("SELECT COUNT(*) FROM lead_terminal_wakes"),
        database.scalar(
            "SELECT state || ':' || session_id FROM project_cells "
            "WHERE cell_id = 'cell-demo'"
        ),
        len(seater.calls),
        runner.start_count,
    )


@pytest.mark.asyncio
async def test_automatic_completion_after_pending_timeout_then_retry_is_idempotent(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """The live INFRA-269 sequence: submitted handoff -> replacement
    seated -> bounded registration wait expires (a PENDING report, no
    rerun advice) -> registration and exact trust land -> the daemon
    continuation completes the original rotation -> every later retry
    re-delivers that completion with zero state changes and never files
    a fresh handoff request."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = RecordingSeater(bindings, database, registers_channel=False)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    first = await rotation.rotate("cell-demo")

    assert first.ok is False
    assert first.phase == "channel_registration"
    assert first.pending is True
    assert "rerun rotate-lead" not in (first.failure or "")
    assert rotation_event_count(database, "lead_rotation.pending") == 1

    second = await rotation.rotate("cell-demo")

    assert second.phase == "channel_registration"
    assert second.pending is True
    # 9c9f9386 packet 4: the resumption took the yielded owner's claim
    # over (exactly one takeover) and journaled ITS OWN single yield;
    # one owner never piles up markers.
    assert rotation_event_count(database, "lead_rotation.takeover") == 1
    assert rotation_event_count(database, "lead_rotation.pending") == 2

    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    insert_active_registration(database, session_id=str(REPLACEMENT_SESSION))
    insert_active_trust_anchor(
        database,
        session_id=str(REPLACEMENT_SESSION),
        workspace_uuid=binding.workspace_uuid,
        surface_uuid=binding.surface_uuid,
    )

    # The daemon continuation re-driving the same open attempt.
    completed = await rotation.rotate("cell-demo")

    assert completed.ok is True
    assert completed.phase == "complete"
    assert rotation_event_count(database, "lead_rotation.completed") == 1
    snapshot = durable_rotation_snapshot(database, seater, runner)

    for _ in range(2):
        retry = await rotation.rotate("cell-demo")

        assert retry.ok is True
        assert retry.phase == "already_completed"
        assert retry.failure is None
        assert retry.pending is False
        assert retry.handoff_id == completed.handoff_id
        assert retry.replacement_session == completed.replacement_session
        assert retry.profile == completed.profile
        assert retry.binding_id == completed.binding_id
        assert retry.cwd == completed.cwd
        assert durable_rotation_snapshot(database, seater, runner) == snapshot
    assert rotation_event_count(database, "lead_rotation.completed") == 1
    assert (
        database.scalar("SELECT state FROM project_cells WHERE cell_id = 'cell-demo'")
        == "active"
    )


@pytest.mark.asyncio
async def test_channel_trust_pending_then_automatic_completion_retry_is_idempotent(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """The same sequence when the expiring bounded wait is the exact
    replacement-seat trust confirmation (INFRA-263), including the
    fail-closed foreign-identity anchor that never completes it."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = RecordingSeater(bindings, database, establishes_trust=False)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    first = await rotation.rotate("cell-demo")

    assert first.phase == "channel_trust"
    assert first.pending is True
    assert first.trust == "confirmation_required"
    assert "rerun rotate-lead" not in (first.failure or "")
    assert rotation_event_count(database, "lead_rotation.pending") == 1

    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    insert_active_trust_anchor(
        database,
        session_id=str(REPLACEMENT_SESSION),
        workspace_uuid="ws-foreign",
        surface_uuid="sf-foreign",
        event_type="channel_trust_anchor.captured",
    )
    foreign = await rotation.rotate("cell-demo")

    assert foreign.phase == "channel_trust"
    assert foreign.pending is True
    assert rotation_event_count(database, "lead_rotation.completed") == 0

    insert_active_trust_anchor(
        database,
        session_id=str(REPLACEMENT_SESSION),
        workspace_uuid=binding.workspace_uuid,
        surface_uuid=binding.surface_uuid,
        event_type="channel_trust_anchor.captured",
    )
    completed = await rotation.rotate("cell-demo")

    assert completed.phase == "complete"
    assert completed.trust == "captured"
    snapshot = durable_rotation_snapshot(database, seater, runner)

    retry = await rotation.rotate("cell-demo")

    assert retry.ok is True
    assert retry.phase == "already_completed"
    assert retry.trust == "captured"
    assert retry.binding_id == completed.binding_id
    assert durable_rotation_snapshot(database, seater, runner) == snapshot
    assert rotation_event_count(database, "lead_rotation.completed") == 1


@pytest.mark.asyncio
async def test_claimed_transfer_refusal_closes_its_attempt(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    profiles: ProfilePool,
) -> None:
    """INFRA-269: a pre-transfer refusal reached from behind the rotation
    claim (a branch-mismatch probe, or ``cells.rotate``'s own
    ``RotationBlocked``) closes that attempt as ``blocked``, so the next
    call re-reaches the same refusal instead of being refused at phase
    ``claim`` until the claim ages out and loops on takeover events."""

    await start_cell(cells, queue)
    stale_handoff = submit_handoff(handoffs)
    handoffs.acknowledge(
        stale_handoff,
        REPLACEMENT_SESSION,
        "Run the failing test and finish INFRA-197.",
        profile_alias="max-b",
    )
    mismatch = LeadRotation(
        database=database,
        handoffs=handoffs,
        cells=cells,
        bindings=bindings,
        seater=seater,
        worktree_state=_sequential_worktree_states(
            make_worktree_state(head="newhead", origin_head="newhead"),
            WorktreeState(
                branch="feature/renamed",
                head="newhead",
                origin_head="newhead",
                dirty=False,
            ),
        ),
        registration_wait_seconds=0,
    )

    for _ in range(2):
        report = await mismatch.rotate("cell-demo")

        assert report.phase == "transfer"
        assert mismatch._attempt_open(stale_handoff) is False
    assert completed_outcome(database, stale_handoff) == "blocked"
    assert rotation_event_count(database, "lead_rotation.takeover") == 0

    for alias in ("max-b", "max-c", "max-d"):
        profiles.record_health(
            ProfileHealth(
                profile_alias=alias, eligible=False, reason="down", last_checked_at=NOW
            )
        )
    blocked_handoff = submit_handoff(handoffs)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    for _ in range(2):
        report = await rotation.rotate("cell-demo")

        assert report.phase == "waiting_for_capacity"
        assert "healthy profile" in (report.failure or "")
        assert rotation._attempt_open(blocked_handoff) is False
    assert completed_outcome(database, blocked_handoff) == "blocked"
    assert rotation_event_count(database, "lead_rotation.takeover") == 0
    assert seater.calls == []


@pytest.mark.asyncio
async def test_daemon_discovers_the_open_attempt_behind_an_older_blocked_closure(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """Merger correction 3bed06c1 (INFRA-269): a claimed pre-transfer
    refusal closes its attempt as ``blocked``; the retry on the same
    handoff transfers, seats, and returns pending. The daemon's
    ``_pending_rotation_work`` must still discover that newer open
    attempt (an older completion on the handoff never masks it), drive
    it to exactly one completion once registration/trust land, and then
    stop rediscovering the genuinely closed attempt while foreground
    retries stay zero-write ``already_completed`` results."""

    from hermes_orchestrator.cli import _pending_rotation_work

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    handoffs.acknowledge(
        handoff_id,
        REPLACEMENT_SESSION,
        "Run the failing test and finish INFRA-197.",
        profile_alias="max-b",
    )
    seater = RecordingSeater(bindings, database, registers_channel=False)
    current = make_worktree_state(head="newhead", origin_head="newhead")
    rotation = LeadRotation(
        database=database,
        handoffs=handoffs,
        cells=cells,
        bindings=bindings,
        seater=seater,
        # First pass: the lease probe sees a renamed branch and refuses
        # pre-transfer; every later probe sees the handoff's own branch.
        worktree_state=_sequential_worktree_states(
            current,
            WorktreeState(
                branch="feature/renamed",
                head="newhead",
                origin_head="newhead",
                dirty=False,
            ),
            current,
        ),
        registration_wait_seconds=0,
    )

    refused = await rotation.rotate("cell-demo")

    assert refused.phase == "transfer"
    assert completed_outcome(database, handoff_id) == "blocked"
    assert _pending_rotation_work(database) == ()

    pending = await rotation.rotate("cell-demo")

    assert pending.phase == "channel_registration"
    assert pending.pending is True
    assert _pending_rotation_work(database) == (
        ("attempt", "cell-demo", "demo", handoff_id),
    )

    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    insert_active_registration(database, session_id=str(REPLACEMENT_SESSION))
    insert_active_trust_anchor(
        database,
        session_id=str(REPLACEMENT_SESSION),
        workspace_uuid=binding.workspace_uuid,
        surface_uuid=binding.surface_uuid,
    )

    # The daemon continuation re-driving the discovered attempt.
    completed = await rotation.rotate("cell-demo")

    assert completed.ok is True
    assert completed.phase == "complete"
    assert completed_outcome(database, handoff_id) == "complete"
    assert _pending_rotation_work(database) == ()
    snapshot = durable_rotation_snapshot(database, seater, runner)

    retry = await rotation.rotate("cell-demo")

    assert retry.phase == "already_completed"
    assert retry.binding_id == completed.binding_id
    assert durable_rotation_snapshot(database, seater, runner) == snapshot
    assert _pending_rotation_work(database) == ()
    assert rotation_event_count(database, "lead_rotation.completed") == 2
    # 9c9f9386 packet 4: the continuation that completed the discovered
    # attempt took its yielded owner's claim over exactly once.
    assert rotation_event_count(database, "lead_rotation.takeover") == 1
# -- INFRA-295: cells.rotate's preflight hook, threaded through LeadRotation ---


class PreflightSeater(RecordingSeater):
    """A ``RecordingSeater`` that also exposes ``preflight_resume_command``
    (INFRA-295), so :meth:`LeadRotation._resume_command_preflight` finds a
    seater capable of composing and validating the exact managed resume
    command BEFORE ``cells.rotate`` allocates any replacement state."""

    def __init__(
        self,
        bindings: CmuxSurfaceBindings,
        database: Database,
        *,
        refusal: Exception | None = None,
    ) -> None:
        super().__init__(bindings, database)
        self.preflight_calls: list[dict[str, object]] = []
        self._refusal = refusal

    def preflight_resume_command(self, **identity: object) -> str:
        self.preflight_calls.append(dict(identity))
        if self._refusal is not None:
            raise self._refusal
        return str(identity["classic_command"])


@pytest.mark.asyncio
async def test_rotation_refuses_a_rejected_composed_resume_command_before_any_replacement_state(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
) -> None:
    """INFRA-295: a seater whose ``preflight_resume_command`` refuses the
    composed managed resume command must block the rotation before
    anything is durably or in-memory allocated for the replacement --
    exactly as ``cells.rotate``'s own docstring promises. No replacement
    session is started, the handoff stays unacknowledged, the incumbent
    keeps the cell, no new worker/surface binding is created, and the
    reserved profile is released back to the pool (an account rotation:
    this cell records no ``project_cell.handoff_required`` event, so
    ``_derive_rotation_kind`` defaults to ``"account"``). The claimed
    attempt closes so the daemon never retry-storms on it."""

    from hermes_orchestrator.cli import _pending_rotation_work

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    starts_before = runner.start_count
    seater = PreflightSeater(
        bindings,
        database,
        refusal=cmux.RespawnCommandRefused(
            "a composed managed resume command must be one bounded printable line"
        ),
    )
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "transfer"
    assert "before any seat was staged" in (report.failure or "")

    assert len(seater.preflight_calls) == 1
    call = seater.preflight_calls[0]
    assert call["session_id"] == str(REPLACEMENT_SESSION)
    assert call["profile_alias"] == "max-b"

    # ZERO replacement state: no replacement session started...
    assert runner.start_count == starts_before
    # ...the handoff was never acknowledged...
    assert handoffs.get(handoff_id).state == "submitted"
    assert handoffs.acknowledge_calls == 0
    # ...the incumbent still owns the cell...
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    # ...no seat launch, no new worker binding, no new surface binding...
    assert seater.calls == []
    assert database.scalar("SELECT COUNT(*) FROM worker_bindings") == 1
    assert database.scalar("SELECT COUNT(*) FROM cmux_surface_bindings") == 0
    # ...and no lingering profile reservation: the pool can reserve again.
    reserved = profiles.reserve_replacement("demo", "max-a", lane_role="development")
    assert reserved is not None
    assert reserved.profile_alias == "max-b"

    # The attempt closed as blocked exactly once -- no retry storm.
    assert completed_outcome(database, handoff_id) == "blocked"
    assert rotation_event_count(database, "lead_rotation.completed") == 1
    assert _pending_rotation_work(database) == ()


@pytest.mark.asyncio
async def test_rotation_with_a_valid_composed_resume_command_creates_exactly_one_replacement_on_retry(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """A seater whose preflight composes and validates a genuinely valid
    managed resume command never blocks: the rotation proceeds through the
    ordinary pending -> daemon-continuation -> completion sequence (INFRA-
    269), calling ``preflight`` once from ``prepare_takeover`` (before any
    replacement state is allocated) and once more from ``cells.rotate``
    itself (immediately before the transfer commits, INFRA-295) -- and the
    idempotent retry that re-delivers that completion never re-invokes
    ``preflight`` a third time, never starts a second replacement session,
    and never
    creates a second active lead binding or a second ``project_cell.
    rotated`` event."""

    await start_cell(cells, queue)
    starts_after_dispatch = runner.start_count  # the incumbent's own start
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = PreflightSeater(bindings, database, refusal=None)
    seater.registers_channel = False
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    pending = await rotation.rotate("cell-demo")

    assert pending.ok is False
    assert pending.phase == "channel_registration"
    assert pending.pending is True
    assert len(seater.preflight_calls) == 1
    assert runner.start_count == starts_after_dispatch

    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    insert_active_registration(database, session_id=str(REPLACEMENT_SESSION))
    insert_active_trust_anchor(
        database,
        session_id=str(REPLACEMENT_SESSION),
        workspace_uuid=binding.workspace_uuid,
        surface_uuid=binding.surface_uuid,
    )

    completed = await rotation.rotate("cell-demo")

    assert completed.ok is True
    assert completed.phase == "complete"
    # The daemon continuation resumes the SAME claimed transfer -- it never
    # re-derives a replacement session/profile, but ``cells.rotate`` itself
    # re-validates the composed resume command once more immediately
    # before committing (INFRA-295), so preflight is called a second time
    # here -- once from ``prepare_takeover`` before anything was
    # allocated, once from ``cells.rotate`` before the transfer commits.
    assert len(seater.preflight_calls) == 2
    assert runner.start_count == starts_after_dispatch
    assert database.scalar(
        "SELECT COUNT(*) FROM cmux_surface_bindings "
        "WHERE cell_id = 'cell-demo' AND state = 'active'"
    ) == 1
    assert rotation_event_count(database, "project_cell.rotated") == 1

    retry = await rotation.rotate("cell-demo")

    assert retry.ok is True
    assert retry.phase == "already_completed"
    # No fresh handoff was submitted, so this is a zero-write replay of the
    # very same completed rotation -- never a third preflight call.
    assert len(seater.preflight_calls) == 2
    assert runner.start_count == starts_after_dispatch
    assert database.scalar(
        "SELECT COUNT(*) FROM cmux_surface_bindings "
        "WHERE cell_id = 'cell-demo' AND state = 'active'"
    ) == 1
    assert rotation_event_count(database, "project_cell.rotated") == 1


@pytest.mark.asyncio
async def test_rotation_without_a_preflight_capable_seater_is_unchanged(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """The plain ``RecordingSeater`` fixture (no ``preflight_resume_command``
    attribute) must still rotate exactly as before INFRA-295:
    ``LeadRotation._resume_command_preflight`` returns ``None`` for it, so
    ``cells.rotate`` is called with no ``preflight`` argument at all --
    the compatibility path every existing rotation test already exercises."""

    assert getattr(seater, "preflight_resume_command", None) is None

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.replacement_session == str(REPLACEMENT_SESSION)
    assert report.profile == "max-b"
    assert len(seater.calls) == 1


# -- INFRA-263 (reopened): associate the replacement seat pid ------------


def pending_marker_phase(database: Database, handoff_id: str) -> str:
    """The ``phase`` of the newest ``lead_rotation.pending`` marker
    journaled for ``handoff_id``."""

    payload = json.loads(
        str(
            database.scalar(
                "SELECT payload_json FROM events WHERE event_type = "
                "'lead_rotation.pending' AND aggregate_id = ? "
                "ORDER BY sequence DESC LIMIT 1",
                (handoff_id,),
            )
        )
    )
    return str(payload["phase"])


@pytest.mark.asyncio
async def test_rotation_associates_the_replacement_seat_pid_before_reporting_ready(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """INFRA-263 (reopened): ``rotate-lead``'s ordinary managed launch
    records no pid synchronously (cmux creates the workspace
    asynchronously), so ``_completion_report`` associates the causally
    discovered replacement claude root's pid with that launch record
    BEFORE ever reporting the seat ready -- exactly the evidence
    ``channel-reconnect``'s managed-launch fallback needs to prove a
    never-registered replacement seat live."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = LaunchRecordingSeater(bindings, database)
    probe = RecordingSeatRootProbe(pid=4242)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, seat_root_probe=probe
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    # The launch record is keyed by the cmux SEAT binding's generation
    # (reviewer correction a5f141c2 packet 1), not the worker generation
    # the report carries for role/package evidence.
    seat = bindings.active_lead("cell-demo")
    assert seat is not None
    generation = int(seat.generation)
    launch = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=generation,
    )
    assert launch is not None
    assert launch.seat_pid == 4242
    assert (
        rotation_event_count(database, "managed_launch.seat_pid_associated") == 1
    )
    assert probe.calls == [str(REPLACEMENT_SESSION)]


@pytest.mark.asyncio
async def test_rotation_reports_pending_seat_pid_when_no_single_live_root_appears(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """No single live claude root ever appears within the bounded window:
    the report is ``ok=False`` at ``phase="seat_pid"``, ``pending=True``,
    with a ``lead_rotation.pending`` marker at that same phase; the
    managed launch row and the bound seat are both left completely
    untouched. Once the probe finds a pid, a rerun resumes the SAME
    rotation and completes exactly once, with the pid associated."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = LaunchRecordingSeater(bindings, database)
    probe = RecordingSeatRootProbe(pid=None)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, seat_root_probe=probe
    )

    first = await rotation.rotate("cell-demo")

    assert first.ok is False
    assert first.phase == "seat_pid"
    assert first.pending is True
    seat = bindings.active_lead("cell-demo")
    assert seat is not None
    generation = int(seat.generation)
    launch = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=generation,
    )
    assert launch is not None
    assert launch.seat_pid is None
    binding = bindings.active_lead("cell-demo")
    assert binding is not None
    assert binding.session_id == str(REPLACEMENT_SESSION)
    assert (
        rotation_event_count(database, "managed_launch.seat_pid_associated") == 0
    )
    assert pending_marker_phase(database, handoff_id) == "seat_pid"

    probe.set_pid(4242)
    second = await rotation.rotate("cell-demo")

    assert second.ok is True
    assert second.phase == "complete"
    assert (
        rotation_event_count(database, "managed_launch.seat_pid_associated") == 1
    )
    launch_after = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=generation,
    )
    assert launch_after is not None
    assert launch_after.seat_pid == 4242


@pytest.mark.asyncio
async def test_rotation_never_promotes_a_root_the_launched_surface_does_not_own(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """INFRA-319 (Sol correction C09 round 3): a scanned root that names
    the replacement session is not its own provenance. With no
    positively established intended child -- cmux attributes a DIFFERENT
    process to the surface this launch created -- and one independently
    started matching root on the host, the rotation manufactures no
    launch incarnation: the launch record stays unproven, no association
    is journaled, and the rotation stays pending. Once the launched
    surface itself reports that root, the association completes."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = LaunchRecordingSeater(bindings, database)
    probe = RecordingSeatRootProbe(pid=4242)
    surfaces = ProbeAttributingSurfaces(database, probe, owned=[4243])
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        seat_root_probe=surfaces.probe,
        seat_surface_processes=surfaces,
    )

    first = await rotation.rotate("cell-demo")

    assert first.ok is False
    assert first.phase == "seat_pid"
    assert first.pending is True
    seat = bindings.active_lead("cell-demo")
    assert seat is not None
    assert surfaces.calls == [seat.workspace_uuid]
    generation = int(seat.generation)
    launch = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=generation,
    )
    assert launch is not None
    assert launch.seat_pid is None
    assert launch.launch_pid is None
    assert launch.launch_create_time is None
    assert (
        rotation_event_count(database, "managed_launch.seat_pid_associated") == 0
    )
    assert pending_marker_phase(database, handoff_id) == "seat_pid"

    surfaces.owned = [4242]
    second = await rotation.rotate("cell-demo")

    assert second.ok is True
    assert second.phase == "complete"
    launch_after = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=generation,
    )
    assert launch_after is not None
    assert launch_after.seat_pid == 4242
    associations = database.execute(
        "SELECT payload_json FROM events "
        "WHERE event_type = 'managed_launch.seat_pid_associated'"
    ).fetchall()
    assert len(associations) == 1
    assert (
        json.loads(str(associations[0]["payload_json"]))["evidence"]
        == "rotation:surface_owned_claude_root"
    )


@pytest.mark.asyncio
async def test_rotation_with_a_probe_but_no_surface_attribution_associates_nothing(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """C09 round 3: a composition that can scan the host but cannot read
    cmux's own attribution has no positive launch-owned evidence at all,
    so the scanned root is never promoted and the rotation stays
    honestly pending rather than recording a guessed incarnation."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = LaunchRecordingSeater(bindings, database)
    probe = RecordingSeatRootProbe(pid=4242)
    rotation = LeadRotation(
        database=database,
        handoffs=handoffs,
        cells=cells,
        bindings=bindings,
        seater=seater,
        worktree_state=lambda _project_key: make_worktree_state(),
        registration_wait_seconds=0,
        seat_root_probe=probe,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "seat_pid"
    assert report.pending is True
    assert (
        rotation_event_count(database, "managed_launch.seat_pid_associated") == 0
    )


@pytest.mark.asyncio
async def test_rotation_treats_an_ambiguous_root_probe_as_absent(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """An ambiguous probe (two or more unrelated live claude roots) must
    never guess: it is treated identically to no pid appearing at all
    -- the same pending ``phase="seat_pid"`` outcome, and no
    association is ever written."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = LaunchRecordingSeater(bindings, database)
    probe = RecordingSeatRootProbe(
        raises=process_identity.ClaudeRootAmbiguous(str(REPLACEMENT_SESSION), ())
    )
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, seat_root_probe=probe
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "seat_pid"
    assert report.pending is True
    assert (
        rotation_event_count(database, "managed_launch.seat_pid_associated") == 0
    )
    assert pending_marker_phase(database, handoff_id) == "seat_pid"


@pytest.mark.asyncio
async def test_rotation_without_a_seat_root_probe_is_unchanged(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """No ``seat_root_probe`` wired (a legacy or unwired composition):
    the association step is a pure no-op and the rotation completes
    exactly as it did before INFRA-263 reopened."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert (
        rotation_event_count(database, "managed_launch.seat_pid_associated") == 0
    )


@pytest.mark.asyncio
async def test_rotation_with_a_probe_but_no_launch_record_completes_with_no_event(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """A probe is wired, but this generation was never recorded through
    the managed launch boundary (a legacy seat, or a composition that
    does not call ``record_managed_launch``): ``_associate_seat_pid``
    is a no-op that never even calls the probe, and the rotation
    completes with no association event."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = RecordingSeater(bindings, database)  # no managed launch recorded
    probe = RecordingSeatRootProbe(pid=4242)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, seat_root_probe=probe
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert (
        rotation_event_count(database, "managed_launch.seat_pid_associated") == 0
    )
    assert probe.calls == []


# -- reviewer correction a5f141c2 packet 1: pid association keys off the
# -- cmux SEAT generation, never the worker-role generation -------------


class _BindingIdSubstitute:
    """Stands in for whatever a seater's ``ensure()``/``stage()`` call
    returns -- ``LeadRotation._seat`` reads only ``.binding_id``,
    ``.workspace_uuid``, and ``.surface_uuid`` off it -- but swaps in a
    ``binding_id`` no durable row carries. Models the seat step's own
    answer losing the binding identity in transit, independently of
    whatever the seater actually bound durably underneath. Also carries
    the real binding's ``.generation`` -- INFRA-302's ``LaunchRecordingSeater``
    reads that off whatever ``ensure()``/``stage()`` returns to record its
    own managed-launch bookkeeping, so a ghosted answer must still expose
    it truthfully."""

    def __init__(self, real: object, *, binding_id: str) -> None:
        self.binding_id = binding_id
        self.workspace_uuid = real.workspace_uuid
        self.surface_uuid = real.surface_uuid
        self.generation = real.generation


class GhostBindingSeater(LaunchRecordingSeater):
    """Binds and records the managed launch exactly like
    :class:`LaunchRecordingSeater` -- a real launch row durably exists
    for the session -- but ALWAYS hands the caller a ``binding_id`` no
    durable row carries: ``bindings.get`` raises ``KeyError`` on it.
    Exercises the branch of ``_associate_seat_pid`` where a managed
    launch's mere existence for the session is never, by itself,
    association evidence without a provable durable binding behind it."""

    async def ensure(self, **identity: object) -> object:
        bound = await super().ensure(**identity)
        return _BindingIdSubstitute(bound, binding_id="binding-ghost-missing")


class WrongSessionSeater(RecordingSeater):
    """Binds durably under a session OTHER than the one it is asked to
    seat -- the seat step's own ``ensure()`` call still reports success,
    but the durable binding it returns proves a different identity than
    the replacement session the rotation is seating. Exercises the
    branch of ``_associate_seat_pid`` where ``bindings.get(binding_id)``
    finds a real, durable binding that simply names someone else."""

    def __init__(
        self,
        bindings: CmuxSurfaceBindings,
        database: Database,
        *,
        wrong_session: str,
    ) -> None:
        super().__init__(bindings, database)
        self._wrong_session = wrong_session

    async def ensure(self, **identity: object) -> object:
        wrong_identity = dict(identity)
        wrong_identity["session_id"] = self._wrong_session
        return await super().ensure(**wrong_identity)


def build_isolated_rotation_world(
    tmp_path: Path, *, subdir: str
) -> tuple[
    Database,
    QueueService,
    ProjectCellService,
    CountingHandoffs,
    CmuxSurfaceBindings,
    RecordingRunner,
]:
    """A second, wholly independent rotation world -- its own database,
    profile pool, and cell -- for a sub-scenario that must never share
    durable state with another sub-scenario exercised in the SAME test
    function. Mirrors the module's own ``database``/``queue``/
    ``registry``/``profiles``/``runner``/``handoffs``/``cells``/
    ``bindings`` fixtures exactly."""

    root = tmp_path / subdir
    root.mkdir()
    database = Database.open(root / "state.db")
    events = EventStore(database)
    queue = QueueService(database, events, {"demo"})
    profiles_path = root / "profiles.yaml"
    profiles_path.write_text(
        "profiles:\n"
        "  - alias: max-a\n"
        f"    config_dir: {root / '.claude-max-a'}\n"
        "  - alias: max-b\n"
        f"    config_dir: {root / '.claude-max-b'}\n"
        "  - alias: max-c\n"
        f"    config_dir: {root / '.claude-max-c'}\n"
        "  - alias: max-d\n"
        f"    config_dir: {root / '.claude-max-d'}\n",
        encoding="utf-8",
    )
    registry = ProfileRegistry.load(profiles_path)
    pool = ProfilePool(registry, now=lambda: NOW)
    for profile in registry.profiles:
        pool.record_health(
            ProfileHealth(
                profile_alias=profile.alias,
                eligible=True,
                reason="eligible",
                last_checked_at=NOW,
            )
        )
    runner = RecordingRunner()
    counter = iter(range(1, 1000))
    handoffs = CountingHandoffs(
        database, handoff_ids=lambda: f"handoff-{next(counter)}", now=lambda: NOW
    )
    cells = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=pool,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"demo": root},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        # Real wall clock, not the frozen ``NOW``: a recovery pass in
        # this isolated world can stage a residual seat beside an
        # already-active incumbent of a DIFFERENT identity, and
        # ``cells.rotate``'s own ``_swap_seats_in`` proves that staged
        # seat's first-turn permit against real wall-clock time
        # (``CmuxSurfaceBindings``'s default clock) -- a frozen
        # historical ``NOW`` would make the permit look already
        # expired. Nothing here depends on the exact timestamp values.
        now=lambda: datetime.now(UTC),
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
    )
    binding_counter = iter(range(1, 1000))
    bindings = CmuxSurfaceBindings(
        database=database,
        events=events,
        now=lambda: NOW,
        ids=lambda: f"binding-{next(binding_counter)}",
    )
    return database, queue, cells, handoffs, bindings, runner


@pytest.mark.asyncio
async def test_pid_association_uses_the_cmux_seat_generation_not_the_worker_generation(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """Reviewer correction a5f141c2 packet 1: prior cmux lead
    generations for this cell -- e.g. a reboot-relaunch cycle that
    predates this rotation and never touches ``worker_bindings`` at all
    -- push the cmux seat generation the replacement binds under WELL
    AHEAD of the worker-role generation the one transfer this rotate()
    call performs advances to (1 -> 2). The managed launch must be
    found and associated under the cmux generation the replacement
    binding actually carries -- never the worker generation, which
    would name a row that was never written."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True

    # Seed two prior, already-closed cmux lead generations for
    # cell-demo -- unrelated incarnations that have nothing to do with
    # worker_bindings. The replacement's fresh bind therefore lands on
    # generation 3.
    for n in (1, 2):
        seeded = bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=str(THIRD_SESSION),
            profile_alias="max-b",
            ref=CmuxSurfaceRef(
                workspace_uuid=f"seed-ws-{n}", surface_uuid=f"seed-sf-{n}"
            ),
        )
        bindings.mark_closed(seeded.binding_id, reason="test_seed_prior_generation")

    seater = LaunchRecordingSeater(bindings, database)
    probe = RecordingSeatRootProbe(pid=4242)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, seat_root_probe=probe
    )

    report = await rotation.rotate("cell-demo")

    assert probe.calls == [str(REPLACEMENT_SESSION)]
    assert report.ok is True
    assert report.phase == "complete"

    seat = bindings.active_lead("cell-demo")
    assert seat is not None
    cmux_generation = int(seat.generation)
    assert cmux_generation == 3

    worker_generation = report.binding_generation
    assert worker_generation == 2
    assert worker_generation != cmux_generation

    launch = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=cmux_generation,
    )
    assert launch is not None
    assert launch.seat_pid == 4242

    launch_under_worker_generation = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=worker_generation,
    )
    assert launch_under_worker_generation is None


@pytest.mark.asyncio
async def test_pid_association_pending_when_the_launch_was_recorded_under_another_generation(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """A managed launch WAS recorded for (cell-demo, REPLACEMENT_SESSION)
    -- but under generation 99, which is not the replacement binding's
    own (fresh-cell) generation 1. ``_associate_seat_pid`` refuses to
    guess: this is an identity mismatch, never treated as a legacy
    unmanaged seat, so it stays pending at ``phase="seat_pid"`` and
    never even calls the probe. Once the correct-generation row exists,
    a rerun resumes the SAME rotation and completes exactly once, with
    the pid associated."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True

    # Some OTHER generation's launch record already names this exact
    # session -- e.g. a stale/foreign write -- with no pid.
    record_managed_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=99,
        settings_sha256=None,
        env={},
    )

    seater = RecordingSeater(bindings, database)  # never itself records a launch
    probe = RecordingSeatRootProbe(pid=4242)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, seat_root_probe=probe
    )

    first = await rotation.rotate("cell-demo")

    assert first.ok is False
    assert first.phase == "seat_pid"
    assert first.pending is True
    assert probe.calls == []
    assert (
        rotation_event_count(database, "managed_launch.seat_pid_associated") == 0
    )
    assert pending_marker_phase(database, handoff_id) == "seat_pid"
    seat = bindings.active_lead("cell-demo")
    assert seat is not None
    assert seat.session_id == str(REPLACEMENT_SESSION)
    replacement_generation = int(seat.generation)
    assert replacement_generation != 99

    # The generation-99 row is still exactly as foreign as before --
    # untouched by the refusal.
    foreign = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=99,
    )
    assert foreign is not None
    assert foreign.seat_pid is None

    # Now the correct-generation row exists too.
    record_managed_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=replacement_generation,
        settings_sha256=None,
        env={},
    )

    second = await rotation.rotate("cell-demo")

    assert second.ok is True
    assert second.phase == "complete"
    assert probe.calls == [str(REPLACEMENT_SESSION)]
    assert (
        rotation_event_count(database, "managed_launch.seat_pid_associated") == 1
    )
    launch = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=replacement_generation,
    )
    assert launch is not None
    assert launch.seat_pid == 4242
    # The foreign generation-99 row is never touched by the association.
    foreign_after = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=99,
    )
    assert foreign_after is not None
    assert foreign_after.seat_pid is None


@pytest.mark.asyncio
async def test_pid_association_pending_when_the_seat_binding_is_missing_or_replaced(
    tmp_path: Path,
) -> None:
    """(a) a seater double whose returned ``binding_id`` names no
    durable row at all -- while a managed launch nonetheless exists for
    the session -- and (b) a seater double whose returned ``binding_id``
    names a REAL row, but one bound to a different session, both refuse
    to guess and stay pending at ``phase="seat_pid"``: the two distinct
    identity-mismatch shapes ``_associate_seat_pid`` guards against,
    never confused with "no launch was ever recorded" (a legacy no-op
    covered elsewhere). Neither sub-scenario writes an association
    event or disturbs the durable seat state each finds; each recovers
    and completes exactly once once a subsequent seat step proves the
    right identity. The two sub-scenarios run in wholly independent
    rotation worlds so neither's durable state can leak into the
    other's assertions."""

    database_a, queue_a, cells_a, handoffs_a, bindings_a, runner_a = (
        build_isolated_rotation_world(tmp_path, subdir="a")
    )
    database_b, queue_b, cells_b, handoffs_b, bindings_b, runner_b = (
        build_isolated_rotation_world(tmp_path, subdir="b")
    )
    try:
        # -- (a): the seat step's answer names no durable binding at all.
        await start_cell(cells_a, queue_a)
        handoff_id_a = submit_handoff(handoffs_a)
        runner_a.emit_handoff_ack = True
        seater_a = GhostBindingSeater(bindings_a, database_a)
        probe_a = RecordingSeatRootProbe(pid=4242)
        rotation_a = make_rotation(
            database_a,
            handoffs_a,
            cells_a,
            bindings_a,
            seater_a,
            seat_root_probe=probe_a,
        )

        first_a = await rotation_a.rotate("cell-demo")

        assert first_a.ok is False
        assert first_a.phase == "seat_pid"
        assert first_a.pending is True
        assert probe_a.calls == []
        assert (
            rotation_event_count(database_a, "managed_launch.seat_pid_associated")
            == 0
        )
        assert pending_marker_phase(database_a, handoff_id_a) == "seat_pid"
        seat_a = bindings_a.active_lead("cell-demo")
        assert seat_a is not None
        assert seat_a.session_id == str(REPLACEMENT_SESSION)
        assert seat_a.state == "active"

        # A repaired seat step -- naming the SAME real binding truthfully
        # this time -- resumes the same durable rotation and completes
        # exactly once.
        seater_a_fixed = LaunchRecordingSeater(bindings_a, database_a)
        rotation_a_fixed = make_rotation(
            database_a,
            handoffs_a,
            cells_a,
            bindings_a,
            seater_a_fixed,
            seat_root_probe=probe_a,
        )

        second_a = await rotation_a_fixed.rotate("cell-demo")

        assert second_a.ok is True
        assert second_a.phase == "complete"
        assert probe_a.calls == [str(REPLACEMENT_SESSION)]
        assert (
            rotation_event_count(database_a, "managed_launch.seat_pid_associated")
            == 1
        )

        # -- (b): the seat step's answer names a REAL binding, but one
        # bound to a different session than the replacement being seated.
        await start_cell(cells_b, queue_b)
        submit_handoff(handoffs_b)
        runner_b.emit_handoff_ack = True
        seater_b = WrongSessionSeater(
            bindings_b, database_b, wrong_session=str(THIRD_SESSION)
        )
        probe_b = RecordingSeatRootProbe(pid=4242)
        rotation_b = make_rotation(
            database_b,
            handoffs_b,
            cells_b,
            bindings_b,
            seater_b,
            seat_root_probe=probe_b,
        )

        first_b = await rotation_b.rotate("cell-demo")

        assert first_b.ok is False
        assert first_b.phase == "seat_pid"
        assert first_b.pending is True
        assert probe_b.calls == []
        assert (
            rotation_event_count(database_b, "managed_launch.seat_pid_associated")
            == 0
        )
        seat_b = bindings_b.active_lead("cell-demo")
        assert seat_b is not None
        # Unchanged by the association refusal: still exactly what the
        # (misbehaving) seat step itself durably wrote.
        assert seat_b.session_id == str(THIRD_SESSION)
        assert seat_b.state == "active"

        # INFRA-302: a plain repaired seat step alone can no longer
        # recover this exact corruption. ``_swap_seats_in`` (the cell
        # transfer's own commit-time proof) refuses to promote a staged
        # seat while the durable "active lead" it would overlay is not
        # genuinely the cell's own incumbent -- a wrong-session active
        # binding sitting in that slot is exactly the corruption it is
        # designed to catch, never silently paper over. An operator/
        # reconciliation correction retires the wrong seat first -- the
        # SAME durable action ``ensure()``'s own "session rotated"
        # retirement would have taken pre-INFRA-302 -- and only then
        # does the repaired seat step (naming the replacement, with no
        # incumbent left to overlap) seat it directly and resume.
        bindings_b.mark_closed(seat_b.binding_id, reason="wrong_session_corrected")
        seater_b_fixed = LaunchRecordingSeater(bindings_b, database_b)
        rotation_b_fixed = make_rotation(
            database_b,
            handoffs_b,
            cells_b,
            bindings_b,
            seater_b_fixed,
            seat_root_probe=probe_b,
        )

        second_b = await rotation_b_fixed.rotate("cell-demo")

        assert second_b.ok is True
        assert second_b.phase == "complete"
        assert probe_b.calls == [str(REPLACEMENT_SESSION)]
        assert (
            rotation_event_count(database_b, "managed_launch.seat_pid_associated")
            == 1
        )
        seat_b_after = bindings_b.active_lead("cell-demo")
        assert seat_b_after is not None
        assert seat_b_after.session_id == str(REPLACEMENT_SESSION)
    finally:
        database_a.close()
        database_b.close()


@pytest.mark.asyncio
async def test_pid_association_keeps_worker_generation_semantics_for_role_evidence(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """After a successful pid association, ``report.binding_generation``
    still equals the cell's ACTIVE ``worker_bindings`` generation --
    unchanged role/package-evidence semantics -- even though the pid
    association itself resolves and keys off a completely different
    counter (the cmux seat binding's own generation)."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = LaunchRecordingSeater(bindings, database)
    probe = RecordingSeatRootProbe(pid=4242)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, seat_root_probe=probe
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert (
        rotation_event_count(database, "managed_launch.seat_pid_associated") == 1
    )

    worker_row = database.execute(
        "SELECT generation FROM worker_bindings WHERE cell_id = ? AND state = 'active'",
        ("cell-demo",),
    ).fetchone()
    assert worker_row is not None
    assert report.binding_generation == int(worker_row["generation"])


# -- reviewer correction 60fa01a0 packet 1: the returned cmux binding
# -- must still be the durable active lead at every step of pid
# -- association and completion, never trusted from an observation
# -- carried across an awaited wait -----------------------------------


def managed_launch_row(
    database: Database, *, cell_id: str, generation: int
) -> dict[str, object]:
    """The WHOLE ``managed_launches`` row for exactly this (cell,
    generation) -- every column, not just ``seat_pid`` -- so a refusal
    proof can assert nothing at all about the row was touched, never
    merely that one column stayed NULL."""

    row = database.execute(
        "SELECT * FROM managed_launches WHERE cell_id = ? AND generation = ?",
        (cell_id, generation),
    ).fetchone()
    assert row is not None
    return dict(row)


def newest_event_sequence(database: Database) -> int:
    return int(database.scalar("SELECT COALESCE(MAX(sequence), 0) FROM events"))


def new_event_types_since(database: Database, *, since_sequence: int) -> list[str]:
    """The ordered ``event_type`` of every event appended after
    ``since_sequence`` -- lets a refusal proof name EXACTLY what grew
    the events table, never just the count of one row under test."""

    rows = database.execute(
        "SELECT event_type FROM events WHERE sequence > ? ORDER BY sequence",
        (since_sequence,),
    ).fetchall()
    return [str(row["event_type"]) for row in rows]


def force_binding_state(database: Database, *, binding_id: str, state: str) -> None:
    """Force one durable ``cmux_surface_bindings`` row's ``state``
    column directly, bypassing the ordinary transition machinery and
    appending no ``cmux_binding.*`` event of its own -- models a
    binding whose row simply is not ``'active'`` at the exact moment
    ``_durable_seat_generation`` inspects it (e.g. a residual/racing
    activation), independent of any legitimate transition the real
    :class:`CmuxSurfaceBindings` API would itself journal."""

    with database.transaction() as connection:
        connection.execute(
            "UPDATE cmux_surface_bindings SET state = ? WHERE binding_id = ?",
            (state, binding_id),
        )


@pytest.mark.asyncio
async def test_pid_association_pending_when_the_returned_binding_closes_during_the_poll_sleep(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """Reviewer correction 60fa01a0 packet 1 reproduction: the EXACT
    cmux binding ``_associate_seat_pid`` was handed is closed
    (``bindings.mark_closed(binding_id, reason="seat_died")``) while the
    pid-polling wait is asleep, and only THEN does a live root become
    available. The observation the first probe call took (``None``) is
    never carried across the sleep: every loop iteration re-proves, from
    durable state, that the exact returned binding is STILL the active
    lead BEFORE ever consulting the probe again -- so the live root that
    appears the instant the seat dies is never treated as evidence for
    it. The rotation stays pending, associates nothing, journals no
    completion, and the seat's own launch row is left byte-for-byte
    untouched."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = LaunchRecordingSeater(bindings, database)
    probe = RecordingSeatRootProbe(pid=None)
    captured: dict[str, object] = {}

    def probing(session_id: str) -> object | None:
        if "wait_start_sequence" not in captured:
            active = bindings.active_lead("cell-demo")
            assert active is not None
            captured["binding_id"] = active.binding_id
            captured["generation"] = int(active.generation)
            captured["wait_start_sequence"] = newest_event_sequence(database)
            captured["launch_before"] = managed_launch_row(
                database, cell_id="cell-demo", generation=int(active.generation)
            )
        return probe(session_id)

    async def close_during_sleep(seconds: float) -> None:
        bindings.mark_closed(str(captured["binding_id"]), reason="seat_died")
        probe.set_pid(4242)

    attributing = ProbeAttributingSurfaces(database, probing)
    rotation = LeadRotation(
        database=database,
        handoffs=handoffs,
        cells=cells,
        bindings=bindings,
        seater=seater,
        worktree_state=lambda project_key: make_worktree_state(),
        registration_wait_seconds=5,
        sleep=close_during_sleep,
        seat_root_probe=attributing.probe,
        seat_surface_processes=attributing,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "seat_pid"
    assert report.pending is True
    assert probe.calls == [str(REPLACEMENT_SESSION)]

    launch_after = managed_launch_row(
        database, cell_id="cell-demo", generation=int(captured["generation"])
    )
    assert launch_after == captured["launch_before"]
    assert launch_after["seat_pid"] is None

    assert rotation_event_count(database, "managed_launch.seat_pid_associated") == 0
    assert rotation_event_count(database, "lead_rotation.completed") == 0
    assert bindings.active_lead("cell-demo") is None

    # Everything written after polling began, named exactly: the test's
    # own injected closure, the one claim renewal the wait iteration
    # performs, and the rotation's own pending marker -- nothing else,
    # and in particular no association or completion event.
    new_types = new_event_types_since(
        database, since_sequence=int(captured["wait_start_sequence"])
    )
    assert new_types == [
        "cmux_binding.closed",
        "lead_rotation.renewed",
        "lead_rotation.pending",
    ]


@pytest.mark.asyncio
async def test_pid_association_pending_when_the_returned_binding_is_replaced_during_the_poll_sleep(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """Sibling of the closure reproduction above: instead of merely
    closing, the exact returned binding is REPLACED during the poll
    sleep -- a new active lead binding for the SAME cell and session is
    bound at the next cmux generation (a real reseat, complete with its
    own managed launch record and re-pinned channel trust), before a
    live root becomes available. The rotation was handed the OLD
    binding id: neither generation's launch row is touched by this
    attempt. Recovery -- a fresh :class:`LeadRotation` over the same
    durable state, whose idempotent seat step is handed the genuinely
    active NEW binding -- completes exactly once and associates the pid
    to the NEW generation's row only; the OLD generation's row is never
    touched, even by recovery."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = LaunchRecordingSeater(bindings, database)
    probe = RecordingSeatRootProbe(pid=None)
    old: dict[str, object] = {}
    new: dict[str, object] = {}

    async def replace_during_sleep(seconds: float) -> None:
        active = bindings.active_lead("cell-demo")
        assert active is not None
        old["binding_id"] = active.binding_id
        old["generation"] = int(active.generation)
        old["launch_before"] = managed_launch_row(
            database, cell_id="cell-demo", generation=int(active.generation)
        )
        bindings.mark_closed(active.binding_id, reason="seat_replaced")
        replacement = bindings.bind_lead(
            project_key="demo",
            cell_id="cell-demo",
            session_id=str(REPLACEMENT_SESSION),
            profile_alias="max-b",
            ref=CmuxSurfaceRef(
                workspace_uuid="ws-replaced", surface_uuid="sf-replaced"
            ),
        )
        new["binding_id"] = replacement.binding_id
        new["generation"] = int(replacement.generation)
        record_managed_launch(
            database,
            cell_id="cell-demo",
            session_id=str(REPLACEMENT_SESSION),
            generation=replacement.generation,
            settings_sha256=None,
            env={},
        )
        # A real ChannelTrustConfirmer re-pins trust to the replacement
        # surface the moment it visibly reseats -- required for the
        # recovery call below to ever reach completion; the ORIGINAL
        # (session-scoped) channel registration from the first seat
        # already covers the registration check unchanged.
        insert_active_trust_anchor(
            database,
            session_id=str(REPLACEMENT_SESSION),
            workspace_uuid=replacement.workspace_uuid,
            surface_uuid=replacement.surface_uuid,
        )
        probe.set_pid(4242)

    attributing = ProbeAttributingSurfaces(database, probe)
    rotation = LeadRotation(
        database=database,
        handoffs=handoffs,
        cells=cells,
        bindings=bindings,
        seater=seater,
        worktree_state=lambda project_key: make_worktree_state(),
        registration_wait_seconds=5,
        sleep=replace_during_sleep,
        seat_root_probe=attributing.probe,
        seat_surface_processes=attributing,
    )

    first = await rotation.rotate("cell-demo")

    assert first.ok is False
    assert first.phase == "seat_pid"
    assert first.pending is True

    old_after_first = managed_launch_row(
        database, cell_id="cell-demo", generation=int(old["generation"])
    )
    assert old_after_first == old["launch_before"]
    assert old_after_first["seat_pid"] is None

    new_after_first = managed_launch_row(
        database, cell_id="cell-demo", generation=int(new["generation"])
    )
    assert new_after_first["seat_pid"] is None

    assert rotation_event_count(database, "managed_launch.seat_pid_associated") == 0
    assert rotation_event_count(database, "lead_rotation.completed") == 0

    recovery_seater = RecordingSeater(bindings, database)
    attributing = ProbeAttributingSurfaces(database, probe)
    recovery = LeadRotation(
        database=database,
        handoffs=handoffs,
        cells=cells,
        bindings=bindings,
        seater=recovery_seater,
        worktree_state=lambda project_key: make_worktree_state(),
        registration_wait_seconds=5,
        seat_root_probe=attributing.probe,
        seat_surface_processes=attributing,
    )

    second = await recovery.rotate("cell-demo")

    assert second.ok is True
    assert second.phase == "complete"
    assert rotation_event_count(database, "managed_launch.seat_pid_associated") == 1
    assert rotation_event_count(database, "lead_rotation.completed") == 1

    new_final = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=int(new["generation"]),
    )
    assert new_final is not None
    assert new_final.seat_pid == 4242

    old_final = managed_launch_row(
        database, cell_id="cell-demo", generation=int(old["generation"])
    )
    assert old_final == old["launch_before"]


class StaleThenActiveSeater(LaunchRecordingSeater):
    """Seats normally -- recording the managed launch exactly like
    :class:`LaunchRecordingSeater` -- then immediately forces that SAME
    durable row to ``state='stale'``: a real, correctly-identified
    binding (same cell, same replacement session, same generation) that
    simply is not ``'active'`` at the moment the rotation inspects it.
    A THIRD identity-mismatch shape distinct from
    :class:`GhostBindingSeater` (no durable row at all) and
    :class:`WrongSessionSeater` (a real row naming someone else)."""

    async def ensure(self, **identity: object) -> object:
        bound = await super().ensure(**identity)
        force_binding_state(
            self._database, binding_id=bound.binding_id, state="stale"
        )
        return bound


@pytest.mark.asyncio
async def test_pid_association_pending_when_the_returned_binding_is_not_yet_active(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """The seat step's answer names a binding whose durable row exists,
    under the right identity, but is not (yet, or no longer)
    ``state='active'`` -- ``_durable_seat_generation`` resolves no
    generation for it, so ``_associate_seat_pid`` refuses immediately:
    pending at ``phase="seat_pid"``, the probe never even consulted,
    zero managed_launches writes beyond the seat step's own no-pid
    record, and no association event. Fixing the SAME row -- never a
    new generation -- back to active lets a plain idempotent seat step
    resume the SAME durable rotation and complete exactly once."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    seater = StaleThenActiveSeater(bindings, database)
    probe = RecordingSeatRootProbe(pid=4242)
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        registration_wait_seconds=5,
        seat_root_probe=probe,
    )

    first = await rotation.rotate("cell-demo")

    assert first.ok is False
    assert first.phase == "seat_pid"
    assert first.pending is True
    assert probe.calls == []
    assert pending_marker_phase(database, handoff_id) == "seat_pid"

    row = database.execute(
        "SELECT binding_id, generation, state FROM cmux_surface_bindings "
        "WHERE cell_id = ? AND role = 'lead' ORDER BY generation DESC LIMIT 1",
        ("cell-demo",),
    ).fetchone()
    assert row is not None
    assert str(row["state"]) == "stale"
    binding_id = str(row["binding_id"])
    generation = int(row["generation"])

    launch = managed_launch_row(database, cell_id="cell-demo", generation=generation)
    assert launch["seat_pid"] is None
    assert rotation_event_count(database, "managed_launch.seat_pid_associated") == 0
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM managed_launches WHERE cell_id = ?",
            ("cell-demo",),
        )
        == 1
    )

    # Fix the SAME row -- same generation, same identity -- back to the
    # active lead a real reseat/reconciliation would leave behind; a
    # plain seater's idempotent ``ensure()`` recognizes it unchanged.
    force_binding_state(database, binding_id=binding_id, state="active")
    recovery_seater = RecordingSeater(bindings, database)
    recovery = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        recovery_seater,
        registration_wait_seconds=5,
        seat_root_probe=probe,
    )

    second = await recovery.rotate("cell-demo")

    assert second.ok is True
    assert second.phase == "complete"
    assert probe.calls == [str(REPLACEMENT_SESSION)]
    assert rotation_event_count(database, "managed_launch.seat_pid_associated") == 1
    assert rotation_event_count(database, "lead_rotation.completed") == 1
    launch_final = newest_launch(
        database,
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        generation=generation,
    )
    assert launch_final is not None
    assert launch_final.seat_pid == 4242


@pytest.mark.asyncio
async def test_completion_refuses_when_the_seat_binding_closes_during_the_registration_wait(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """The completion-time guard (reviewer correction 60fa01a0's second
    half): the returned binding is still genuinely active all the way
    through pid association -- that association legitimately commits --
    but is closed while ``_completion_report`` is next waiting on the
    CHANNEL REGISTRATION (``_replacement_is_registered``), immediately
    before the registration itself lands. ``_journal_completed``
    re-proves the exact binding inside its own completion transaction
    and refuses: pending at ``phase="seat_pid"``, no ``lead_rotation.
    completed`` -- but the pid association that already legitimately
    happened is never undone."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    # registers_channel=False: the seat step leaves NO active channel
    # registration behind, so ``_replacement_is_registered`` genuinely
    # has to wait -- the exact window this test uses to close the seat
    # right after pid association already committed.
    seater = LaunchRecordingSeater(bindings, database, registers_channel=False)
    probe = RecordingSeatRootProbe(pid=4242)
    captured: dict[str, object] = {}

    async def close_after_association(seconds: float) -> None:
        if "closed" in captured:
            return
        captured["closed"] = True
        active = bindings.active_lead("cell-demo")
        assert active is not None
        captured["generation"] = int(active.generation)
        bindings.mark_closed(active.binding_id, reason="seat_died_after_association")
        insert_active_registration(database, session_id=str(REPLACEMENT_SESSION))
        insert_active_trust_anchor(
            database,
            session_id=str(REPLACEMENT_SESSION),
            workspace_uuid=active.workspace_uuid,
            surface_uuid=active.surface_uuid,
        )

    attributing = ProbeAttributingSurfaces(database, probe)
    rotation = LeadRotation(
        database=database,
        handoffs=handoffs,
        cells=cells,
        bindings=bindings,
        seater=seater,
        worktree_state=lambda project_key: make_worktree_state(),
        registration_wait_seconds=5,
        sleep=close_after_association,
        seat_root_probe=attributing.probe,
        seat_surface_processes=attributing,
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "seat_pid"
    assert report.pending is True
    assert "no longer the active lead" in (report.failure or "")
    assert "completion refused" in (report.failure or "")

    assert rotation_event_count(database, "lead_rotation.completed") == 0
    assert rotation_event_count(database, "managed_launch.seat_pid_associated") == 1

    assert bindings.active_lead("cell-demo") is None

    launch = managed_launch_row(
        database, cell_id="cell-demo", generation=int(captured["generation"])
    )
    assert launch["cell_id"] == "cell-demo"
    assert launch["session_id"] == str(REPLACEMENT_SESSION)
    assert launch["seat_pid"] == 4242


def _queue_items(database: Database) -> list[str]:
    """Host-wide rotation queue rows, FIFO order (INFRA-302)."""

    rows = database.execute(
        "SELECT cell_id FROM rotation_queue ORDER BY position ASC"
    ).fetchall()
    return [str(row["cell_id"]) for row in rows]


def _submit_cell_handoff(handoffs: HandoffService, cell_id: str) -> str:
    document = HandoffDocument(
        cell_id=cell_id,
        objective=f"Finish {cell_id}",
        status="ready to rotate",
        decisions=["compose from existing primitives"],
        branch="feature/infra-197",
        commits=["deadbeef"],
        pull_request="https://example.invalid/pr/1",
        modified_files=["src/hermes_orchestrator/lead_rotation.py"],
        tests=[HandoffTest(command="pytest", outcome="passed")],
        blockers=[],
        remaining_steps=["seat the replacement"],
        commands=["pytest"],
        environment_notes=["none"],
        risks=[],
        next_action="run the seat phase",
    )
    return handoffs.submit(document).handoff_id


@pytest.mark.asyncio
async def test_two_project_rotations_are_serialized_through_one_host_queue(
    database: Database,
    profiles: ProfilePool,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """INFRA-302 duplicate-selection incident: two projects requesting
    rotation at the same time become ORDERED items of one host-wide
    FIFO. Only the head launches; the second is refused at phase
    ``queued`` with zero effects while the head owns the worker, and
    once the head has committed the only free subscription the second
    holds at ``waiting_for_capacity`` -- never selecting the head's
    profile -- until a genuinely eligible profile appears."""

    queue = QueueService(database, EventStore(database), {"alpha", "beta"})
    cell_ids = iter(["cell-alpha", "cell-beta"])
    session_ids = iter(
        [
            UUID("11111111-1111-4111-8111-111111111111"),
            UUID("11111111-1111-4111-8111-222222222222"),
        ]
    )
    replacement_ids = iter(
        [
            UUID("22222222-2222-4222-8222-111111111111"),
            UUID("22222222-2222-4222-8222-222222222222"),
        ]
    )
    runner.database = database
    runner.emit_handoff_ack = True
    cells = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"alpha": tmp_path / "alpha", "beta": tmp_path / "beta"},
        session_ids=lambda: next(session_ids),
        cell_ids=lambda: next(cell_ids),
        now=lambda: NOW,
        handoffs=handoffs,
        replacement_session_ids=lambda: next(replacement_ids),
    )
    for issue, project in (("ENG-1", "alpha"), ("ENG-2", "beta")):
        queue.admit(
            AdmissionRequest(
                issue_id=issue,
                project_key=project,
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"chat-{issue}",
            )
        )
        assert (await cells.dispatch(issue)).status == "working"
    # alpha sits on max-a, beta on max-b -- both capped (cooling down),
    # as in the live incident -- so exactly ONE free subscription (max-c)
    # remains once max-d is marked ineligible.
    profiles.set_cooldown("max-a", NOW + timedelta(days=7))
    profiles.set_cooldown("max-b", NOW + timedelta(days=7))
    profiles.record_health(
        ProfileHealth(
            profile_alias="max-d", eligible=False, reason="auth", last_checked_at=NOW
        )
    )
    alpha_handoff = _submit_cell_handoff(handoffs, "cell-alpha")
    beta_handoff = _submit_cell_handoff(handoffs, "cell-beta")

    head_cells = CountingCells(cells)
    head_cells.stall_next = True
    head = make_rotation(database, handoffs, head_cells, bindings, seater)
    second_cells = CountingCells(cells)
    second_seater = RecordingSeater(bindings, database)
    second = make_rotation(database, handoffs, second_cells, bindings, second_seater)

    task = asyncio.create_task(head.rotate("cell-alpha"))
    while head_cells.rotate_calls == 0:
        await asyncio.sleep(0)
    assert _queue_items(database) == ["cell-alpha"]

    queued = await second.rotate("cell-beta")

    # Simultaneous requests became ordered queue items; the second
    # neither claimed, transferred, nor launched anything.
    assert queued.ok is False
    assert queued.phase == "queued"
    assert "cell-alpha" in (queued.failure or "")
    assert _queue_items(database) == ["cell-alpha", "cell-beta"]
    assert second_cells.rotate_calls == 0
    assert second_seater.calls == []
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'lead_rotation.attempt' "
        "AND aggregate_id = ?",
        (beta_handoff,),
    ) == 0

    head_cells.release.set()
    completed = await task

    assert completed.ok is True
    assert completed.phase == "complete"
    assert completed.profile == "max-c"
    assert _queue_items(database) == ["cell-beta"]

    waiting = await second.rotate("cell-beta")

    # The head's subscription is committed; the second cannot select it
    # and holds durably without launching.
    assert waiting.ok is False
    assert waiting.phase == "waiting_for_capacity"
    assert second_seater.calls == []
    assert _queue_items(database) == ["cell-beta"]
    assert database.scalar(
        "SELECT waiting_since FROM rotation_queue WHERE cell_id = 'cell-beta'"
    ) is not None
    assert database.scalar(
        "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-beta'"
    ) == "max-b"
    assert database.scalar(
        "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-alpha'"
    ) == "max-c"
    # The daemon drains the head item -- paced by the capacity-retry
    # bound: a fresh wait marker is not yet due, an aged one is.
    from hermes_orchestrator.cli import _pending_rotation_work

    assert _pending_rotation_work(database) == ()
    aged = datetime.now(UTC) - timedelta(seconds=CAPACITY_RETRY_SECONDS + 1)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE rotation_queue SET waiting_since = ? WHERE cell_id = 'cell-beta'",
            (aged.isoformat(),),
        )
    assert _pending_rotation_work(database) == (
        ("queued", "cell-beta", "beta", beta_handoff),
    )

    # A later genuinely eligible profile lets the SAME queued item rotate.
    profiles.record_health(
        ProfileHealth(
            profile_alias="max-d", eligible=True, reason="eligible", last_checked_at=NOW
        )
    )
    resumed = await second.rotate("cell-beta")

    assert resumed.ok is True
    assert resumed.phase == "complete"
    assert resumed.profile == "max-d"
    assert _queue_items(database) == []
    assert len(seater.calls) == 1
    assert len(second_seater.calls) == 1
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 2
    assert alpha_handoff != beta_handoff


# -- Merger correction ec3302f2 packet 7 (queue ownership) ---------------


@pytest.mark.asyncio
async def test_duplicate_head_invocation_never_releases_the_owned_item(
    database: Database,
    profiles: ProfilePool,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """A second, duplicate invocation of the SAME head cell while its
    claim is open must never dequeue or otherwise disturb the owned
    item: it is refused at phase "claim", side-effect free. A
    request for a second, different project still becomes an ordered
    queue item behind it."""

    queue = QueueService(database, EventStore(database), {"alpha", "beta"})
    cell_ids = iter(["cell-alpha", "cell-beta"])
    session_ids = iter(
        [
            UUID("11111111-1111-4111-8111-111111111111"),
            UUID("11111111-1111-4111-8111-222222222222"),
        ]
    )
    replacement_ids = iter(
        [
            UUID("22222222-2222-4222-8222-111111111111"),
            UUID("22222222-2222-4222-8222-222222222222"),
        ]
    )
    runner.database = database
    runner.emit_handoff_ack = True
    cells = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"alpha": tmp_path / "alpha", "beta": tmp_path / "beta"},
        session_ids=lambda: next(session_ids),
        cell_ids=lambda: next(cell_ids),
        now=lambda: NOW,
        handoffs=handoffs,
        replacement_session_ids=lambda: next(replacement_ids),
    )
    for issue, project in (("ENG-1", "alpha"), ("ENG-2", "beta")):
        queue.admit(
            AdmissionRequest(
                issue_id=issue,
                project_key=project,
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"chat-{issue}",
            )
        )
        assert (await cells.dispatch(issue)).status == "working"
    alpha_handoff = _submit_cell_handoff(handoffs, "cell-alpha")

    head_cells = CountingCells(cells)
    head_cells.stall_next = True
    head = make_rotation(database, handoffs, head_cells, bindings, seater)

    task = asyncio.create_task(head.rotate("cell-alpha"))
    while head_cells.rotate_calls == 0:
        await asyncio.sleep(0)
    assert _queue_items(database) == ["cell-alpha"]

    duplicate_cells = CountingCells(cells)
    duplicate_seater = RecordingSeater(bindings, database)
    duplicate = make_rotation(
        database, handoffs, duplicate_cells, bindings, duplicate_seater
    )
    duplicate_report = await duplicate.rotate("cell-alpha")

    assert duplicate_report.ok is False
    assert duplicate_report.phase == "claim"
    assert _queue_items(database) == ["cell-alpha"]
    assert duplicate_cells.rotate_calls == 0
    assert duplicate_seater.calls == []
    assert database.scalar(
        "SELECT waiting_since FROM rotation_queue WHERE cell_id = 'cell-alpha'"
    ) is None

    beta_handoff = _submit_cell_handoff(handoffs, "cell-beta")
    beta_seater = RecordingSeater(bindings, database)
    beta_rotation = make_rotation(database, handoffs, cells, bindings, beta_seater)
    beta_report = await beta_rotation.rotate("cell-beta")

    assert beta_report.ok is False
    assert beta_report.phase == "queued"
    assert _queue_items(database) == ["cell-alpha", "cell-beta"]
    assert beta_seater.calls == []
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'lead_rotation.attempt' "
        "AND aggregate_id = ?",
        (beta_handoff,),
    ) == 0

    head_cells.release.set()
    completed = await task

    assert completed.ok is True
    assert completed.phase == "complete"
    assert _queue_items(database) == ["cell-beta"]
    assert alpha_handoff != beta_handoff


@pytest.mark.asyncio
async def test_failed_acknowledgement_retains_the_same_item_and_blocks_a_second_rotation(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """INFRA-302's equivalent of the old headless-acknowledgement
    failure: the replacement's visible seat is staged and proven, but
    the cell transfer commit itself is refused (e.g. a permit consumed
    elsewhere). The SAME queue item is retained behind it, stamped for
    retry, with the incumbent's session/profile untouched. While that
    first invocation still owns the worker (stalled just ahead of the
    refusal) a second invocation for the same cell is refused at phase
    "claim" with zero effects; once the refused invocation returns, its
    claimed attempt closes as blocked, and a fresh retry resumes the
    SAME staged seat and completes -- releasing the item with exactly
    one completion."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True

    head_cells = StallThenRefuseCells(cells, refusal="permit consumed elsewhere")
    head_cells.stall_next = True
    rotation = make_rotation(database, handoffs, head_cells, bindings, seater)

    task = asyncio.create_task(rotation.rotate("cell-demo"))
    while head_cells.rotate_calls == 0:
        await asyncio.sleep(0)

    # A duplicate invocation while the first still owns the worker (its
    # claim held, its staged seat proven but not yet committed) is
    # refused at phase "claim", side-effect free: it never even touches
    # the seater.
    duplicate_cells = CountingCells(cells)
    duplicate_seater = RecordingSeater(bindings, database)
    duplicate = make_rotation(
        database, handoffs, duplicate_cells, bindings, duplicate_seater
    )
    duplicate_report = await duplicate.rotate("cell-demo")

    assert duplicate_report.ok is False
    assert duplicate_report.phase == "claim"
    assert duplicate_cells.rotate_calls == 0
    assert duplicate_seater.calls == []
    assert database.scalar(
        "SELECT waiting_since FROM rotation_queue WHERE cell_id = 'cell-demo'"
    ) is None

    head_cells.release.set()
    report = await task

    assert report.ok is False
    assert report.phase == "transfer"
    assert "permit consumed elsewhere" in (report.failure or "")

    row = database.execute(
        "SELECT position, handoff_id, waiting_since FROM rotation_queue "
        "WHERE cell_id = 'cell-demo'"
    ).fetchone()
    assert row is not None
    assert str(row["handoff_id"]) == handoff_id
    assert row["waiting_since"] is not None
    held_position = int(row["position"])
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    assert database.scalar(
        "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "max-a"

    from hermes_orchestrator.cli import _pending_rotation_work

    # A refused transfer closes its claimed attempt as blocked: the
    # daemon's "attempt" bucket paces nothing further and the item's
    # freshly-stamped ``waiting_since`` is not yet due either.
    assert _pending_rotation_work(database) == ()

    retry_seater = RecordingSeater(bindings, database)
    retry = make_rotation(database, handoffs, cells, bindings, retry_seater)
    retried = await retry.rotate("cell-demo")

    assert retried.ok is True
    assert retried.phase == "complete"
    assert _queue_items(database) == []
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1
    assert held_position >= 0


# -- INFRA-302 operator correction: visible takeover, end to end --------


@pytest.mark.asyncio
async def test_visible_takeover_activates_the_replacement_and_retires_the_incumbent_in_order(  # noqa: E501
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """The operator correction ("replacement is a visible takeover") end
    to end, at the rotation level: after a successful takeover the
    cell's active lead cmux binding (``bindings.active_lead``) is the
    REPLACEMENT's session/profile, and the incumbent's seat is closed
    via ``seater.close_retired`` only AFTER the ``project_cell.rotated``
    transfer is durably journaled -- proven on the durable event log,
    never merely on call order. A SEPARATE rotation whose transfer
    commit is refused never closes the incumbent's seat at all: close_
    retired is reached only downstream of a commit that actually
    succeeds."""

    replacement_ids = iter([REPLACEMENT_SESSION, THIRD_SESSION])
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path, replacement_ids
    )
    await start_cell(cells, queue)

    # A genuine incumbent cmux seat to retire (``start_cell`` alone
    # never binds one).
    incumbent_binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )

    handoff_id = submit_handoff(handoffs)
    seater = RecordingSeater(bindings, database)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"

    # The cell's active lead cmux binding is the replacement's -- not
    # the incumbent's -- session and profile.
    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert active.session_id == str(REPLACEMENT_SESSION)
    assert active.profile_alias == report.profile

    # The incumbent's seat was closed via close_retired, and only AFTER
    # the transfer was durably journaled.
    assert seater.close_retired_calls == [incumbent_binding.binding_id]
    rotated_sequence = database.scalar(
        "SELECT sequence FROM events WHERE event_type = 'project_cell.rotated' "
        "AND aggregate_id = 'cell-demo' ORDER BY sequence DESC LIMIT 1"
    )
    closed_sequence = database.scalar(
        "SELECT sequence FROM events WHERE event_type = 'cmux_binding.closed' "
        "AND aggregate_id = ?",
        (incumbent_binding.binding_id,),
    )
    assert rotated_sequence is not None
    assert closed_sequence is not None
    assert int(rotated_sequence) < int(closed_sequence)

    # A second rotation whose transfer commit is refused never touches
    # the (now-)incumbent's seat: close_retired is never reached, and
    # the active binding stays exactly what it was before the attempt.
    second_handoff_id = submit_handoff(handoffs)
    assert second_handoff_id != handoff_id
    refusing_cells = StallThenRefuseCells(cells, refusal="permit consumed elsewhere")
    refusing_cells.stall_next = True
    refusing_cells.release.set()  # no real stall needed -- refuse at once
    refused_seater = RecordingSeater(bindings, database)
    refused_rotation = make_rotation(
        database, handoffs, refusing_cells, bindings, refused_seater
    )

    refused = await refused_rotation.rotate("cell-demo")

    assert refused.ok is False
    assert refused.phase == "transfer"
    assert refused_seater.close_retired_calls == []
    still_active = bindings.active_lead("cell-demo")
    assert still_active is not None
    assert still_active.binding_id == active.binding_id
    assert still_active.session_id == str(REPLACEMENT_SESSION)
    assert still_active.state == "active"
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1


class _RelabelingRecordingSeater(RecordingSeater):
    """INFRA-281: a ``RecordingSeater`` variant that overrides the
    required ``relabel_promoted`` hook (the base class's is a no-op) so
    a test can prove ``LeadRotation._completion_report`` actually
    invokes it -- through a real ``rotate()`` call -- and record the
    exact order relative to ``close_retired``."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.relabel_promoted_calls: list[str] = []
        # Interleaved (kind, binding_id) record across both hooks, in
        # the exact order LeadRotation invoked them -- proves ordering
        # without relying on any durable event (relabel_promoted, being
        # a cosmetic rename, never journals one).
        self.calls_order: list[tuple[str, str]] = []

    async def relabel_promoted(self, binding: object) -> None:
        binding_id = str(binding.binding_id)  # type: ignore[attr-defined]
        self.relabel_promoted_calls.append(binding_id)
        self.calls_order.append(("relabel_promoted", binding_id))

    async def close_retired(self, retired: object) -> bool:
        result = await super().close_retired(retired)
        self.calls_order.append(("close_retired", str(retired.binding_id)))  # type: ignore[attr-defined]
        return result


@pytest.mark.asyncio
async def test_visible_takeover_relabels_the_promoted_seat_before_retiring_the_incumbent(  # noqa: E501
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """INFRA-281: when the seater provides the optional ``relabel_
    promoted`` hook, a successful staged takeover invokes it exactly
    once, for the promoted (replacement) binding -- and only AFTER the
    transfer is durably journaled, BEFORE the incumbent's seat is
    retired via ``close_retired`` (matching production's ordering: the
    plain title only makes sense once the pane has actually been
    promoted, and it is restored before the old pane disappears)."""

    replacement_ids = iter([REPLACEMENT_SESSION])
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path, replacement_ids
    )
    await start_cell(cells, queue)

    incumbent_binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )

    submit_handoff(handoffs)
    seater = _RelabelingRecordingSeater(bindings, database)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"

    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert active.session_id == str(REPLACEMENT_SESSION)

    assert seater.relabel_promoted_calls == [active.binding_id]
    assert seater.close_retired_calls == [incumbent_binding.binding_id]

    # relabel_promoted fires before close_retired -- both against the
    # fake's own call log, since the fake performs each synchronously
    # in the order LeadRotation invokes them.
    relabel_index = seater.calls_order.index(("relabel_promoted", active.binding_id))
    retire_index = seater.calls_order.index(
        ("close_retired", incumbent_binding.binding_id)
    )
    assert relabel_index < retire_index


@pytest.mark.asyncio
async def test_staged_takeover_completes_with_rebound_trust_across_a_changed_immutable_prompt_path(  # noqa: E501
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """INFRA-281: a legitimate runtime generation bump moves the
    replacement's bound immutable ``runtimes/<generation>/prompts/
    claude-lead.md`` entry onto a NEW canonical path (see
    ``_same_runtime_prompt`` in channel_trust.py) while every content
    fact stays identical -- a real ``ChannelTrustAnchors.rebind`` carry
    forward, distinct from drift. The staged (INFRA-302 visible-takeover)
    transfer still completes and reports the carried-forward ``"rebound"``
    trust outcome, exactly like an unchanged-path rebind, never stranded
    behind the incumbent's now-obsolete launch template."""

    # Real wall clock (see ``make_cells_with_replacements``): the staged
    # seat's first-turn permit is proven against real time by
    # ``CmuxSurfaceBindings``'s default clock, not this service's own
    # ``now`` -- a frozen historical ``NOW`` would make the permit look
    # already expired.
    cells = make_cells_with_replacements(
        database,
        queue,
        profiles,
        runner,
        handoffs,
        tmp_path,
        iter([REPLACEMENT_SESSION]),
    )
    await start_cell(cells, queue)
    incumbent_binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    old_generation_path = (
        "/opt/hermes/runtimes/" + ("d" * 40) + "/prompts/claude-lead.md"
    )
    new_generation_path = (
        "/opt/hermes/runtimes/" + ("e" * 40) + "/prompts/claude-lead.md"
    )
    incumbent_anchor_id = insert_active_trust_anchor(
        database,
        session_id=str(SESSION_ID),
        workspace_uuid=incumbent_binding.workspace_uuid,
        surface_uuid=incumbent_binding.surface_uuid,
        canonical_entry_path=old_generation_path,
    )

    handoff_id = submit_handoff(handoffs)
    seater = RecordingSeater(
        bindings, database, trust_canonical_entry_path=new_generation_path
    )
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.trust == "rebound"
    assert report.replacement_session == str(REPLACEMENT_SESSION)

    # The replacement is the one active lead seat, bound at the NEW
    # canonical path -- proven on the real cmux binding, not the fake's
    # own bookkeeping.
    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert active.session_id == str(REPLACEMENT_SESSION)

    successor_anchor = database.execute(
        "SELECT canonical_entry_path, session_id FROM channel_trust_anchors "
        "WHERE cell_id = 'cell-demo' AND state = 'active'"
    ).fetchone()
    assert successor_anchor is not None
    assert str(successor_anchor["session_id"]) == str(REPLACEMENT_SESSION)
    assert str(successor_anchor["canonical_entry_path"]) == new_generation_path
    assert str(successor_anchor["canonical_entry_path"]) != old_generation_path

    # The incumbent's own (now-superseded generation's) anchor is
    # retired, never left dangling as a second active row.
    assert database.execute(
        "SELECT state FROM channel_trust_anchors WHERE anchor_id = ?",
        (incumbent_anchor_id,),
    ).fetchone()["state"] == "retired"
    assert seater.close_retired_calls == [incumbent_binding.binding_id]
    assert handoffs.get(handoff_id).state == "acknowledged"


@pytest.mark.asyncio
async def test_staged_takeover_refuses_a_non_canonical_replacement_path(
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """INFRA-281: the staged replacement registers on the hermes-control
    channel, but the live gate's ``canonical_path`` re-proof never lands
    a matching trust anchor -- a genuine non-canonical drift, not a
    legitimate generation rebind. The staged (INFRA-302 visible-takeover)
    transfer stays refused at ``phase="channel_trust"``: the incumbent
    keeps the cell throughout, its own anchor is untouched, and the
    staged residual seat is left registered and recoverable but is
    NEVER promoted to active or closed -- ``cells.rotate`` (the actual
    transfer commit) and ``seater.close_retired`` are only reached
    downstream of a proven trust outcome."""

    cells = make_cells_with_replacements(
        database,
        queue,
        profiles,
        runner,
        handoffs,
        tmp_path,
        iter([REPLACEMENT_SESSION]),
    )
    await start_cell(cells, queue)
    incumbent_binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    incumbent_anchor_id = insert_active_trust_anchor(
        database,
        session_id=str(SESSION_ID),
        workspace_uuid=incumbent_binding.workspace_uuid,
        surface_uuid=incumbent_binding.surface_uuid,
    )

    handoff_id = submit_handoff(handoffs)
    seater = RecordingSeater(bindings, database, establishes_trust=False)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, registration_wait_seconds=0
    )
    control = ControlOperations(database, events=EventStore(database))
    receipt = control.record(
        kind="channel.approval_required",
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        result={
            "first_failure": "canonical_path",
            "session_id": str(REPLACEMENT_SESSION),
            "stale_anchor_id": incumbent_anchor_id,
        },
        reason=(
            "CHANNEL CONFIRMATION REQUIRED: canonical_path check did not "
            "match the trusted anchor"
        ),
    )

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.phase == "channel_trust"
    assert report.trust == "confirmation_required"
    assert report.trust_receipt == receipt.operation_id
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 0

    # The incumbent is still the cell's one active lead seat.
    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert active.binding_id == incumbent_binding.binding_id
    assert active.session_id == str(SESSION_ID)

    # The staged replacement is registered (a real residual write-ahead
    # binding) but never promoted.
    staged = bindings.lead_seat_for("cell-demo", str(REPLACEMENT_SESSION))
    assert staged is not None
    assert staged.state == "residual"

    # The incumbent's own anchor is left completely untouched, and the
    # takeover never closes its seat.
    assert database.execute(
        "SELECT state FROM channel_trust_anchors WHERE anchor_id = ?",
        (incumbent_anchor_id,),
    ).fetchone()["state"] == "active"
    assert seater.close_retired_calls == []
    assert handoffs.get(handoff_id).state == "acknowledged"


class _DenyingCloseSeater(RecordingSeater):
    """INFRA-281 (S4): a ``RecordingSeater`` whose ``close_retired`` can
    be toggled to simulate the incumbent's own pane/session close
    failing or crashing (``allow_close=False``) -- it neither marks the
    retired binding closed nor records the call, leaving it exactly
    'residual', matching what ``CmuxSurfaceBindings.swap_within`` alone
    leaves behind after a transfer commit. Flipping ``allow_close`` back
    to True lets a later retry (``_resolve_incumbent_close``, invoked
    from either ``_completion_report`` or ``_already_completed_report``)
    succeed exactly as ``CmuxResidualSweep`` would converge it."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # type: ignore[arg-type]
        self.allow_close = True

    async def close_retired(self, retired: object) -> bool:
        if not self.allow_close:
            return False
        return await super().close_retired(retired)


@pytest.mark.asyncio
async def test_completion_report_derives_successor_acknowledged_and_incumbent_close_pending(  # noqa: E501
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """INFRA-281 (S4): a normal successful takeover's completion report
    carries ``successor_acknowledged=True`` (the replacement's own
    continuation commitment, ``handoffs.state == "acknowledged"``,
    already durable by the time ``_completion_report`` returns) and
    ``incumbent_close_pending=False`` (the incumbent's seat was closed
    in the same call, so no genuinely-residual lead binding is left
    for this cell) -- both DERIVED from durable state, not a new
    journal event (decision D3)."""

    replacement_ids = iter([REPLACEMENT_SESSION])
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path, replacement_ids
    )
    await start_cell(cells, queue)
    bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    handoff_id = submit_handoff(handoffs)
    seater = RecordingSeater(bindings, database)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.successor_acknowledged is True
    assert report.incumbent_close_pending is False
    assert handoffs.get(handoff_id).state == "acknowledged"


@pytest.mark.asyncio
async def test_replayed_completion_report_rederives_the_identical_successor_and_close_fields(  # noqa: E501
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """INFRA-281 (S4): a replayed rotate-lead over an already-completed
    handoff (``_already_completed_report``'s fast path) re-derives the
    same ``successor_acknowledged``/``incumbent_close_pending`` answer
    from the same durable rows -- no new journal event, no drift
    between the first report and the replay."""

    replacement_ids = iter([REPLACEMENT_SESSION])
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path, replacement_ids
    )
    await start_cell(cells, queue)
    bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    handoff_id = submit_handoff(handoffs)
    seater = RecordingSeater(bindings, database)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    first = await rotation.rotate("cell-demo")
    assert first.ok is True
    assert first.phase == "complete"
    assert first.successor_acknowledged is True
    assert first.incumbent_close_pending is False

    # Simulate the crash window between a completed rotation's own
    # journal and its queue release (Merger correction ec3302f2 packet
    # 8): the still-present item naming this exact handoff is what
    # routes the next call through ``_already_completed_report``'s fast
    # path instead of the ordinary fresh-handoff request.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue (cell_id, handoff_id) VALUES (?, ?)",
            ("cell-demo", handoff_id),
        )

    replay_seater = RecordingSeater(bindings, database)
    replay_rotation = make_rotation(database, handoffs, cells, bindings, replay_seater)
    replay = await replay_rotation.rotate("cell-demo")

    assert replay.ok is True
    assert replay.phase == "already_completed"
    assert replay.successor_acknowledged == first.successor_acknowledged
    assert replay.incumbent_close_pending == first.incumbent_close_pending
    assert replay.successor_acknowledged is True
    assert replay.incumbent_close_pending is False
    # The replay is a pure re-derivation: no seat calls at all (the
    # incumbent was already closed by the first rotate, so the fresh
    # seater's own close_retired is never invoked) and no second
    # rotation-level journal entry.
    assert replay_seater.calls == []
    assert replay_seater.close_retired_calls == []
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1


@pytest.mark.asyncio
async def test_crash_between_rotate_commit_and_close_retired_reports_pending_then_a_rerun_converges(  # noqa: E501
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """INFRA-281 (S4): the transfer commits (``project_cell.rotated`` is
    durably journaled, the replacement is the cell's active lead) but
    the incumbent's own pane/session close crashes or is denied before
    it completes -- the completion report still returns ``ok=True``
    (the rotation itself succeeded) with ``incumbent_close_pending=
    True``. A later rerun of the SAME rotation (replayed through
    ``_already_completed_report``'s fast path, since the handoff is
    already acknowledged and the incumbent session already matches the
    replacement) retries the idempotent close, converges, and reports
    ``incumbent_close_pending=False`` -- with no second rotation-level
    journal entry."""

    replacement_ids = iter([REPLACEMENT_SESSION])
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path, replacement_ids
    )
    await start_cell(cells, queue)
    incumbent_binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    handoff_id = submit_handoff(handoffs)
    seater = _DenyingCloseSeater(bindings, database)
    seater.allow_close = False
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    crashed = await rotation.rotate("cell-demo")

    assert crashed.ok is True
    assert crashed.phase == "complete"
    assert crashed.successor_acknowledged is True
    assert crashed.incumbent_close_pending is True
    # The transfer itself is durably committed and the incumbent's seat
    # is left exactly 'residual' -- not closed, not stranded active.
    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert active.session_id == str(REPLACEMENT_SESSION)
    assert database.execute(
        "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
        (incumbent_binding.binding_id,),
    ).fetchone()["state"] == "residual"
    assert seater.close_retired_calls == []
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1

    # Simulate the crash window between the completed rotation's own
    # journal and its queue release (Merger correction ec3302f2 packet
    # 8), exactly as ``test_crash_between_completion_and_dequeue_
    # releases_the_item_exactly_once_on_replay`` does -- the still-
    # present item naming this handoff is what routes the rerun through
    # ``_already_completed_report``'s fast path, which is where the
    # retried ``_resolve_incumbent_close`` lives.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue (cell_id, handoff_id) VALUES (?, ?)",
            ("cell-demo", handoff_id),
        )

    seater.allow_close = True
    rerun = await rotation.rotate("cell-demo")

    assert rerun.ok is True
    assert rerun.phase == "already_completed"
    assert rerun.incumbent_close_pending is False
    assert seater.close_retired_calls == [incumbent_binding.binding_id]
    assert database.execute(
        "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
        (incumbent_binding.binding_id,),
    ).fetchone()["state"] == "closed"
    # Still exactly one rotation-level journal entry -- the retried
    # close is a pure idempotent cleanup, never a second rotation.
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1


class _FailingClosePort:
    """INFRA-281 review correction eebec598 packet 2: the minimal cmux
    port ``CmuxResidualSweep.tick`` touches -- reachable, but every
    workspace close is refused (a transient cmux denial)."""

    def __init__(self) -> None:
        self.close_attempts: list[str] = []

    async def ping(self) -> None:
        return None

    async def close_workspace(self, workspace_uuid: str) -> None:
        self.close_attempts.append(workspace_uuid)
        raise cmux.CmuxUnavailable("cmux refused the close")

    async def read_screen(self, ref: object, *, lines: int = 60) -> str:
        return ""


@pytest.mark.asyncio
async def test_failed_sweep_tick_keeps_incumbent_close_pending_and_retried(
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """INFRA-281 review correction eebec598 packet 2: after the takeover
    commits, ``close_retired`` fails AND one ``CmuxResidualSweep`` tick
    also fails to close the retired incumbent -- appending its own
    ``retired_surface_close_failed:1`` receipt on top of
    ``takeover_close_pending``. The binding is still residual, so a
    replayed rotate-lead must still report ``incumbent_close_pending=
    True`` and keep retrying the close, then converge once it succeeds."""

    replacement_ids = iter([REPLACEMENT_SESSION])
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path, replacement_ids
    )
    await start_cell(cells, queue)
    incumbent_binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    handoff_id = submit_handoff(handoffs)
    seater = _DenyingCloseSeater(bindings, database)
    seater.allow_close = False
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    crashed = await rotation.rotate("cell-demo")
    assert crashed.ok is True
    assert crashed.incumbent_close_pending is True

    port = _FailingClosePort()
    sweep = CmuxResidualSweep(bindings=bindings, port=port, database=database)
    swept = await sweep.tick()
    assert port.close_attempts == ["ws-incumbent"]
    assert swept.still_residual == (
        (incumbent_binding.binding_id, "retired_surface_close_failed:1"),
    )
    # The retry receipt is now the binding's latest reason.
    assert database.scalar(
        "SELECT json_extract(payload_json, '$.reason') FROM events "
        "WHERE aggregate_type = 'cmux_binding' AND aggregate_id = ? "
        "ORDER BY sequence DESC LIMIT 1",
        (incumbent_binding.binding_id,),
    ) == "retired_surface_close_failed:1"
    assert [b.binding_id for b in bindings.takeover_residual_for_cell(
        "cell-demo"
    )] == [incumbent_binding.binding_id]

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue (cell_id, handoff_id) VALUES (?, ?)",
            ("cell-demo", handoff_id),
        )
    retry_calls: list[str] = []
    original_close = seater.close_retired

    async def counting_close(retired: object) -> bool:
        retry_calls.append(retired.binding_id)  # type: ignore[attr-defined]
        return await original_close(retired)

    seater.close_retired = counting_close  # type: ignore[method-assign]
    still_denied = await rotation.rotate("cell-demo")

    assert still_denied.ok is True
    assert still_denied.phase == "already_completed"
    assert still_denied.incumbent_close_pending is True
    assert retry_calls == [incumbent_binding.binding_id]

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue (cell_id, handoff_id) "
            "VALUES (?, ?) ON CONFLICT DO NOTHING",
            ("cell-demo", handoff_id),
        )
    seater.allow_close = True
    converged = await rotation.rotate("cell-demo")

    assert converged.incumbent_close_pending is False
    assert retry_calls == [incumbent_binding.binding_id] * 2
    assert database.execute(
        "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
        (incumbent_binding.binding_id,),
    ).fetchone()["state"] == "closed"
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1


@pytest.mark.asyncio
async def test_resolve_incumbent_close_ignores_an_unrelated_write_ahead_residual(
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """INFRA-281 pre-submit critique finding 1: ``_resolve_incumbent_
    close`` must only ever act on the incumbent THIS cell's own
    committed takeover retired (a 'residual' lead binding whose reason
    is ``"takeover_close_pending"``) -- never an ordinary ``ensure()``
    write-ahead residual (reason ``"activation_pending"``) for an
    unrelated seat still mid-launch, even though both are plain
    'residual' lead rows for the same cell and a naive
    ``residual_for_cell`` scan cannot tell them apart.

    A genuine takeover completes and cleanly closes its own incumbent
    first (baseline: ``incumbent_close_pending`` already False). A
    SEPARATE, unrelated write-ahead residual is then durably left for
    the SAME cell -- exactly what a crashed ordinary reseat's ``bind_
    intent`` leaves mid-launch, with no active lead of its own yet.
    Replaying the completed rotation (``_already_completed_report``'s
    fast path) must still report ``incumbent_close_pending=False`` and
    must never call ``close_retired`` on that unrelated row -- closing
    it would tear down a seat that is still starting up."""

    replacement_ids = iter([REPLACEMENT_SESSION])
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path, replacement_ids
    )
    await start_cell(cells, queue)
    bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    handoff_id = submit_handoff(handoffs)
    seater = RecordingSeater(bindings, database)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    first = await rotation.rotate("cell-demo")
    assert first.ok is True
    assert first.phase == "complete"
    assert first.incumbent_close_pending is False

    # A totally unrelated ordinary reseat crashes mid-launch: its
    # write-ahead intent is bound (reason "activation_pending") but
    # never promoted to active -- no active lead for it yet, and no
    # relation whatsoever to the takeover just completed above.
    ghost_intent = bindings.record_intent(
        project_key="demo",
        cell_id="cell-demo",
        session_id="ghost-mid-launch-session",
        profile_alias="max-b",
    )
    ghost_binding = bindings.bind_intent(
        ghost_intent.intent_id,
        ref=CmuxSurfaceRef(workspace_uuid="ws-ghost", surface_uuid="sf-ghost"),
    )
    assert database.execute(
        "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
        (ghost_binding.binding_id,),
    ).fetchone()["state"] == "residual"
    # Precondition proving this is exactly the over-broad match the
    # pre-fix code made: the unrestricted residual scan for this cell
    # DOES include the unrelated ghost row.
    assert ghost_binding.binding_id in {
        b.binding_id for b in bindings.residual_for_cell("cell-demo")
    }

    # Simulate the crash window between the completed rotation's own
    # journal and its queue release (Merger correction ec3302f2 packet
    # 8), exactly as the sibling S4 tests above do -- the still-present
    # item naming this handoff routes the rerun through
    # ``_already_completed_report``'s fast path, which is where the
    # retried ``_resolve_incumbent_close`` lives.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue (cell_id, handoff_id) VALUES (?, ?)",
            ("cell-demo", handoff_id),
        )

    replay_seater = RecordingSeater(bindings, database)
    replay_rotation = make_rotation(database, handoffs, cells, bindings, replay_seater)
    rerun = await replay_rotation.rotate("cell-demo")

    assert rerun.ok is True
    assert rerun.phase == "already_completed"
    assert rerun.incumbent_close_pending is False
    assert replay_seater.close_retired_calls == []
    # The unrelated mid-launch seat is completely untouched: still
    # residual, never closed.
    assert database.execute(
        "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
        (ghost_binding.binding_id,),
    ).fetchone()["state"] == "residual"


# -- INFRA-281 correction eebec598: real-seater takeover close holds -----


def _real_takeover_seater(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> tuple[object, object]:
    """The REAL ``CmuxLeadSeater`` (``stage``, ``_launch``, the phase
    labels, ``close_retired``, ``relabel_promoted``) over a cmux
    ``FakePort`` whose panes each show their own mutable screen.

    The only thing added on top is what a live seat's own pane does by
    itself once it comes up -- the hermes-control channel registration
    and the pinned trust anchor (``RecordingSeater._register``'s
    simulation) -- so ``rotate`` can reach the transfer commit."""

    from hermes_orchestrator.cmux_surfaces import CmuxLeadSeater
    from tests.test_cmux_surfaces import LEAD, FakePort, FakeProfileDirs

    class PaneScreensPort(FakePort):
        """``screens`` maps a workspace uuid to its current screen;
        ``unreadable`` workspaces refuse ``read_screen``."""

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self.screens: dict[str, str] = {}
            self.unreadable: set[str] = set()

        async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
            self.screen_reads += 1
            if ref.workspace_uuid in self.unreadable:
                raise cmux.CmuxUnavailable("cmux could not read the pane")
            return self.screens.get(ref.workspace_uuid, "")

    class RegisteringSeater(CmuxLeadSeater):
        async def stage(self, **identity: object) -> object:
            staged = await super().stage(**identity)
            session_id = str(identity["session_id"])
            registered = database.scalar(
                "SELECT COUNT(*) FROM channel_registrations WHERE session_id = ?",
                (session_id,),
            )
            if staged is not None and not registered:
                insert_active_registration(
                    database,
                    session_id=session_id,
                    profile_alias=str(identity["profile_alias"]),
                )
                insert_active_trust_anchor(
                    database,
                    session_id=session_id,
                    workspace_uuid=staged.workspace_uuid,
                    surface_uuid=staged.surface_uuid,
                    profile_alias=str(identity["profile_alias"]),
                )
            return staged

    port = PaneScreensPort(next_refs=[LEAD])
    seater = RegisteringSeater(
        bindings=bindings,
        port=port,
        project_paths={"demo": tmp_path},
        profile_dirs=FakeProfileDirs(
            {alias: tmp_path / alias for alias in ("max-a", "max-b", "max-c", "max-d")}
        ),
    )
    return port, seater


async def _seed_real_takeover(
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> tuple[ProjectCellService, object, str]:
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path,
        iter([REPLACEMENT_SESSION]),
    )
    await start_cell(cells, queue)
    incumbent = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    handoff_id = submit_handoff(handoffs)
    return cells, incumbent, handoff_id


def _requeue(database: Database, handoff_id: str) -> None:
    """The crash window between a completed rotation's journal and its
    queue release: the still-present item routes a rerun through
    ``_already_completed_report`` (as the S4 tests above do)."""

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue (cell_id, handoff_id) "
            "VALUES (?, ?) ON CONFLICT DO NOTHING",
            ("cell-demo", handoff_id),
        )


def _reasons(database: Database, binding_id: str) -> list[str]:
    return [
        str(row["reason"])
        for row in database.execute(
            "SELECT json_extract(payload_json, '$.reason') AS reason FROM events "
            "WHERE aggregate_type = 'cmux_binding' AND aggregate_id = ? "
            "AND json_extract(payload_json, '$.reason') IS NOT NULL "
            "ORDER BY sequence",
            (binding_id,),
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_rotate_lead_holds_the_incumbent_close_for_a_staged_draft_until_cleared(
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """Correction eebec598 packet 3, through ``LeadRotation.rotate`` and
    the real ``CmuxLeadSeater``: the retiring incumbent pane shows a
    staged, unsubmitted draft when the takeover commits. The close is
    held -- the pane is never closed, so the draft is never discarded
    -- and the report says why. A replay keeps it held (one journal
    receipt, not one per replay). Once the operator clears the draft,
    the next replay closes the pane exactly once."""

    cells, incumbent, handoff_id = await _seed_real_takeover(
        database, queue, handoffs, bindings, runner, profiles, tmp_path
    )
    port, seater = _real_takeover_seater(database, bindings, tmp_path)
    port.screens["ws-incumbent"] = "❯ unsent operator reply\n"  # noqa: RUF001
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.incumbent_close_pending is True
    assert report.incumbent_close_hold == "draft_pending"
    assert "ws-incumbent" not in port.closed
    assert bindings.get(incumbent.binding_id).state == "residual"
    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert active.session_id == str(REPLACEMENT_SESSION)

    _requeue(database, handoff_id)
    replay = await rotation.rotate("cell-demo")

    assert replay.phase == "already_completed"
    assert replay.incumbent_close_pending is True
    assert replay.incumbent_close_hold == "draft_pending"
    assert "ws-incumbent" not in port.closed
    # Idempotent: the hold was journaled once, not once per replay.
    assert _reasons(database, incumbent.binding_id).count(
        "takeover_draft_pending"
    ) == 1

    port.screens["ws-incumbent"] = ""
    _requeue(database, handoff_id)
    converged = await rotation.rotate("cell-demo")

    assert converged.phase == "already_completed"
    assert converged.incumbent_close_pending is False
    assert converged.incumbent_close_hold is None
    assert port.closed.count("ws-incumbent") == 1
    assert bindings.get(incumbent.binding_id).state == "closed"
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1


@pytest.mark.asyncio
async def test_rotate_lead_holds_the_incumbent_close_when_its_screen_is_unreadable(
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """Correction eebec598: a ``read_screen`` failure on the retiring
    pane cannot rule a draft out, so the close is held as
    ``draft_unverified`` -- never closed -- across replays, and the
    residual sweep holds it the same way."""

    cells, incumbent, handoff_id = await _seed_real_takeover(
        database, queue, handoffs, bindings, runner, profiles, tmp_path
    )
    port, seater = _real_takeover_seater(database, bindings, tmp_path)
    # Live (cmux still lists its workspace) but unreadable: ambiguous.
    port.live.add(incumbent.ref)
    port.unreadable.add("ws-incumbent")
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.incumbent_close_pending is True
    assert report.incumbent_close_hold == "draft_unverified"

    swept = await CmuxResidualSweep(
        bindings=bindings, port=port, database=database
    ).tick()
    assert swept.closed == ()
    assert swept.still_residual == (
        (incumbent.binding_id, "takeover_draft_unverified"),
    )

    _requeue(database, handoff_id)
    replay = await rotation.rotate("cell-demo")

    assert replay.phase == "already_completed"
    assert replay.incumbent_close_pending is True
    assert replay.incumbent_close_hold == "draft_unverified"
    assert "ws-incumbent" not in port.closed
    assert bindings.get(incumbent.binding_id).state == "residual"
    assert _reasons(database, incumbent.binding_id).count(
        "takeover_draft_unverified"
    ) == 1


@pytest.mark.asyncio
async def test_rotate_lead_closes_the_incumbent_whose_workspace_is_gone_on_read(
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """Correction eebec598 follow-up: a ``read_screen`` failure whose
    workspace cmux no longer lists is proof there is no pane, so no draft
    can be lost -- the close proceeds, it is not held as unverified."""

    cells, incumbent, _handoff_id = await _seed_real_takeover(
        database, queue, handoffs, bindings, runner, profiles, tmp_path
    )
    port, seater = _real_takeover_seater(database, bindings, tmp_path)
    port.live.discard(incumbent.ref)
    port.unreadable.add("ws-incumbent")
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert report.incumbent_close_pending is False
    assert report.incumbent_close_hold is None
    assert port.closed == ["ws-incumbent"]
    assert bindings.get(incumbent.binding_id).state == "closed"
    assert "takeover_draft_unverified" not in _reasons(
        database, incumbent.binding_id
    )


@pytest.mark.asyncio
async def test_refused_transfer_then_replayed_rotate_lead_relabels_both_panes(
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """Correction eebec598 packet 4, through ``LeadRotation.rotate`` and
    the real ``CmuxLeadSeater``: ``cells.rotate`` genuinely refuses the
    transfer (``RotationBlocked``), so the rotation's own recovery
    restores the incumbent's plain title. The replayed rotate-lead
    reuses the staged successor, and both phase labels are re-derived
    from the binding pair: incumbent '(retiring)', successor '(starting
    replacement)'."""

    from hermes_orchestrator.cmux_surfaces import (
        RETIRING_PHASE,
        STARTING_REPLACEMENT_PHASE,
        seat_phase_title,
        seat_workspace_title,
    )

    cells, incumbent, _handoff_id = await _seed_real_takeover(
        database, queue, handoffs, bindings, runner, profiles, tmp_path
    )
    port, seater = _real_takeover_seater(database, bindings, tmp_path)
    plain = seat_workspace_title("demo", "development")

    real_rotate = cells.rotate
    refusals = [RotationBlocked("the transfer was refused")]

    async def refusing_rotate(*args: object, **kwargs: object) -> object:
        if refusals:
            raise refusals.pop()
        return await real_rotate(*args, **kwargs)

    cells.rotate = refusing_rotate  # type: ignore[method-assign]

    refused = await make_rotation(
        database, handoffs, cells, bindings, seater
    ).rotate("cell-demo")

    assert refused.ok is False
    assert refused.phase == "transfer"
    staged_id = refused.binding_id
    assert staged_id is not None
    staged = bindings.get(staged_id)
    assert staged.state == "residual"
    # The refusal's own recovery restored the incumbent's plain title.
    assert port.titles["ws-incumbent"] == plain
    assert port.titles[staged.workspace_uuid] == seat_phase_title(
        plain, STARTING_REPLACEMENT_PHASE
    )

    stage_titles: list[tuple[str, str]] = []
    real_relabel = seater.relabel_promoted

    async def observing_relabel(binding: object) -> None:
        # The labels the replay's reuse applied, captured just before
        # the replay's own successful transfer strips them again.
        stage_titles.append(
            (port.titles["ws-incumbent"], port.titles[staged.workspace_uuid])
        )
        await real_relabel(binding)

    seater.relabel_promoted = observing_relabel  # type: ignore[method-assign]
    port.created.clear()
    await make_rotation(database, handoffs, cells, bindings, seater).rotate(
        "cell-demo"
    )

    # The replay reused the staged successor: no second workspace.
    assert port.created == []
    assert stage_titles[0] == (
        seat_phase_title(plain, RETIRING_PHASE),
        seat_phase_title(plain, STARTING_REPLACEMENT_PHASE),
    )
    assert bindings.get(incumbent.binding_id).state in ("residual", "closed")


# -- Merger correction ec3302f2 packet 8 (completion/queue release) ------


@pytest.mark.asyncio
async def test_completed_rotation_leaves_the_queue_empty(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """The ordinary happy path deletes the rotation's queue item in the
    SAME transaction as its completion journal -- the queue is already
    empty the instant the ``complete`` report is returned."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert _queue_items(database) == []
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'lead_rotation.completed'"
    ) == 1


@pytest.mark.asyncio
async def test_crash_between_completion_and_dequeue_releases_the_item_exactly_once_on_replay(  # noqa: E501
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """A crash between a completed rotation's own journal and its queue
    release is recognized by the still-present item naming that exact
    handoff; replay releases it exactly once, reports the already-
    completed outcome, and journals nothing new. A later rerun (the
    queue item now gone, the handoff fully consumed) is the ordinary
    fresh-handoff request -- never a second completion."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    first = await rotation.rotate("cell-demo")
    assert first.ok is True
    assert first.phase == "complete"
    assert _queue_items(database) == []

    # Simulate the crash window: the durable shape a crash between the
    # (now atomic) completion+delete used to leave behind.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue (cell_id, handoff_id) VALUES (?, ?)",
            ("cell-demo", handoff_id),
        )

    attempts_before = rotation_event_count(database, "lead_rotation.attempt")
    completions_before = rotation_event_count(database, "lead_rotation.completed")
    seater_calls_before = len(seater.calls)
    starts_before = runner.start_count

    replay_seater = RecordingSeater(bindings, database)
    replay = make_rotation(database, handoffs, cells, bindings, replay_seater)
    replayed = await replay.rotate("cell-demo")

    assert replayed.ok is True
    assert replayed.phase == "already_completed"
    assert _queue_items(database) == []
    assert rotation_event_count(database, "lead_rotation.attempt") == attempts_before
    assert (
        rotation_event_count(database, "lead_rotation.completed") == completions_before
    )
    assert len(seater.calls) == seater_calls_before
    assert replay_seater.calls == []
    assert runner.start_count == starts_before

    second_seater = RecordingSeater(bindings, database)
    second = make_rotation(database, handoffs, cells, bindings, second_seater)
    second_report = await second.rotate("cell-demo")

    assert second_report.phase == "awaiting_handoff"
    assert second_report.ok is False
    assert (
        rotation_event_count(database, "lead_rotation.completed") == completions_before
    )


@pytest.mark.asyncio
async def test_completion_recovery_never_deletes_a_newer_item_for_the_same_cell(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
    runner: RecordingRunner,
) -> None:
    """A rotation_queue row bound to no handoff yet (the shape a fresh
    capacity ingestion enqueues) is never the row the COMPLETED
    HANDOFF's own fast-path recovery deletes: that shortcut (the block
    at the very top of ``rotate()`` that reports ``already_completed``
    and calls ``_leave_rotation_queue`` unconditionally) is keyed on
    ``_queued_for(cell_id, handoff_id)`` -- a NULL-bound row never
    matches a specific handoff id, so it never satisfies that check and
    the shortcut never fires for it. This crash shape (the queue row
    committed durably before the fresh machine-formed handoff that
    would have accompanied it) instead self-heals through the ordinary
    fresh-handoff-request path -- never a second ``complete`` and never
    a spurious ``already_completed``."""

    await start_cell(cells, queue)
    submit_handoff(handoffs)
    runner.emit_handoff_ack = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    first = await rotation.rotate("cell-demo")
    assert first.ok is True
    assert first.phase == "complete"
    assert _queue_items(database) == []

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue (cell_id, handoff_id) VALUES (?, NULL)",
            ("cell-demo",),
        )

    completions_before = rotation_event_count(database, "lead_rotation.completed")
    replay_seater = RecordingSeater(bindings, database)
    replay = make_rotation(database, handoffs, cells, bindings, replay_seater)
    replayed = await replay.rotate("cell-demo")

    # Never the fast-path's own outcome: that shortcut's
    # ``_queued_for`` guard refuses to match a NULL-bound row, so this
    # crash shape is never reported (falsely) as already completed.
    assert replayed.phase != "already_completed"
    assert replayed.phase == "awaiting_handoff"
    assert (
        rotation_event_count(database, "lead_rotation.completed") == completions_before
    )


@pytest.mark.asyncio
async def test_superseding_handoff_rebinds_the_same_queue_item_and_drains_once(
    database: Database,
    profiles: ProfilePool,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """Reviewer correction packet 8 reopened (supersession wedge):
    ``_enter_rotation_queue`` only bound a NULL-handoff row -- a queue
    item already bound to an OLDER handoff stayed bound to it forever,
    even after a fresh submission superseded it and that fresh handoff
    went on to complete. Completion's own release (keyed on the
    completing handoff's id) then matched nothing, wedging the host
    FIFO behind a completed cell.

    Reproduction: handoff A's seat activation fails retryably (the
    queue item is retained, bound to A); handoff B supersedes it and is
    submitted; B completes. The item must now be bound to B (rebound at
    entry) and released with B's own completion -- proven here by
    simulating the exact crash-between-completion-and-dequeue window
    the existing ``test_crash_between_completion_and_dequeue_...`` test
    covers, but bound to B rather than a single handoff -- and a second
    project queued behind it must then proceed."""

    queue = QueueService(database, EventStore(database), {"alpha", "beta"})
    cell_ids = iter(["cell-alpha", "cell-beta"])
    session_ids = iter(
        [
            UUID("11111111-1111-4111-8111-111111111111"),
            UUID("11111111-1111-4111-8111-222222222222"),
        ]
    )
    replacement_ids = iter(
        [
            REPLACEMENT_SESSION,
            THIRD_SESSION,
            UUID("22222222-2222-4222-8222-333333333333"),
        ]
    )
    runner.database = database
    cells = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"alpha": tmp_path / "alpha", "beta": tmp_path / "beta"},
        session_ids=lambda: next(session_ids),
        cell_ids=lambda: next(cell_ids),
        now=lambda: datetime.now(UTC),
        handoffs=handoffs,
        replacement_session_ids=lambda: next(replacement_ids),
    )
    for issue, project in (("ENG-1", "alpha"), ("ENG-2", "beta")):
        queue.admit(
            AdmissionRequest(
                issue_id=issue,
                project_key=project,
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"chat-{issue}",
            )
        )
        assert (await cells.dispatch(issue)).status == "working"

    handoff_a = _submit_cell_handoff(handoffs, "cell-alpha")
    seater = RecordingSeater(bindings, database)
    seater.fail_next = True
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    failed = await rotation.rotate("cell-alpha")

    assert failed.ok is False
    assert failed.phase == "seat"
    assert _queue_items(database) == ["cell-alpha"]
    assert database.scalar(
        "SELECT handoff_id FROM rotation_queue WHERE cell_id = 'cell-alpha'"
    ) == handoff_a

    _submit_cell_handoff(handoffs, "cell-beta")
    beta_rotation = make_rotation(
        database, handoffs, cells, bindings, RecordingSeater(bindings, database)
    )
    queued = await beta_rotation.rotate("cell-beta")

    assert queued.ok is False
    assert queued.phase == "queued"
    assert _queue_items(database) == ["cell-alpha", "cell-beta"]

    handoff_b = _submit_cell_handoff(handoffs, "cell-alpha")
    assert handoff_b != handoff_a

    retry = make_rotation(database, handoffs, cells, bindings, seater)
    completed = await retry.rotate("cell-alpha")

    assert completed.ok is True
    assert completed.phase == "complete"
    assert completed.handoff_id == handoff_b
    # The item is bound to (and released with) B, not the superseded A --
    # never left stranded behind the FIFO, and beta's own item is
    # entirely untouched.
    assert _queue_items(database) == ["cell-beta"]

    # Simulate the crash-between-completion-and-dequeue window (exactly
    # the shape ``test_crash_between_completion_and_dequeue_releases_
    # the_item_exactly_once_on_replay`` covers) -- but for B, the
    # handoff the rebind fix actually completed under.
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO rotation_queue (cell_id, handoff_id) VALUES (?, ?)",
            ("cell-alpha", handoff_b),
        )

    completions_before = rotation_event_count(database, "lead_rotation.completed")
    replay = make_rotation(
        database, handoffs, cells, bindings, RecordingSeater(bindings, database)
    )
    replayed = await replay.rotate("cell-alpha")

    assert replayed.ok is True
    assert replayed.phase == "already_completed"
    assert (
        rotation_event_count(database, "lead_rotation.completed") == completions_before
    )
    # The original FIFO item drains exactly once: gone after replay,
    # never leaving cell-beta permanently wedged behind a completed head.
    assert _queue_items(database) == ["cell-beta"]

    beta_seater = RecordingSeater(bindings, database)
    beta_retry = make_rotation(database, handoffs, cells, bindings, beta_seater)
    beta_report = await beta_retry.rotate("cell-beta")

    assert beta_report.ok is True
    assert beta_report.phase == "complete"
    assert _queue_items(database) == []


# -- Merger correction ec3302f2 packet 5 (observation -> rotation, ------
# no operator rotate-lead invocation) -------------------------------------


@pytest.mark.asyncio
async def test_observed_seat_caps_enter_the_queue_and_resume_when_capacity_appears(
    database: Database,
    profiles: ProfilePool,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """A code-owned seat-capacity observation -- never an operator
    ``rotate-lead`` invocation -- durably enqueues the capped cell and
    forms its machine-formed handoff; the daemon's own
    ``_pending_rotation_work``/``rotate`` loop drains the queue exactly
    as it would for an operator-initiated rotation, waiting for
    capacity and resuming the SAME queued item once a profile proves
    eligible."""

    from hermes_orchestrator.cli import _pending_rotation_work
    from hermes_orchestrator.seat_evidence import (
        SeatAuthority,
        SeatCapacityObservation,
        evidence_key_for,
    )

    queue = QueueService(database, EventStore(database), {"alpha", "beta"})
    cell_ids = iter(["cell-alpha", "cell-beta"])
    session_ids = iter(
        [
            UUID("11111111-1111-4111-8111-111111111111"),
            UUID("11111111-1111-4111-8111-222222222222"),
        ]
    )
    replacement_ids = iter(
        [
            UUID("22222222-2222-4222-8222-111111111111"),
            UUID("22222222-2222-4222-8222-222222222222"),
        ]
    )
    runner.database = database
    runner.emit_handoff_ack = True
    cells = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"alpha": tmp_path / "alpha", "beta": tmp_path / "beta"},
        session_ids=lambda: next(session_ids),
        cell_ids=lambda: next(cell_ids),
        # Real wall clock, not the frozen ``NOW`` most fixtures use: both
        # cells already carry a REAL incumbent cmux seat (``observe()``
        # binds one directly below), so the visible takeover this test
        # drives genuinely STAGES a residual seat beside it rather than
        # binding straight to active -- and ``cells.rotate``'s own
        # ``_swap_seats_in`` proves that staged seat's first-turn permit
        # against real wall-clock time (``CmuxSurfaceBindings``'s
        # default clock), not against whatever ``now`` this service
        # uses. A frozen historical ``NOW`` would make every such
        # permit look already expired; nothing else here depends on the
        # exact timestamp values.
        now=lambda: datetime.now(UTC),
        handoffs=handoffs,
        replacement_session_ids=lambda: next(replacement_ids),
    )
    sessions: dict[str, UUID] = {}
    for issue, project, cell_id in (
        ("ENG-1", "alpha", "cell-alpha"),
        ("ENG-2", "beta", "cell-beta"),
    ):
        queue.admit(
            AdmissionRequest(
                issue_id=issue,
                project_key=project,
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"chat-{issue}",
            )
        )
        assert (await cells.dispatch(issue)).status == "working"
        sessions[cell_id] = UUID(
            str(
                database.scalar(
                    "SELECT session_id FROM project_cells WHERE cell_id = ?",
                    (cell_id,),
                )
            )
        )

    def observe(*, cell_id: str, project_key: str, profile_alias: str) -> None:
        ref = CmuxSurfaceRef(
            workspace_uuid=f"ws-{cell_id}", surface_uuid=f"sf-{cell_id}"
        )
        binding = bindings.bind_lead(
            project_key=project_key,
            cell_id=cell_id,
            session_id=str(sessions[cell_id]),
            profile_alias=profile_alias,
            ref=ref,
        )
        worker_generation_row = database.execute(
            "SELECT generation FROM worker_bindings "
            "WHERE cell_id = ? AND state = 'active'",
            (cell_id,),
        ).fetchone()
        worker_generation = (
            None
            if worker_generation_row is None
            else int(worker_generation_row["generation"])
        )
        authority = SeatAuthority(
            binding_id=binding.binding_id,
            seat_generation=binding.generation,
            worker_generation=worker_generation,
            package_hash=None,
            project_key=project_key,
            cell_id=cell_id,
            session_id=str(sessions[cell_id]),
            profile_alias=profile_alias,
            lane_role="development",
            workspace_uuid=ref.workspace_uuid,
            surface_uuid=ref.surface_uuid,
            seat_pid=4242,
        )
        observation = SeatCapacityObservation(
            authority=authority,
            limit_kind="fable",
            line="Approaching Fable usage limit · resets in 5 days",
            resets_at=None,
            observed_at=NOW,
            evidence_key=evidence_key_for(
                authority,
                limit_kind="fable",
                line="Approaching Fable usage limit · resets in 5 days",
            ),
        )
        result = cells.report_provider_limit(observation)
        assert result["already_recorded"] is False

    observe(cell_id="cell-alpha", project_key="alpha", profile_alias="max-a")
    observe(cell_id="cell-beta", project_key="beta", profile_alias="max-b")

    assert _queue_items(database) == ["cell-alpha", "cell-beta"]
    assert database.scalar(
        "SELECT handoff_id FROM rotation_queue WHERE cell_id = 'cell-alpha'"
    ) is None
    assert database.scalar(
        "SELECT handoff_id FROM rotation_queue WHERE cell_id = 'cell-beta'"
    ) is None
    worktrees: dict[str, WorktreeState] = {}
    handoff_ids: dict[str, str] = {}
    for project_key, cell_id in (("alpha", "cell-alpha"), ("beta", "cell-beta")):
        assert database.scalar(
            "SELECT state FROM project_cells WHERE cell_id = ?", (cell_id,)
        ) == "handoff_required"
        row = database.execute(
            "SELECT handoff_id, state FROM handoffs WHERE cell_id = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (cell_id,),
        ).fetchone()
        assert row is not None
        assert str(row["state"]) == "submitted"
        handoff_id = str(row["handoff_id"])
        handoff_ids[cell_id] = handoff_id
        document = handoffs.get(handoff_id).document
        worktrees[project_key] = WorktreeState(
            branch=document.branch,
            head=document.commits[0],
            origin_head=document.commits[0],
            dirty=False,
        )

    def worktree_state(key: str) -> WorktreeState:
        if key in worktrees:
            return worktrees[key]
        for project_key, state in worktrees.items():
            if key.rstrip("/").endswith(f"/{project_key}"):
                return state
        raise AssertionError(f"no worktree state configured for {key!r}")

    # No eligible replacement profile exists yet: max-a/max-b are each
    # the incumbents' own (excluded) profiles, and max-c/max-d are put
    # into cooldown so neither the daemon's queue drive nor the rotation
    # itself can select one.
    profiles.set_cooldown("max-c", NOW + timedelta(days=7))
    profiles.set_cooldown("max-d", NOW + timedelta(days=7))

    head = _pending_rotation_work(database)
    assert head == (("queued", "cell-alpha", "alpha", handoff_ids["cell-alpha"]),)

    seater = RecordingSeater(bindings, database)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, worktree_state=worktree_state
    )
    waiting = await rotation.rotate("cell-alpha")

    assert waiting.ok is False
    assert waiting.phase == "waiting_for_capacity"
    assert seater.calls == []
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-alpha'"
    ) == str(sessions["cell-alpha"])
    assert database.scalar(
        "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-alpha'"
    ) == "max-a"
    assert _queue_items(database) == ["cell-alpha", "cell-beta"]
    assert database.scalar(
        "SELECT waiting_since FROM rotation_queue WHERE cell_id = 'cell-alpha'"
    ) is not None

    # A genuinely eligible profile appears; age the retry stamp so the
    # daemon is due to re-drive the SAME head item.
    profiles.record_health(
        ProfileHealth(
            profile_alias="max-c", eligible=True, reason="eligible", last_checked_at=NOW
        )
    )
    aged = datetime.now(UTC) - timedelta(seconds=CAPACITY_RETRY_SECONDS + 1)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE rotation_queue SET waiting_since = ? WHERE cell_id = 'cell-alpha'",
            (aged.isoformat(),),
        )
    assert _pending_rotation_work(database) == (
        ("queued", "cell-alpha", "alpha", handoff_ids["cell-alpha"]),
    )

    resumed = await rotation.rotate("cell-alpha")

    assert resumed.ok is True
    assert resumed.phase == "complete"
    assert resumed.profile == "max-c"
    assert resumed.handoff_id == handoff_ids["cell-alpha"]
    assert _queue_items(database) == ["cell-beta"]

    # Beta still has no free profile (max-a is cooling from its own
    # cap; max-c is now leased to alpha; max-d is still cooling): it
    # waits, incumbent preserved, nothing launched.
    beta_seater = RecordingSeater(bindings, database)
    beta_rotation = make_rotation(
        database, handoffs, cells, bindings, beta_seater, worktree_state=worktree_state
    )
    beta_waiting = await beta_rotation.rotate("cell-beta")

    assert beta_waiting.ok is False
    assert beta_waiting.phase == "waiting_for_capacity"
    assert beta_seater.calls == []
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-beta'"
    ) == str(sessions["cell-beta"])
    assert database.scalar(
        "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-beta'"
    ) == "max-b"


# -- Reviewer correction packet 8 (staged authority expiry) --------------


@pytest.mark.asyncio
async def test_expired_staged_permit_is_renewed_for_the_same_identities_on_resumption(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    handoffs: HandoffService,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """Reviewer correction packet 8: a staged replacement seat is
    recognized only while its first-turn permit is active and
    unexpired (``managed_launches.STAGED_REPLACEMENT_SQL``); the permit
    expires 45 minutes after issue. Before this correction,
    ``prepare_takeover`` returned the acknowledged identities unchanged
    regardless of permit liveness, and the acknowledged-recovery branch
    went straight back to stage -- under an authority
    ``STAGED_REPLACEMENT_SQL`` no longer recognized, so the idempotent
    seat owner's ``lead_seat_for`` check would miss the existing
    residual and stage ANOTHER one.

    This proves the fix end to end with a controllable permit TTL:
    ``STAGED_REPLACEMENT_SQL`` (and every other permit-liveness check
    this correction touches) is always judged against real wall-clock
    time, so -- exactly as ``make_cells_with_replacements`` above
    already does for this same reason -- ``cells`` here runs the real
    clock and the "delay past the 45-minute TTL" is produced directly
    on the durable permit row instead of a fake one. "Restart the
    daemon" (a fresh ``LeadRotation`` instance) and retry: no second,
    ineligible workspace is created; the SAME staged residual is reused
    under a freshly renewed, live permit -- and a later successful
    registration completes the takeover, draining the same queue item
    while the incumbent stayed authoritative throughout."""

    events = EventStore(database)
    cells = ProjectCellService(
        database=database,
        events=events,
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"demo": tmp_path},
        session_ids=lambda: SESSION_ID,
        cell_ids=lambda: "cell-demo",
        now=lambda: datetime.now(UTC),
        handoffs=handoffs,
        replacement_session_ids=lambda: REPLACEMENT_SESSION,
    )
    local_bindings = CmuxSurfaceBindings(
        database=database,
        events=events,
        now=lambda: datetime.now(UTC),
        ids=iter(f"binding-permit-{n}" for n in range(1, 1000)).__next__,
    )
    await start_cell(cells, queue)
    # A genuine incumbent cmux seat to stage beside (``start_cell`` alone
    # never binds one) -- so the replacement's seat is staged as a
    # residual under a first-turn permit, exactly the visible-takeover
    # shape this correction is about.
    local_bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    handoff_id = submit_handoff(handoffs)
    seater = RecordingSeater(local_bindings, database, registers_channel=False)
    rotation = make_rotation(
        database, handoffs, cells, local_bindings, seater, registration_wait_seconds=0
    )

    pending = await rotation.rotate("cell-demo")

    assert pending.ok is False
    assert pending.phase == "channel_registration"
    assert pending.pending is True
    assert len(seater.calls) == 1
    residual_before = database.execute(
        "SELECT binding_id FROM cmux_surface_bindings WHERE cell_id = 'cell-demo' "
        "AND role = 'lead' AND state = 'residual'"
    ).fetchone()
    assert residual_before is not None
    permits_before = database.execute(
        "SELECT permit_id, state FROM handoff_execution_permits "
        "WHERE handoff_id = ?",
        (handoff_id,),
    ).fetchall()
    assert [str(row["state"]) for row in permits_before] == ["active"]
    original_permit_id = str(permits_before[0]["permit_id"])

    # Delay 46 minutes -- past the 45-minute permit TTL -- and "restart
    # the daemon": a fresh LeadRotation instance resumes.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE handoff_execution_permits SET expires_at = ? "
            "WHERE permit_id = ? AND state = 'active'",
            (
                (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
                original_permit_id,
            ),
        )
    daemon_seater = RecordingSeater(local_bindings, database, registers_channel=False)
    daemon = make_rotation(
        database,
        handoffs,
        cells,
        local_bindings,
        daemon_seater,
        registration_wait_seconds=0,
    )

    retried = await daemon.rotate("cell-demo")

    # Never a repeated, ineligible workspace creation: the idempotent
    # seat owner reused the SAME staged residual (recognized again only
    # because the permit was renewed) instead of staging a second one.
    assert retried.ok is False
    assert retried.phase == "channel_registration"
    assert retried.pending is True
    assert len(daemon_seater.calls) == 1
    residual_after = database.execute(
        "SELECT binding_id FROM cmux_surface_bindings WHERE cell_id = 'cell-demo' "
        "AND role = 'lead' AND state = 'residual'"
    ).fetchone()
    assert residual_after is not None
    assert str(residual_after["binding_id"]) == str(residual_before["binding_id"])
    assert database.scalar(
        "SELECT COUNT(*) FROM cmux_surface_bindings WHERE cell_id = 'cell-demo' "
        "AND role = 'lead' AND state = 'residual'"
    ) == 1

    permits_after = database.execute(
        "SELECT permit_id, state, expires_at FROM handoff_execution_permits "
        "WHERE handoff_id = ? ORDER BY issued_at ASC",
        (handoff_id,),
    ).fetchall()
    assert [str(row["permit_id"]) for row in permits_after[:1]] == [original_permit_id]
    assert [str(row["state"]) for row in permits_after] == ["revoked", "active"]
    renewed_expires_at = datetime.fromisoformat(str(permits_after[1]["expires_at"]))
    assert renewed_expires_at > datetime.now(UTC)

    # The incumbent's own assignment is untouched throughout: no
    # transfer has committed yet.
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)

    # A later valid completion drains the same queue item. The staged
    # seat's channel now registers and its trust anchor lands -- exactly
    # what the sidecar/``ChannelTrustConfirmer`` do live -- and the
    # idempotent seat owner reuses the SAME residual once more rather
    # than registering it a second time.
    staged = local_bindings.lead_seat_for("cell-demo", str(REPLACEMENT_SESSION))
    assert staged is not None
    insert_active_registration(database, session_id=str(REPLACEMENT_SESSION))
    insert_active_trust_anchor(
        database,
        session_id=str(REPLACEMENT_SESSION),
        workspace_uuid=staged.workspace_uuid,
        surface_uuid=staged.surface_uuid,
    )
    completing_seater = RecordingSeater(local_bindings, database)
    finisher = make_rotation(
        database,
        handoffs,
        cells,
        local_bindings,
        completing_seater,
        registration_wait_seconds=0,
    )

    completed = await finisher.rotate("cell-demo")

    assert completed.ok is True
    assert completed.phase == "complete"
    assert completed.handoff_id == handoff_id
    assert _queue_items(database) == []
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(REPLACEMENT_SESSION)


@pytest.mark.asyncio
async def test_permit_that_cannot_be_renewed_retires_and_reselects_via_fresh_handoff(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """Reviewer correction packet 8: when an expired permit's bindings
    no longer prove out (here, the cell's active worker binding
    generation the permit recorded no longer matches -- it recorded
    none, and one has since appeared), the stale staged seat is never
    launched under it again -- the permit is revoked and the rotation
    takes the OTHER supported transition: a fresh handoff is filed
    automatically, the same self-healing path ``_request_fresh_handoff``
    already provides for every other "this handoff can never satisfy
    the request" case, and the incumbent stays exactly what it was."""

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    seater = RecordingSeater(bindings, database, registers_channel=False)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, registration_wait_seconds=0
    )

    pending = await rotation.rotate("cell-demo")
    assert pending.ok is False
    assert pending.phase == "channel_registration"
    original_permit_id = database.scalar(
        "SELECT permit_id FROM handoff_execution_permits "
        "WHERE handoff_id = ? AND state = 'active'",
        (handoff_id,),
    )
    assert original_permit_id is not None

    # Expire the permit and desynchronize the exact durable binding
    # identity it proved (a worker binding generation it never recorded)
    # so ``prove_permit_in`` refuses the renewal.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE handoff_execution_permits SET expires_at = ?, "
            "binding_generation = 999 WHERE handoff_id = ? AND state = 'active'",
            ((NOW - timedelta(minutes=1)).isoformat(), handoff_id),
        )

    retried = await rotation.rotate("cell-demo")

    # The stale staged seat is never launched under the dead permit
    # again: no new seater call at all, the permit is revoked, and the
    # rotation self-heals through the ordinary fresh-handoff-request
    # path -- the SAME outcome shape every other "this handoff can
    # never satisfy the request" case reports.
    assert retried.ok is False
    assert retried.phase == "awaiting_handoff"
    assert len(seater.calls) == 1
    assert database.scalar(
        "SELECT state FROM handoff_execution_permits WHERE permit_id = ?",
        (original_permit_id,),
    ) == "revoked"
    assert database.scalar(
        "SELECT COUNT(*) FROM handoff_execution_permits "
        "WHERE handoff_id = ? AND state = 'active'",
        (handoff_id,),
    ) == 0
    # The incumbent is exactly who it was throughout -- never silently
    # swapped for a replacement whose authority could never prove out.
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    assert database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "handoff_required"


# -- Packet 4 (in-flight visible takeover, exclusive claim) --------------


@pytest.mark.asyncio
async def test_two_fresh_resumptions_after_a_pending_registration_only_one_seats(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    handoffs: HandoffService,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """Packet 4 (production already fixed at HEAD -- this proves it):
    after a channel-registration pending result, two fresh resumptions
    race to resume the same still-open, yielded attempt while the first
    is stalled at ``stage``. Every resumption -- fresh or not -- takes
    the SAME exclusive claim before any staging effect
    (``LeadRotation._claim_attempt``), so exactly one reaches the
    seater; the other is refused at phase "claim", side-effect free,
    never touching its own seater at all.

    ``cells`` runs the real clock, not the frozen ``NOW`` (the same
    reason ``make_cells_with_replacements`` above does for every other
    staged-residual test): the staged seat's first-turn permit is only
    ever recognized against real wall-clock time."""

    replacement_ids = iter([REPLACEMENT_SESSION])
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path, replacement_ids
    )
    events = EventStore(database)
    bindings = CmuxSurfaceBindings(database=database, events=events)
    await start_cell(cells, queue)
    # A genuine incumbent cmux seat to stage beside (``start_cell`` alone
    # never binds one).
    bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    submit_handoff(handoffs)

    # First pass: stage the replacement's seat but never register its
    # channel -- a genuine bounded-pending outcome that journals the
    # owner's yield, so the next resumption may take the claim over at
    # once instead of waiting out the liveness bound.
    first_pass_seater = RecordingSeater(bindings, database, registers_channel=False)
    first_pass = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        first_pass_seater,
        registration_wait_seconds=0,
    )
    pending = await first_pass.rotate("cell-demo")

    assert pending.ok is False
    assert pending.phase == "channel_registration"
    assert pending.pending is True

    class StallingStageSeater(RecordingSeater):
        """A :class:`RecordingSeater` whose ``.stage()`` parks on a gate
        right after starting, so a test can deterministically interleave
        a second resumption while this one still owns the claim but has
        committed no seating side effect yet."""

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            self.entered_stage = asyncio.Event()
            self.release = asyncio.Event()

        async def stage(self, **identity: object) -> object:
            self.entered_stage.set()
            await self.release.wait()
            return await super().stage(**identity)

    stalling = StallingStageSeater(bindings, database, registers_channel=False)
    resumer_a = make_rotation(
        database, handoffs, cells, bindings, stalling, registration_wait_seconds=0
    )
    task_a = asyncio.create_task(resumer_a.rotate("cell-demo"))
    await stalling.entered_stage.wait()

    # A second, fresh resumption arrives while the first still owns the
    # claim, mid-flight inside stage -- no seating side effect
    # committed yet on either side.
    resumer_b_seater = RecordingSeater(bindings, database, registers_channel=False)
    resumer_b = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        resumer_b_seater,
        registration_wait_seconds=0,
    )
    report_b = await resumer_b.rotate("cell-demo")

    assert report_b.ok is False
    assert report_b.phase == "claim"
    assert resumer_b_seater.calls == []
    assert database.scalar(
        "SELECT COUNT(*) FROM cmux_surface_bindings WHERE cell_id = 'cell-demo' "
        "AND role = 'lead' AND state = 'residual'"
    ) == 1
    assert rotation_event_count(database, "lead_rotation.takeover") == 1

    stalling.release.set()
    report_a = await task_a

    # The winner -- the only invocation that ever reached the seater --
    # resumes the SAME staged seat to its own next bounded outcome.
    assert len(stalling.calls) == 1
    assert report_a.phase in ("channel_registration", "seat_pid")
    assert database.scalar(
        "SELECT COUNT(*) FROM cmux_surface_bindings WHERE cell_id = 'cell-demo' "
        "AND role = 'lead' AND state = 'residual'"
    ) == 1


@pytest.mark.asyncio
async def test_two_resumed_instances_never_race_the_real_create_workspace_boundary(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    handoffs: HandoffService,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """Packet 4 (production already fixed at HEAD -- this proves it
    with the REAL ``CmuxLeadSeater``, not the ``RecordingSeater`` fake):
    after an initial retryable seat failure, two resumed LeadRotation
    instances must never both reach the real cmux ``create_workspace``
    boundary. Before this correction, a duplicate resumption could
    abort the first invocation's still-pending activation intent and
    create a second live workspace (one later closed) -- the
    reproduction packet 4's evidence names. With the exclusive claim
    guarding every resumption, the duplicate is refused at phase
    "claim" before ``CmuxLeadSeater.stage`` -- and so before
    ``create_workspace`` -- is ever called a second time; only ONE
    workspace is ever created."""

    from hermes_orchestrator import cmux
    from hermes_orchestrator.cmux_surfaces import CmuxLeadSeater
    from tests.test_cmux_surfaces import LEAD, FakePort, FakeProfileDirs

    class StallingCreatePort(FakePort):
        """A real cmux control-port fake whose ``create_workspace``
        fails once (the initial retryable seat failure) then stalls on
        a gate for the resumption this test drives through it -- so a
        SECOND, concurrent resumption's own attempt to reach this exact
        boundary can be proven to never happen while the first is still
        inside it."""

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)
            self.entered = asyncio.Event()
            self.release = asyncio.Event()
            self._failed_once = False

        async def create_workspace(self, **kwargs: object) -> CmuxSurfaceRef:
            if not self._failed_once:
                self._failed_once = True
                raise cmux.CmuxUnavailable("cmux seat activation crashed")
            self.entered.set()
            await self.release.wait()
            return await super().create_workspace(**kwargs)

    replacement_ids = iter([REPLACEMENT_SESSION])
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path, replacement_ids
    )
    events = EventStore(database)
    bindings = CmuxSurfaceBindings(database=database, events=events)
    await start_cell(cells, queue)
    bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    submit_handoff(handoffs)

    port = StallingCreatePort(next_refs=[LEAD])
    seater = CmuxLeadSeater(
        bindings=bindings,
        port=port,
        project_paths={"demo": tmp_path},
        profile_dirs=FakeProfileDirs(
            {alias: tmp_path / alias for alias in ("max-a", "max-b", "max-c", "max-d")}
        ),
    )

    # First pass: the retryable seat failure -- ``create_workspace``'s
    # first call raises, journaling the owner's yield.
    first_pass = make_rotation(
        database, handoffs, cells, bindings, seater, registration_wait_seconds=0
    )
    failed = await first_pass.rotate("cell-demo")

    assert failed.ok is False
    assert failed.phase == "seat"
    assert database.scalar(
        "SELECT COUNT(*) FROM cmux_surface_bindings WHERE cell_id = 'cell-demo' "
        "AND role = 'lead' AND state = 'residual'"
    ) == 0

    # Two resumed instances now race the same still-open, yielded
    # attempt: the first stalls INSIDE the real create_workspace call.
    resumer_a = make_rotation(
        database, handoffs, cells, bindings, seater, registration_wait_seconds=0
    )
    task_a = asyncio.create_task(resumer_a.rotate("cell-demo"))
    await port.entered.wait()

    resumer_b = make_rotation(
        database, handoffs, cells, bindings, seater, registration_wait_seconds=0
    )
    report_b = await resumer_b.rotate("cell-demo")

    assert report_b.ok is False
    assert report_b.phase == "claim"
    # The second resumption never reached ``create_workspace`` again --
    # exactly one call is stalled inside it right now.
    assert port.created == []

    port.release.set()
    report_a = await task_a

    # Only ONE workspace was ever created for this cell -- never the
    # two-workspaces-one-closed shape the old defect left behind.
    assert len(port.created) == 1
    assert database.scalar(
        "SELECT COUNT(*) FROM cmux_surface_bindings WHERE cell_id = 'cell-demo' "
        "AND role = 'lead' AND state = 'residual'"
    ) == 1
    assert port.closed == []
    assert report_a.phase in ("channel_registration", "seat_pid")


# -- Merger correction 28fdca75 packet 3 (Critical) ----------------------


@pytest.mark.asyncio
async def test_duplicate_rotation_refused_while_owner_stalled_retiring_the_incumbent(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """Merger correction 28fdca75 packet 3, required test 1: stall the
    original owner AFTER its transfer has committed, inside ``seater.
    close_retired`` -- the visible takeover is already staged, proven
    and committed, and the owner is now retiring the incumbent's
    workspace. A second, duplicate invocation of the SAME rotation
    arriving while that owner is still live performs zero ensure/seat/
    completion/dequeue effects: it is refused at phase "claim" before
    it ever touches its own seater. The queue item stays owned and
    bound until the original invocation finishes (or is legitimately
    recovered). Releasing the stall lets the owner alone complete:
    exactly one completion event, the item released exactly once."""

    class StallingCloseRetiredSeater(RecordingSeater):
        """A :class:`RecordingSeater` whose ``close_retired`` parks on a
        gate right after entering -- the transfer already committed
        durably (``project_cell.rotated`` journaled) but the
        incumbent's workspace is not yet closed, so a test can
        deterministically interleave a duplicate invocation against the
        still-live owner."""

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            self.entered_close_retired = asyncio.Event()
            self.release_close_retired = asyncio.Event()

        async def close_retired(self, retired: object) -> bool:
            self.entered_close_retired.set()
            await self.release_close_retired.wait()
            return await super().close_retired(retired)

    # Real wall clock, not the frozen ``NOW``: the staged replacement
    # seat's first-turn permit is only ever recognized against real
    # wall-clock time (``managed_launches.STAGED_REPLACEMENT_SQL``), so
    # ``cells`` must run it too -- exactly as ``make_cells_with_
    # replacements`` does for this same reason elsewhere in this file.
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path,
        iter([REPLACEMENT_SESSION]),
    )
    await start_cell(cells, queue)
    # A genuine incumbent cmux seat to retire (``start_cell`` alone
    # never binds one).
    incumbent_binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    submit_handoff(handoffs)
    owner_seater = StallingCloseRetiredSeater(bindings, database)
    owner = make_rotation(database, handoffs, cells, bindings, owner_seater)

    task = asyncio.create_task(owner.rotate("cell-demo"))
    await owner_seater.entered_close_retired.wait()

    # The transfer already committed durably -- the cell shows the
    # replacement -- but the owner still holds its claim, stalled
    # retiring the incumbent's workspace; the queue item is still
    # present and bound.
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1
    assert rotation_event_count(database, "lead_rotation.completed") == 0
    assert _queue_items(database) == ["cell-demo"]
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(REPLACEMENT_SESSION)

    duplicate_seater = RecordingSeater(bindings, database)
    duplicate = make_rotation(database, handoffs, cells, bindings, duplicate_seater)
    duplicate_report = await duplicate.rotate("cell-demo")

    # The duplicate performs no ensure/seat/completion/dequeue effects
    # at all -- refused at phase "claim" before it ever touches its own
    # seater, the transfer, or the queue item.
    assert duplicate_report.ok is False
    assert duplicate_report.phase == "claim"
    assert duplicate_seater.calls == []
    assert duplicate_seater.close_retired_calls == []
    assert rotation_event_count(database, "lead_rotation.completed") == 0
    assert _queue_items(database) == ["cell-demo"]
    assert database.scalar(
        "SELECT handoff_id FROM rotation_queue WHERE cell_id = 'cell-demo'"
    ) is not None

    owner_seater.release_close_retired.set()
    report = await task

    # Once released, the owner alone completes: exactly one completion
    # event, the incumbent's seat closed exactly once, and the item
    # released exactly once.
    assert report.ok is True
    assert report.phase == "complete"
    assert owner_seater.close_retired_calls == [incumbent_binding.binding_id]
    assert rotation_event_count(database, "lead_rotation.completed") == 1
    assert database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type = 'project_cell.rotated'"
    ) == 1
    assert _queue_items(database) == []


@pytest.mark.asyncio
async def test_stalled_staging_blocks_a_newer_handoff_and_another_project(
    database: Database,
    profiles: ProfilePool,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    tmp_path: Path,
) -> None:
    """Merger correction 28fdca75 packet 3, required test 2: handoff A
    is stalled inside ``seater.stage`` -- its first-turn permit already
    durably granted, its residual seat not yet staged. A newer handoff
    B submitted for the SAME cell can neither stage nor revoke A's
    permit -- the resumption B would drive is refused at phase "claim"
    with zero seater calls, and A's permit stays ``active``. A
    concurrent request for a DIFFERENT project is refused at phase
    "queued" with zero seater calls; the queue keeps the same rows and
    positions, its head still bound to A's handoff. Releasing A lets it
    complete, and the queue then drains in order."""

    class StallingStageSeater(RecordingSeater):
        """A :class:`RecordingSeater` whose ``.stage()`` parks on a gate
        right after entering, so a test can deterministically interleave
        a newer handoff / a different project's request while the owner
        still holds the claim but has committed no seating effect yet."""

        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, **kwargs)  # type: ignore[arg-type]
            self.entered_stage = asyncio.Event()
            self.release_stage = asyncio.Event()

        async def stage(self, **identity: object) -> object:
            self.entered_stage.set()
            await self.release_stage.wait()
            return await super().stage(**identity)

    queue = QueueService(database, EventStore(database), {"alpha", "beta"})
    cell_ids = iter(["cell-alpha", "cell-beta"])
    session_ids = iter(
        [
            UUID("11111111-1111-4111-8111-111111111111"),
            UUID("11111111-1111-4111-8111-222222222222"),
        ]
    )
    replacement_ids = iter(
        [
            UUID("22222222-2222-4222-8222-111111111111"),
            UUID("22222222-2222-4222-8222-222222222222"),
        ]
    )
    runner.database = database
    runner.emit_handoff_ack = True
    # Real wall clock, not the frozen ``NOW``: A's staged replacement
    # seat's first-turn permit is only ever recognized against real
    # wall-clock time (``managed_launches.STAGED_REPLACEMENT_SQL``),
    # exactly as ``make_cells_with_replacements`` does for this same
    # reason elsewhere in this file.
    cells = ProjectCellService(
        database=database,
        events=EventStore(database),
        queue=queue,
        profiles=profiles,
        runner=runner,
        linear=RecordingLinear(),
        project_paths={"alpha": tmp_path / "alpha", "beta": tmp_path / "beta"},
        session_ids=lambda: next(session_ids),
        cell_ids=lambda: next(cell_ids),
        now=lambda: datetime.now(UTC),
        handoffs=handoffs,
        replacement_session_ids=lambda: next(replacement_ids),
    )
    for issue, project in (("ENG-1", "alpha"), ("ENG-2", "beta")):
        queue.admit(
            AdmissionRequest(
                issue_id=issue,
                project_key=project,
                linear_priority=1,
                admitted_by="operator",
                instruction_id=f"chat-{issue}",
            )
        )
        assert (await cells.dispatch(issue)).status == "working"
    # A genuine incumbent cmux seat to stage beside (dispatch alone
    # never binds one).
    bindings.bind_lead(
        project_key="alpha",
        cell_id="cell-alpha",
        session_id="11111111-1111-4111-8111-111111111111",
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    alpha_handoff = _submit_cell_handoff(handoffs, "cell-alpha")

    a_seater = StallingStageSeater(bindings, database)
    a_rotation = make_rotation(database, handoffs, cells, bindings, a_seater)
    task_a = asyncio.create_task(a_rotation.rotate("cell-alpha"))
    await a_seater.entered_stage.wait()

    # A's first-turn permit is already durably granted, before it ever
    # reaches staging.
    permits = database.execute(
        "SELECT state FROM handoff_execution_permits WHERE handoff_id = ?",
        (alpha_handoff,),
    ).fetchall()
    assert [str(row["state"]) for row in permits] == ["active"]
    queue_before = database.execute(
        "SELECT cell_id, position, handoff_id FROM rotation_queue "
        "ORDER BY position ASC"
    ).fetchall()
    assert [str(row["cell_id"]) for row in queue_before] == ["cell-alpha"]

    # A newer handoff B for the SAME cell cannot stage or revoke A's
    # permit: the resumption it would drive is refused at phase "claim"
    # with zero seater calls.
    beta_handoff = _submit_cell_handoff(handoffs, "cell-beta")
    handoff_b = _submit_cell_handoff(handoffs, "cell-alpha")
    b_seater = RecordingSeater(bindings, database)
    b_rotation = make_rotation(database, handoffs, cells, bindings, b_seater)
    b_report = await b_rotation.rotate("cell-alpha")

    assert b_report.ok is False
    assert b_report.phase == "claim"
    assert b_seater.calls == []
    permits_after_b = database.execute(
        "SELECT state FROM handoff_execution_permits WHERE handoff_id = ?",
        (alpha_handoff,),
    ).fetchall()
    assert [str(row["state"]) for row in permits_after_b] == ["active"]
    assert database.scalar(
        "SELECT COUNT(*) FROM handoff_execution_permits WHERE handoff_id = ?",
        (handoff_b,),
    ) == 0

    # A different project's own request cannot launch either: refused
    # at phase "queued" with zero seater calls.
    beta_seater = RecordingSeater(bindings, database)
    beta_rotation = make_rotation(database, handoffs, cells, bindings, beta_seater)
    beta_report = await beta_rotation.rotate("cell-beta")

    assert beta_report.ok is False
    assert beta_report.phase == "queued"
    assert beta_seater.calls == []
    assert beta_handoff != alpha_handoff

    # The queue keeps the same rows/positions, its head still bound to
    # A's handoff.
    queue_after = database.execute(
        "SELECT cell_id, position, handoff_id FROM rotation_queue "
        "ORDER BY position ASC"
    ).fetchall()
    assert [str(row["cell_id"]) for row in queue_after] == ["cell-alpha", "cell-beta"]
    assert int(queue_after[0]["position"]) == int(queue_before[0]["position"])
    assert str(queue_after[0]["handoff_id"]) == alpha_handoff

    # Release A: it completes...
    a_seater.release_stage.set()
    report_a = await task_a

    assert report_a.ok is True
    assert report_a.phase == "complete"
    assert _queue_items(database) == ["cell-beta"]

    # ...and the queue then drains in order.
    beta_retry_seater = RecordingSeater(bindings, database)
    beta_retry = make_rotation(database, handoffs, cells, bindings, beta_retry_seater)
    beta_retry_report = await beta_retry.rotate("cell-beta")

    assert beta_retry_report.ok is True
    assert beta_retry_report.phase == "complete"
    assert _queue_items(database) == []


# -- INFRA-579 S6: bounded relaunch and operator abandon ---------------------

FOURTH_SESSION = UUID("44444444-4444-4444-8444-444444444444")
FIFTH_SESSION = UUID("55555555-5555-4555-8555-555555555555")


def _stuck_registration_rotation(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> tuple[ProjectCellService, RecordingSeater, LeadRotation]:
    """A rotation whose replacements never register on the channel,
    minting a DISTINCT replacement session per launch."""

    runner.database = database
    runner.emit_handoff_ack = True
    cells = make_cells_with_replacements(
        database,
        queue,
        profiles,
        runner,
        handoffs,
        tmp_path,
        iter([REPLACEMENT_SESSION, THIRD_SESSION, FOURTH_SESSION, FIFTH_SESSION]),
    )
    seater = RecordingSeater(bindings, database, registers_channel=False)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)
    return cells, seater, rotation


def _open_permit_sessions(database: Database) -> list[str]:
    return [
        str(row["replacement_session_id"])
        for row in database.execute(
            "SELECT replacement_session_id FROM handoff_execution_permits "
            "WHERE state = 'active'"
        ).fetchall()
    ]


def _event_total(database: Database) -> int:
    return int(database.scalar("SELECT COUNT(*) FROM events"))


@pytest.mark.asyncio
async def test_stuck_registration_relaunches_a_fresh_replacement_after_the_bound(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    first_handoff = submit_handoff(handoffs)

    first = await rotation.rotate("cell-demo")
    second = await rotation.rotate("cell-demo")
    assert [first.phase, second.phase] == ["channel_registration"] * 2
    assert second.replacement_session == str(REPLACEMENT_SESSION)
    stuck_binding = second.binding_id

    # The third timed-out window reaches the per-replacement bound: the
    # stuck replacement is retired and the SAME rotation continues on a
    # fresh session through the ordinary submitted-handoff launch path.
    third = await rotation.rotate("cell-demo")

    assert third.ok is False
    assert third.phase == "channel_registration"
    assert third.replacement_session == str(THIRD_SESSION)
    assert third.handoff_id != first_handoff
    assert handoffs.get(third.handoff_id).state == "acknowledged"
    assert rotation_event_count(database, "lead_rotation.replacement_abandoned") == 1
    assert seater.retire_failed_seat_calls == [
        ("cell-demo", str(REPLACEMENT_SESSION), "replacement_abandoned")
    ]
    assert (
        database.scalar(
            "SELECT state FROM cmux_surface_bindings WHERE binding_id = ?",
            (stuck_binding,),
        )
        == "closed"
    )
    assert _open_permit_sessions(database) == [str(THIRD_SESSION)]
    # The old attempt is closed; the transfer never committed, so the
    # cell still names its incumbent.
    assert rotation._attempt_open(first_handoff) is False
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)
    active = bindings.active_lead("cell-demo")
    assert active is not None
    assert active.session_id == str(THIRD_SESSION)


@pytest.mark.asyncio
async def test_second_stuck_replacement_stops_at_abandon_required(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    for _ in range(3):
        relaunched = await rotation.rotate("cell-demo")
    assert relaunched.replacement_session == str(THIRD_SESSION)

    await rotation.rotate("cell-demo")
    stopped = await rotation.rotate("cell-demo")

    assert stopped.ok is False
    assert stopped.phase == "abandon_required"
    assert stopped.code == "abandon_required"
    assert stopped.replacement_session == str(THIRD_SESSION)
    assert "rotate-lead --cell cell-demo --abandon" in (stopped.failure or "")
    # No third replacement was launched.
    assert rotation_event_count(database, "lead_rotation.replacement_abandoned") == 1
    assert len(seater.retire_failed_seat_calls) == 1
    events_at_stop = _event_total(database)
    pending_at_stop = rotation_event_count(database, "lead_rotation.pending")
    calls_at_stop = len(seater.calls)

    replay = await rotation.rotate("cell-demo")

    assert replay.phase == "abandon_required"
    assert replay.code == "abandon_required"
    # Stops re-journaling pending: a further tick writes nothing at all.
    assert _event_total(database) == events_at_stop
    assert rotation_event_count(database, "lead_rotation.pending") == pending_at_stop
    assert len(seater.calls) == calls_at_stop


@pytest.mark.asyncio
async def test_abandon_closes_the_claim_and_a_new_rotation_is_admitted(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    assert cells.request_rotation(
        "cell-demo", "session", session_id=str(SESSION_ID)
    )
    handoff_id = submit_handoff(handoffs)
    pending = await rotation.rotate("cell-demo")
    assert pending.phase == "channel_registration"
    with pytest.raises(RotationAlreadyInFlight):
        cells.request_rotation("cell-demo", "session", session_id=str(SESSION_ID))

    abandoned = await rotation.abandon("cell-demo")

    assert abandoned.ok is True
    assert abandoned.phase == "abandoned"
    assert abandoned.handoff_id == handoff_id
    assert abandoned.replacement_session == str(REPLACEMENT_SESSION)
    assert seater.retire_failed_seat_calls == [
        ("cell-demo", str(REPLACEMENT_SESSION), "rotation_abandoned")
    ]
    assert rotation_event_count(database, "lead_rotation.abandoned") == 1
    assert rotation._attempt_open(handoff_id) is False
    assert _open_permit_sessions(database) == []
    assert (
        database.scalar(
            "SELECT COUNT(*) FROM rotation_queue WHERE cell_id = 'cell-demo'"
        )
        == 0
    )
    assert bindings.lead_rows_for_session("cell-demo", str(REPLACEMENT_SESSION)) == ()
    row = database.execute(
        "SELECT session_id, state FROM project_cells WHERE cell_id = 'cell-demo'"
    ).fetchone()
    assert (row["session_id"], row["state"]) == (str(SESSION_ID), "active")
    # The claim no longer refuses a fresh attempt: a new rotation request
    # is admitted, and the abandoned handoff itself will not be re-driven.
    assert cells.request_rotation(
        "cell-demo", "session", session_id=str(SESSION_ID)
    )
    events_before = _event_total(database)
    refused = await rotation.rotate("cell-demo")
    assert refused.ok is False
    assert refused.phase == "precondition"
    assert _event_total(database) == events_before
    claim, _token = rotation._claim_attempt(
        "cell-demo", handoff_id, check_reseat=False
    )
    assert claim is None


@pytest.mark.asyncio
async def test_abandon_without_an_open_attempt_refuses_with_zero_writes(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    seater: RecordingSeater,
) -> None:
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)
    events_before = _event_total(database)

    refused = await rotation.abandon("cell-demo")

    assert refused.ok is False
    assert refused.code == "no_open_attempt"
    assert refused.phase == "precondition"
    assert _event_total(database) == events_before
    assert seater.retire_failed_seat_calls == []


@pytest.mark.asyncio
async def test_abandon_retires_a_registered_but_untransferred_replacement(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-579 critique item 5: a registration alone never makes the
    replacement the lead -- only the committed transfer does -- so a
    registered replacement whose transfer never committed is abandonable."""

    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    await rotation.rotate("cell-demo")
    insert_active_registration(database, session_id=str(REPLACEMENT_SESSION))

    abandoned = await rotation.abandon("cell-demo")

    assert abandoned.ok is True
    assert abandoned.phase == "abandoned"
    assert rotation._attempt_open(handoff_id) is False
    assert seater.retire_failed_seat_calls == [
        ("cell-demo", str(REPLACEMENT_SESSION), "rotation_abandoned")
    ]
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)


@pytest.mark.asyncio
async def test_abandon_refuses_once_the_transfer_committed(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    await rotation.rotate("cell-demo")
    # The transfer committed (the cell now names the replacement) but the
    # attempt has not journaled its completion yet.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE project_cells SET session_id = ? WHERE cell_id = 'cell-demo'",
            (str(REPLACEMENT_SESSION),),
        )
    events_before = _event_total(database)

    refused = await rotation.abandon("cell-demo")

    assert refused.ok is False
    assert refused.code == "replacement_active"
    assert _event_total(database) == events_before
    assert seater.retire_failed_seat_calls == []


@pytest.mark.asyncio
async def test_replaying_abandon_is_a_no_op(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    await rotation.rotate("cell-demo")
    first = await rotation.abandon("cell-demo")
    assert first.phase == "abandoned"
    events_after_first = _event_total(database)

    replay = await rotation.abandon("cell-demo")

    assert replay.ok is True
    assert replay.phase == "already_abandoned"
    assert _event_total(database) == events_after_first
    assert len(seater.retire_failed_seat_calls) == 1


@pytest.mark.asyncio
async def test_unresolvable_replacement_template_refuses_and_the_attempt_yields(
    database: Database,
    queue: QueueService,
    cells: ProjectCellService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
) -> None:
    """INFRA-579 S7: the replacement's package preview refusing
    ``template_unresolved`` (``preview_replacement_snapshot``) surfaces as
    that coded refusal through ``rotate()``, before any replacement state
    -- never a launch on the incumbent's bound snapshot -- and the
    attempt closes so the claim yields."""

    from hermes_orchestrator.cli import _pending_rotation_work
    from hermes_orchestrator.seat_packages import (
        TEMPLATE_UNRESOLVED,
        ReplacementTemplateRefused,
    )

    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    starts_before = runner.start_count
    seater = PreflightSeater(
        bindings,
        database,
        refusal=ReplacementTemplateRefused(
            TEMPLATE_UNRESOLVED, "the implementer template does not resolve"
        ),
    )
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is False
    assert report.code == "template_unresolved"
    assert report.phase == "transfer"
    assert runner.start_count == starts_before
    assert handoffs.get(handoff_id).state == "submitted"
    assert seater.calls == []
    assert database.scalar("SELECT COUNT(*) FROM cmux_surface_bindings") == 0
    assert rotation._attempt_open(handoff_id) is False
    assert _pending_rotation_work(database) == ()


@pytest.mark.asyncio
async def test_a_crash_after_journaling_the_relaunch_converges_on_one_fresh_replacement(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-579 S6: the relaunch journals ``replacement_abandoned``
    before retiring or launching anything; a crash right after that write
    leaves only the marker, and the next ``rotate()`` finishes the relaunch
    exactly once instead of re-staging the stuck session."""

    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    first_handoff = submit_handoff(handoffs)
    await rotation.rotate("cell-demo")
    await rotation.rotate("cell-demo")
    # The crash: only the journal write of the relaunch landed.
    rotation._journal_replacement_abandoned(
        cell_id="cell-demo",
        handoff_id=first_handoff,
        replacement_session=str(REPLACEMENT_SESSION),
        claim_token=None,
    )

    resumed = await rotation.rotate("cell-demo")

    assert resumed.phase == "channel_registration"
    assert resumed.replacement_session == str(THIRD_SESSION)
    assert resumed.handoff_id != first_handoff
    assert rotation_event_count(database, "lead_rotation.replacement_abandoned") == 1
    assert seater.retire_failed_seat_calls == [
        ("cell-demo", str(REPLACEMENT_SESSION), "replacement_abandoned")
    ]
    assert _open_permit_sessions(database) == [str(THIRD_SESSION)]

    again = await rotation.rotate("cell-demo")

    assert again.replacement_session == str(THIRD_SESSION)
    assert len(seater.retire_failed_seat_calls) == 1
    assert database.scalar("SELECT COUNT(*) FROM handoffs") == 2


def _abandon_required_decisions(database: Database) -> list[tuple[str, str]]:
    return [
        (str(row["request_key"]), str(row["status"]))
        for row in database.execute(
            "SELECT request_key, status FROM operator_decisions "
            "WHERE category = 'rotation_abandon_required' ORDER BY recorded_at"
        ).fetchall()
    ]


@pytest.mark.asyncio
async def test_abandon_racing_an_in_progress_relaunch_is_refused(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-579 critique item 1, scenario A: the bounded relaunch is
    decided BEFORE this window's pending marker, so it runs under a claim
    that has not yielded. An ``--abandon`` landing while the relaunch is
    mid-flight (here: inside its seat retire) is refused
    ``rotation_owner_live`` and writes nothing; the relaunch finishes."""

    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    first_handoff = submit_handoff(handoffs)
    await rotation.rotate("cell-demo")
    await rotation.rotate("cell-demo")
    raced: list[object] = []
    events_in_race: list[int] = []

    async def abandon_mid_relaunch() -> None:
        before = _event_total(database)
        raced.append(await rotation.abandon("cell-demo"))
        events_in_race.append(_event_total(database) - before)

    seater.retire_hook = abandon_mid_relaunch

    relaunched = await rotation.rotate("cell-demo")

    assert len(raced) == 1
    assert raced[0].ok is False
    assert raced[0].code == "rotation_owner_live"
    assert events_in_race == [0]
    assert rotation_event_count(database, "lead_rotation.abandoned") == 0
    assert relaunched.phase == "channel_registration"
    assert relaunched.replacement_session == str(THIRD_SESSION)
    assert relaunched.handoff_id != first_handoff
    assert database.scalar("SELECT COUNT(*) FROM handoffs") == 2
    assert rotation._attempt_open(relaunched.handoff_id) is True


@pytest.mark.asyncio
async def test_abandon_that_loses_its_claim_while_retiring_journals_nothing(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """Abandon's final transaction re-checks that its own claim is still
    the newest open owner; a takeover that landed while it awaited the
    seat retire refuses ``rotation_owner_live`` with nothing journaled."""

    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    await rotation.rotate("cell-demo")

    async def foreign_takeover() -> None:
        with database.transaction() as connection:
            EventStore(database).append(
                connection,
                EventInput(
                    event_type="lead_rotation.takeover",
                    aggregate_type="handoff",
                    aggregate_id=handoff_id,
                    payload={"cell_id": "cell-demo", "claim_token": "foreign"},
                ),
            )

    seater.retire_hook = foreign_takeover
    queue_before = _queue_items(database)
    permits_before = _open_permit_sessions(database)

    refused = await rotation.abandon("cell-demo")

    assert refused.ok is False
    assert refused.code == "rotation_owner_live"
    assert rotation_event_count(database, "lead_rotation.abandoned") == 0
    assert rotation._attempt_open(handoff_id) is True
    assert _queue_items(database) == queue_before
    assert _open_permit_sessions(database) == permits_before == [
        str(REPLACEMENT_SESSION)
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("crash_after_close", [False, True])
async def test_two_ticks_on_the_convergence_branch_submit_exactly_one_handoff(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    crash_after_close: bool,
) -> None:
    """INFRA-579 critique item 1, scenario B: a relaunch crashed after
    journaling ``replacement_abandoned`` (and, in the second shape, after
    closing the attempt too). Two ticks then both reach the convergence
    branch; the second, landing while the first is mid-relaunch, is
    refused at the claim, and exactly ONE fresh handoff is submitted."""

    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    first_handoff = submit_handoff(handoffs)
    await rotation.rotate("cell-demo")
    await rotation.rotate("cell-demo")
    rotation._journal_replacement_abandoned(
        cell_id="cell-demo",
        handoff_id=first_handoff,
        replacement_session=str(REPLACEMENT_SESSION),
        claim_token=None,
    )
    if crash_after_close:
        assert rotation._journal_completed(
            "cell-demo", first_handoff, None, outcome="replacement_abandoned"
        )
    second_tick: list[object] = []

    async def concurrent_tick() -> None:
        second_tick.append(await rotation.rotate("cell-demo"))

    seater.retire_hook = concurrent_tick

    first_tick = await rotation.rotate("cell-demo")

    assert first_tick.replacement_session == str(THIRD_SESSION)
    assert first_tick.handoff_id != first_handoff
    assert len(second_tick) == 1
    assert second_tick[0].ok is False
    assert second_tick[0].phase == "claim"
    assert database.scalar("SELECT COUNT(*) FROM handoffs") == 2
    assert _open_permit_sessions(database) == [str(THIRD_SESSION)]

    # A later tick on the converged rotation submits nothing further.
    await rotation.rotate("cell-demo")
    assert database.scalar("SELECT COUNT(*) FROM handoffs") == 2


@pytest.mark.asyncio
async def test_a_replacement_awaiting_dialog_confirmation_is_not_relaunched(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-579 critique item 2: an open ``channel.approval_required``
    receipt for the replacement means it is waiting on the operator's
    development-channel dialog; relaunching would only raise the same
    dialog again, so the bound neither relaunches nor stops the rotation."""

    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    ControlOperations(database, events=EventStore(database)).record(
        kind="channel.approval_required",
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(REPLACEMENT_SESSION),
        result={
            "first_failure": "anchor_present",
            "session_id": str(REPLACEMENT_SESSION),
        },
        reason="CHANNEL CONFIRMATION REQUIRED: confirm the dialog",
    )

    reports = [await rotation.rotate("cell-demo") for _ in range(5)]

    assert [report.phase for report in reports] == ["channel_registration"] * 5
    assert {report.replacement_session for report in reports} == {
        str(REPLACEMENT_SESSION)
    }
    assert rotation_event_count(database, "lead_rotation.replacement_abandoned") == 0
    assert seater.retire_failed_seat_calls == []
    assert database.scalar("SELECT COUNT(*) FROM handoffs") == 1
    assert rotation._attempt_open(handoff_id) is True
    assert _abandon_required_decisions(database) == []


@pytest.mark.asyncio
async def test_seat_pid_windows_count_toward_the_relaunch_bound(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-579 critique item 3: every timed-out window for the
    replacement except ``channel_trust`` counts -- two ``seat_pid``
    windows plus one ``channel_registration`` window reach the bound."""

    runner.database = database
    runner.emit_handoff_ack = True
    cells = make_cells_with_replacements(
        database,
        queue,
        profiles,
        runner,
        handoffs,
        tmp_path,
        iter([REPLACEMENT_SESSION, THIRD_SESSION, FOURTH_SESSION]),
    )
    seater = LaunchRecordingSeater(bindings, database, registers_channel=False)
    probe = RecordingSeatRootProbe(pid=None)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, seat_root_probe=probe
    )
    await start_cell(cells, queue)
    first_handoff = submit_handoff(handoffs)

    first = await rotation.rotate("cell-demo")
    second = await rotation.rotate("cell-demo")
    assert [first.phase, second.phase] == ["seat_pid", "seat_pid"]
    probe.set_pid(4242)

    third = await rotation.rotate("cell-demo")

    assert third.replacement_session == str(THIRD_SESSION)
    assert third.handoff_id != first_handoff
    assert seater.retire_failed_seat_calls == [
        ("cell-demo", str(REPLACEMENT_SESSION), "replacement_abandoned")
    ]
    assert rotation_event_count(database, "lead_rotation.replacement_abandoned") == 1


@pytest.mark.asyncio
async def test_abandon_required_raises_one_operator_decision_and_abandon_withdraws_it(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-579 critique item 4: the first ``abandon_required`` raises
    one laneless, non-gating ``rotation_abandon_required`` operator
    decision; every replay finds it and writes nothing; the operator's
    ``--abandon`` withdraws it."""

    from hermes_orchestrator.operator_decisions import (
        LANELESS_DECISION_CATEGORIES,
        NON_GATING_DECISION_CATEGORIES,
    )

    assert "rotation_abandon_required" in NON_GATING_DECISION_CATEGORIES
    assert "rotation_abandon_required" in LANELESS_DECISION_CATEGORIES
    cells, _seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    for _ in range(4):
        await rotation.rotate("cell-demo")
    assert _abandon_required_decisions(database) == []

    stopped = await rotation.rotate("cell-demo")

    assert stopped.code == "abandon_required"
    key = f"rotation_abandon_required:{stopped.handoff_id}"
    assert _abandon_required_decisions(database) == [(key, "pending")]
    row = database.execute(
        "SELECT cell_id, paused_scope, question FROM operator_decisions "
        "WHERE request_key = ?",
        (key,),
    ).fetchone()
    assert row["cell_id"] == "cell-demo"
    assert row["paused_scope"] == "cell:cell-demo"
    assert "rotate-lead --cell cell-demo --abandon" in row["question"]

    for _ in range(2):
        replay = await rotation.rotate("cell-demo")
        assert replay.code == "abandon_required"
    assert _abandon_required_decisions(database) == [(key, "pending")]

    abandoned = await rotation.abandon("cell-demo")

    assert abandoned.phase == "abandoned"
    assert _abandon_required_decisions(database) == [(key, "rejected")]


def test_approving_the_abandon_decision_runs_the_abandon_and_resolves_it(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """Correction e677d58a packet 4: approving a pending
    ``rotation_abandon_required`` decision through the general
    operator-decision answer path (``DecisionInbox.resolve``, exactly
    ``apply_operator_decision``'s production path) performs
    ``LeadRotation.abandon(cell, handoff_id=H)`` -- not nothing, as
    before this correction, which left the queue head held forever
    once an Approve merely flipped the decision's status. A replay
    (a duplicate answer for the same decision) writes nothing further.

    Plain ``def`` (not ``async``/``@pytest.mark.asyncio``): the
    ``abandon_rotation`` callback -- exactly like the production
    ``_abandon_rotation_via_lead_rotation`` -- drives ``rotation.abandon``
    with its own ``asyncio.run``, which raises if called from inside an
    already-running event loop. Every async step here gets its own
    ``asyncio.run`` instead, matching ``DecisionInbox.resolve``'s real
    (synchronous, no-event-loop) callers."""

    from hermes_orchestrator.decision_inbox import DecisionInbox
    from hermes_orchestrator.lead_wakes import LeadTerminalWakes
    from hermes_orchestrator.operator_decisions import (
        DecisionRefused,
        OperatorDecisions,
    )

    cells, _seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    asyncio.run(start_cell(cells, queue))
    submit_handoff(handoffs)
    for _ in range(4):
        asyncio.run(rotation.rotate("cell-demo"))
    stopped = asyncio.run(rotation.rotate("cell-demo"))
    assert stopped.code == "abandon_required"
    handoff_id = stopped.handoff_id
    key = f"rotation_abandon_required:{handoff_id}"
    decision_row = database.execute(
        "SELECT decision_id FROM operator_decisions WHERE request_key = ?",
        (key,),
    ).fetchone()
    assert decision_row is not None
    decision_id = str(decision_row["decision_id"])

    def abandon_rotation(cell_id: str, handoff_id: str) -> None:
        asyncio.run(rotation.abandon(cell_id, handoff_id=handoff_id))

    events = EventStore(database)
    inbox = DecisionInbox(
        database,
        decisions=OperatorDecisions(database),
        wakes=LeadTerminalWakes(database=database, events=events),
        events=events,
        abandon_rotation=abandon_rotation,
    )
    before = rotation_event_count(database, "lead_rotation.abandoned")

    result = inbox.resolve(
        decision_id,
        status="approved",
        answer="approved: run the abandon",
        source_message="operator note",
    )

    assert result.decision.status == "approved"
    assert rotation_event_count(database, "lead_rotation.abandoned") == before + 1
    assert (
        database.execute(
            "SELECT 1 FROM rotation_queue WHERE cell_id = 'cell-demo' "
            "AND (handoff_id = ? OR handoff_id IS NULL)",
            (handoff_id,),
        ).fetchone()
        is None
    )
    resolved_row = database.execute(
        "SELECT status FROM operator_decisions WHERE decision_id = ?",
        (decision_id,),
    ).fetchone()
    assert resolved_row["status"] == "approved"

    with pytest.raises(DecisionRefused):
        inbox.resolve(
            decision_id,
            status="approved",
            answer="again",
            source_message="operator note",
        )
    assert rotation_event_count(database, "lead_rotation.abandoned") == before + 1


@pytest.mark.asyncio
async def test_a_capped_incumbent_gets_a_fresh_machine_handoff_after_abandon(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-579 critique item 6: abandoning the rotation of a
    provider-capped incumbent keeps the cell ``handoff_required``, and
    capacity reconciliation no longer treats the abandoned handoff as the
    one that carries the cap -- it forms a fresh machine handoff."""

    from hermes_orchestrator.seat_evidence import (
        SeatAuthority,
        SeatCapacityObservation,
        evidence_key_for,
    )

    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    profile_alias = str(
        database.scalar(
            "SELECT profile_alias FROM project_cells WHERE cell_id = 'cell-demo'"
        )
    )
    ref = CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent")
    binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias=profile_alias,
        ref=ref,
    )
    worker = database.execute(
        "SELECT generation FROM worker_bindings "
        "WHERE cell_id = 'cell-demo' AND state = 'active'"
    ).fetchone()
    authority = SeatAuthority(
        binding_id=binding.binding_id,
        seat_generation=binding.generation,
        worker_generation=None if worker is None else int(worker["generation"]),
        package_hash=None,
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias=profile_alias,
        lane_role="development",
        workspace_uuid=ref.workspace_uuid,
        surface_uuid=ref.surface_uuid,
        seat_pid=4242,
    )
    line = "Approaching Fable usage limit · resets in 5 days"
    reported = cells.report_provider_limit(
        SeatCapacityObservation(
            authority=authority,
            limit_kind="fable",
            line=line,
            resets_at=None,
            observed_at=NOW,
            evidence_key=evidence_key_for(authority, limit_kind="fable", line=line),
        )
    )
    assert reported["already_recorded"] is False
    machine_handoff = str(
        database.scalar(
            "SELECT handoff_id FROM handoffs WHERE cell_id = 'cell-demo' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1"
        )
    )
    document = handoffs.get(machine_handoff).document
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        worktree=WorktreeState(
            branch=document.branch,
            head=document.commits[0],
            origin_head=document.commits[0],
            dirty=False,
        ),
    )
    pending = await rotation.rotate("cell-demo")
    assert pending.phase == "channel_registration"
    assert pending.handoff_id == machine_handoff
    assert rotation._incumbent_provider_capped("cell-demo", str(SESSION_ID))

    abandoned = await rotation.abandon("cell-demo")

    assert abandoned.phase == "abandoned"
    assert database.scalar(
        "SELECT state FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == "handoff_required"

    completed = cells.reconcile_capacity_ingestion()

    assert "cell-demo" in completed
    newest = database.execute(
        "SELECT handoff_id, state FROM handoffs WHERE cell_id = 'cell-demo' "
        "ORDER BY created_at DESC, rowid DESC LIMIT 1"
    ).fetchone()
    assert str(newest["handoff_id"]) != machine_handoff
    assert str(newest["state"]) == "submitted"
    assert database.scalar(
        "SELECT COUNT(*) FROM rotation_queue WHERE cell_id = 'cell-demo'"
    ) == 1


# -- INFRA-579 round 3 critique ---------------------------------------------


@pytest.mark.asyncio
async def test_a_registered_replacement_whose_pid_never_matches_is_never_relaunched(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-579 round 3, item 1 (the critic's probe): a replacement that
    registered its channel but whose claude root never matches its cmux
    surface is never retired and relaunched. After its bounded windows it
    stops at ``abandon_required`` (one operator decision), launches
    nothing more over ten ticks, and a late pid match still completes the
    rotation and withdraws the decision."""

    runner.database = database
    runner.emit_handoff_ack = True
    cells = make_cells_with_replacements(
        database,
        queue,
        profiles,
        runner,
        handoffs,
        tmp_path,
        iter([REPLACEMENT_SESSION, THIRD_SESSION, FOURTH_SESSION, FIFTH_SESSION]),
    )
    seater = LaunchRecordingSeater(bindings, database, registers_channel=True)
    probe = RecordingSeatRootProbe(pid=None)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, seat_root_probe=probe
    )
    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)

    reports = [await rotation.rotate("cell-demo") for _ in range(3)]
    # INFRA-579 round 4, item 2: past the first stop, every tick refuses
    # BEFORE any claim -- no takeover, renewal or pending marker.
    events_at_stop = _event_total(database)
    for _ in range(8):
        reports.append(await rotation.rotate("cell-demo"))
        assert _event_total(database) == events_at_stop

    assert [report.phase for report in reports[:2]] == ["seat_pid"] * 2
    assert {report.phase for report in reports[2:]} == {"abandon_required"}
    assert {report.code for report in reports[2:]} == {"abandon_required"}
    assert "registered its channel" in (reports[2].failure or "")
    assert {report.replacement_session for report in reports} == {
        str(REPLACEMENT_SESSION)
    }
    assert rotation_event_count(database, "lead_rotation.replacement_abandoned") == 0
    assert seater.retire_failed_seat_calls == []
    assert database.scalar("SELECT COUNT(*) FROM handoffs") == 1
    assert database.scalar(
        "SELECT COUNT(DISTINCT session_id) FROM managed_launches "
        "WHERE cell_id = 'cell-demo' AND session_id != ?",
        (str(SESSION_ID),),
    ) == 1
    key = f"rotation_abandon_required:{handoff_id}"
    assert _abandon_required_decisions(database) == [(key, "pending")]
    assert rotation._attempt_open(handoff_id) is True
    assert database.scalar(
        "SELECT session_id FROM project_cells WHERE cell_id = 'cell-demo'"
    ) == str(SESSION_ID)

    probe.set_pid(4242)
    done = await rotation.rotate("cell-demo")

    assert done.ok is True
    assert done.replacement_session == str(REPLACEMENT_SESSION)
    assert rotation._attempt_open(handoff_id) is False
    assert _abandon_required_decisions(database) == [(key, "rejected")]
    # The late match went through the claimed path: it claimed, associated
    # the pid and journaled the completion.
    assert _event_total(database) > events_at_stop
    assert rotation_event_count(database, "lead_rotation.takeover") >= 1
    assert database.scalar(
        "SELECT seat_pid FROM managed_launches WHERE session_id = ?",
        (str(REPLACEMENT_SESSION),),
    ) == 4242


@pytest.mark.asyncio
async def test_abandon_succeeds_between_ticks_of_a_registered_unmatched_stop(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-579 round 4, item 2: the registered-but-pid-unmatched stop
    holds no claim between ticks, so ``--abandon`` (with the decision's
    own ``--handoff``) is never refused ``rotation_owner_live``."""

    runner.database = database
    runner.emit_handoff_ack = True
    cells = make_cells_with_replacements(
        database,
        queue,
        profiles,
        runner,
        handoffs,
        tmp_path,
        iter([REPLACEMENT_SESSION, THIRD_SESSION, FOURTH_SESSION]),
    )
    seater = LaunchRecordingSeater(bindings, database, registers_channel=True)
    probe = RecordingSeatRootProbe(pid=None)
    rotation = make_rotation(
        database, handoffs, cells, bindings, seater, seat_root_probe=probe
    )
    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    for _ in range(4):
        stopped = await rotation.rotate("cell-demo")
    assert stopped.code == "abandon_required"

    abandoned = await rotation.abandon("cell-demo", handoff_id=handoff_id)

    assert abandoned.ok is True, abandoned.failure
    assert rotation._attempt_open(handoff_id) is False
    assert _abandon_required_decisions(database) == [
        (f"rotation_abandon_required:{handoff_id}", "rejected")
    ]
    assert seater.retire_failed_seat_calls[-1][1] == str(REPLACEMENT_SESSION)


@pytest.mark.asyncio
async def test_late_registration_completes_the_rotation_and_withdraws_the_decision(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-579 round 3, item 3: the ``rotation_abandon_required``
    decision is withdrawn in the completion transaction when the last
    replacement registers late and the rotation completes normally."""

    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    for _ in range(5):
        stopped = await rotation.rotate("cell-demo")
    assert stopped.code == "abandon_required"
    key = f"rotation_abandon_required:{stopped.handoff_id}"
    assert _abandon_required_decisions(database) == [(key, "pending")]

    # The late sidecar registration, and the trust anchor
    # ChannelTrustConfirmer pins once it registers.
    seat = bindings.lead_seat_for("cell-demo", str(THIRD_SESSION))
    assert seat is not None
    insert_active_registration(database, session_id=str(THIRD_SESSION))
    insert_active_trust_anchor(
        database,
        session_id=str(THIRD_SESSION),
        workspace_uuid=seat.workspace_uuid,
        surface_uuid=seat.surface_uuid,
        cell_id="cell-demo",
        profile_alias=str(seat.profile_alias),
        canonical_entry_path="/fake/channel-pkg/dist/index.js",
    )
    done = await rotation.rotate("cell-demo")

    assert done.ok is True
    assert done.replacement_session == str(THIRD_SESSION)
    assert rotation._attempt_open(stopped.handoff_id) is False
    assert _abandon_required_decisions(database) == [(key, "rejected")]
    answer = database.scalar(
        "SELECT answer FROM operator_decisions WHERE request_key = ?", (key,)
    )
    assert "complete" in str(answer)

    # The decision's own command names that handoff: once a LATER
    # rotation is in flight, the stale command refuses with zero writes.
    submit_handoff(handoffs)
    await rotation.rotate("cell-demo")
    events_before = _event_total(database)
    retired_before = len(seater.retire_failed_seat_calls)

    stale = await rotation.abandon("cell-demo", handoff_id=stopped.handoff_id)

    assert stale.ok is False
    assert stale.code == "no_open_attempt"
    assert _event_total(database) == events_before
    assert len(seater.retire_failed_seat_calls) == retired_before


class _InterleavingHandoffs:
    """Passes through to the real :class:`HandoffService`, running
    ``before_get`` once on the first ``get`` -- i.e. after ``abandon``'s
    pre-reads of the cell and the open attempt, before its claim."""

    def __init__(self, inner: HandoffService, before_get: Callable[[], None]) -> None:
        self._inner = inner
        self._before_get: Callable[[], None] | None = before_get

    def get(self, handoff_id: str) -> object:
        if self._before_get is not None:
            hook, self._before_get = self._before_get, None
            hook()
        return self._inner.get(handoff_id)

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


@pytest.mark.asyncio
@pytest.mark.parametrize("completion_committed", [True, False])
async def test_abandon_refuses_a_transfer_that_commits_after_its_pre_checks(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
    completion_committed: bool,
) -> None:
    """INFRA-579 round 3, item 2: the daemon's transfer (and, in one
    shape, its completion) commits between ``abandon``'s pre-checks and
    its claim. The claim transaction re-checks both, so abandon refuses
    -- ``no_open_attempt`` once the attempt closed, ``replacement_active``
    once only the transfer landed -- and the new incumbent is untouched:
    no fresh attempt, no retire, no abandoned event."""

    cells, seater, rotation = _stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    handoff_id = submit_handoff(handoffs)
    pending = await rotation.rotate("cell-demo")
    assert pending.phase == "channel_registration"

    def daemon_completes() -> None:
        with database.transaction() as connection:
            connection.execute(
                "UPDATE project_cells SET session_id = ? WHERE cell_id = 'cell-demo'",
                (str(REPLACEMENT_SESSION),),
            )
        if completion_committed:
            assert rotation._journal_completed(
                "cell-demo", handoff_id, str(REPLACEMENT_SESSION)
            )

    rotation._handoffs = _InterleavingHandoffs(handoffs, daemon_completes)  # type: ignore[assignment]
    cell_before: list[tuple[str, str]] = []
    events_before: list[int] = []

    def snapshot() -> None:
        row = database.execute(
            "SELECT session_id, state FROM project_cells WHERE cell_id = 'cell-demo'"
        ).fetchone()
        cell_before.append((str(row["session_id"]), str(row["state"])))
        events_before.append(_event_total(database))

    original_claim = rotation._claim_attempt

    def claim_after_snapshot(*args: object, **kwargs: object) -> object:
        snapshot()
        return original_claim(*args, **kwargs)  # type: ignore[arg-type]

    rotation._claim_attempt = claim_after_snapshot  # type: ignore[method-assign]

    refused = await rotation.abandon("cell-demo")

    assert refused.ok is False
    assert refused.code == (
        "no_open_attempt" if completion_committed else "replacement_active"
    )
    assert _event_total(database) == events_before[0]
    assert rotation_event_count(database, "lead_rotation.abandoned") == 0
    assert seater.retire_failed_seat_calls == []
    row = database.execute(
        "SELECT session_id, state FROM project_cells WHERE cell_id = 'cell-demo'"
    ).fetchone()
    assert (str(row["session_id"]), str(row["state"])) == cell_before[0]
    assert str(row["session_id"]) == str(REPLACEMENT_SESSION)
    assert _open_permit_sessions(database) == [str(REPLACEMENT_SESSION)]
    assert rotation._attempt_open(handoff_id) is (not completion_committed)


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.mark.asyncio
async def test_a_handoff_blocked_before_staging_still_gets_full_windows(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-579 round 4, item 3: the first window opens at the claim that
    staged the replacement, never at the handoff's first-ever claim. A
    handoff whose seat failed an hour before its replacement was staged
    still gets three full ``registration_wait_seconds`` windows."""

    runner.database = database
    runner.emit_handoff_ack = True
    cells = make_cells_with_replacements(
        database,
        queue,
        profiles,
        runner,
        handoffs,
        tmp_path,
        iter([REPLACEMENT_SESSION, THIRD_SESSION, FOURTH_SESSION]),
    )
    seater = LaunchRecordingSeater(bindings, database, registers_channel=False)
    probe = RecordingSeatRootProbe(pid=None)
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        seat_root_probe=probe,
        registration_wait_seconds=60,
    )
    rotation._sleep = _no_sleep  # type: ignore[assignment]
    await start_cell(cells, queue)
    first_handoff = submit_handoff(handoffs)

    def age_journal(seconds: float) -> None:
        with database.transaction() as connection:
            for row in connection.execute(
                "SELECT sequence, occurred_at FROM events"
            ).fetchall():
                stamp = datetime.fromisoformat(str(row["occurred_at"]))
                connection.execute(
                    "UPDATE events SET occurred_at = ? WHERE sequence = ?",
                    ((stamp - timedelta(seconds=seconds)).isoformat(), row["sequence"]),
                )

    # Blocked before staging: the claim is journaled, the seat fails.
    seater.fail_next = True
    blocked = await rotation.rotate("cell-demo")
    assert blocked.phase == "seat"
    age_journal(3600)

    # Staged an hour later: this window returns at once (no real wait),
    # so measured from the staging claim it does not count.
    staged = await rotation.rotate("cell-demo")
    assert staged.phase == "seat_pid"
    assert staged.replacement_session == str(REPLACEMENT_SESSION)
    assert (
        rotation._replacement_window_count(first_handoff, str(REPLACEMENT_SESSION))
        == 0
    )

    for expected in (1, 2):
        age_journal(61)
        report = await rotation.rotate("cell-demo")
        assert report.replacement_session == str(REPLACEMENT_SESSION)
        assert (
            rotation._replacement_window_count(
                first_handoff, str(REPLACEMENT_SESSION)
            )
            == expected
        )
    assert rotation_event_count(database, "lead_rotation.replacement_abandoned") == 0

    age_journal(61)
    relaunched = await rotation.rotate("cell-demo")

    assert relaunched.replacement_session == str(THIRD_SESSION)
    assert rotation_event_count(database, "lead_rotation.replacement_abandoned") == 1


@pytest.mark.asyncio
async def test_windows_that_return_without_waiting_do_not_collapse_the_bound(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """INFRA-579 round 3, item 4: ``_associate_seat_pid`` returns at once
    when the replacement's managed launch is not at its current seat
    generation. Back-to-back ticks like that never reach the bound; a
    window counts only once ``registration_wait_seconds`` of wall-clock
    time elapsed since it opened, and the third such window relaunches."""

    runner.database = database
    runner.emit_handoff_ack = True
    cells = make_cells_with_replacements(
        database,
        queue,
        profiles,
        runner,
        handoffs,
        tmp_path,
        iter([REPLACEMENT_SESSION, THIRD_SESSION, FOURTH_SESSION]),
    )
    seater = LaunchRecordingSeater(bindings, database, registers_channel=False)
    probe = RecordingSeatRootProbe(pid=None)
    rotation = make_rotation(
        database,
        handoffs,
        cells,
        bindings,
        seater,
        seat_root_probe=probe,
        registration_wait_seconds=60,
    )
    rotation._sleep = _no_sleep  # type: ignore[assignment]
    await start_cell(cells, queue)
    first_handoff = submit_handoff(handoffs)
    first = await rotation.rotate("cell-demo")
    assert first.phase == "seat_pid"
    # The launch record no longer matches the seat's current generation:
    # every later association refuses immediately, without waiting.
    with database.transaction() as connection:
        connection.execute(
            "UPDATE managed_launches SET generation = generation + 100 "
            "WHERE session_id = ?",
            (str(REPLACEMENT_SESSION),),
        )

    back_to_back = [await rotation.rotate("cell-demo") for _ in range(4)]

    assert {report.phase for report in back_to_back} == {"seat_pid"}
    assert rotation_event_count(database, "lead_rotation.replacement_abandoned") == 0
    assert (
        rotation._replacement_window_count(first_handoff, str(REPLACEMENT_SESSION))
        == 0
    )

    def age_journal(seconds: float) -> None:
        with database.transaction() as connection:
            for row in connection.execute(
                "SELECT sequence, occurred_at FROM events"
            ).fetchall():
                stamp = datetime.fromisoformat(str(row["occurred_at"]))
                connection.execute(
                    "UPDATE events SET occurred_at = ? WHERE sequence = ?",
                    ((stamp - timedelta(seconds=seconds)).isoformat(), row["sequence"]),
                )

    for expected in (1, 2):
        age_journal(61)
        report = await rotation.rotate("cell-demo")
        assert report.replacement_session == str(REPLACEMENT_SESSION)
        assert (
            rotation._replacement_window_count(
                first_handoff, str(REPLACEMENT_SESSION)
            )
            == expected
        )
    assert rotation_event_count(database, "lead_rotation.replacement_abandoned") == 0

    age_journal(61)
    relaunched = await rotation.rotate("cell-demo")

    assert relaunched.replacement_session == str(THIRD_SESSION)
    assert relaunched.handoff_id != first_handoff
    assert rotation_event_count(database, "lead_rotation.replacement_abandoned") == 1


# -- INFRA-579 S5: keep the replacement's channel capability alive while -----
# -- its attempt is open -----------------------------------------------------


class CapabilityRecordingSeater(RecordingSeater):
    """A :class:`RecordingSeater` wired to a REAL
    ``channel_hub.ChannelCapabilities`` over ``tmp_path`` -- mirroring
    exactly what the real ``CmuxLeadSeater`` does at every point it
    touches a capability (``_seat_command_parts``' ``generate()`` at
    seat time, ``retire_failed_seat``'s and ``close_retired``'s
    ``cleanup()`` once a seat is safely gone) -- so a test can assert
    on the actual on-disk capability file instead of only the fake's
    own call list."""

    def __init__(
        self,
        bindings: CmuxSurfaceBindings,
        database: Database,
        capabilities: ChannelCapabilities,
        **kwargs: object,
    ) -> None:
        super().__init__(bindings, database, **kwargs)
        self._capabilities = capabilities

    async def ensure(self, **identity: object) -> object:
        # Mirror ``LaunchRecordingSeater.ensure``'s freshness check: an
        # idempotent re-ensure of an already-bound replacement session
        # (production's ``_reuse`` early return) must never reissue the
        # capability -- only a genuinely fresh bind does.
        cell_id = str(identity["cell_id"])
        session_id = str(identity["session_id"])
        existing = self._bindings.active_lead(cell_id)
        fresh_bind = existing is None or existing.session_id != session_id
        bound = await super().ensure(**identity)
        if fresh_bind:
            self._capabilities.issue(session_id)
        return bound

    async def stage(self, **identity: object) -> object:
        cell_id = str(identity["cell_id"])
        session_id = str(identity["session_id"])
        # ``RecordingSeater.stage`` has three branches: (1) an already-
        # staged/promoted seat for this exact session -- idempotent,
        # no new capability; (2) no incumbent to overlap, falling back
        # to ``self.ensure()`` (our override above, which already
        # decides freshness on its own); (3) a genuine fresh staged
        # residual beside a live incumbent -- the only branch this
        # override itself must issue for.
        already_staged = self._bindings.lead_seat_for(cell_id, session_id) is not None
        fell_back = self._bindings.active_lead(cell_id) is None
        staged = await super().stage(**identity)
        if not already_staged and not fell_back:
            self._capabilities.issue(session_id)
        return staged

    async def close_retired(self, retired: object) -> bool:
        result = await super().close_retired(retired)
        self._capabilities.retire(str(retired.session_id))
        return result

    async def retire_failed_seat(
        self, *, cell_id: str, session_id: str, reason: str
    ) -> bool:
        result = await super().retire_failed_seat(
            cell_id=cell_id, session_id=session_id, reason=reason
        )
        self._capabilities.retire(session_id)
        return result


def _capability_stuck_registration_rotation(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> tuple[
    ProjectCellService, ChannelCapabilities, CapabilityRecordingSeater, LeadRotation
]:
    """The same stuck-registration shape as ``_stuck_registration_
    rotation`` (a replacement that never registers on the channel), but
    with a real ``ChannelCapabilities`` behind the seater so a test can
    assert on the capability file directly."""

    runner.database = database
    runner.emit_handoff_ack = True
    cells = make_cells_with_replacements(
        database,
        queue,
        profiles,
        runner,
        handoffs,
        tmp_path,
        iter([REPLACEMENT_SESSION, THIRD_SESSION, FOURTH_SESSION, FIFTH_SESSION]),
    )
    capabilities = ChannelCapabilities(database=database, state_dir=tmp_path / "state")
    seater = CapabilityRecordingSeater(
        bindings, database, capabilities, registers_channel=False
    )
    rotation = make_rotation(database, handoffs, cells, bindings, seater)
    return cells, capabilities, seater, rotation


@pytest.mark.asyncio
async def test_registration_timeout_keeps_capability_file(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """The rule: ``channel_hub`` cleanup/retire for a rotation
    replacement runs only once the attempt is abandoned or a
    retirement has completed -- never on a registration timeout that
    reports ``pending``. Proven on the real on-disk capability file
    (``channel_hub.ChannelCapabilities``), not merely on whether the
    fake seater's ``retire_failed_seat`` was called."""

    cells, capabilities, seater, rotation = _capability_stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    submit_handoff(handoffs)

    pending = await rotation.rotate("cell-demo")

    assert pending.ok is False
    assert pending.phase == "channel_registration"
    assert pending.pending is True
    capability_path = capabilities.path_for(str(REPLACEMENT_SESSION))
    assert capability_path.is_file()
    assert seater.retire_failed_seat_calls == []


@pytest.mark.asyncio
async def test_replaying_the_registration_timeout_writes_nothing_new(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """A rerun that still finds the SAME replacement unregistered renews
    the attempt's ownership claim and journals its own fresh
    ``lead_rotation.pending`` marker (ordinary per-tick bookkeeping,
    unrelated to S5 -- each renewed claim is itself a new ownership
    event, so the existing per-owner dedup does not suppress it). What
    the S5 rule guarantees is narrower and holds regardless: no
    replay of a still-``pending`` timeout ever re-touches the
    replacement's channel capability -- the on-disk token is not
    reissued (identical bytes) or retired, and the seater's cleanup
    path is never reached, no matter how many times the same timeout
    is observed."""

    cells, capabilities, seater, rotation = _capability_stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    capability_path = capabilities.path_for(str(REPLACEMENT_SESSION))

    first = await rotation.rotate("cell-demo")
    assert first.phase == "channel_registration"
    assert capability_path.is_file()
    token_after_first = capability_path.read_bytes()

    # A second tick still re-verifies (idempotently re-``ensure``s) the
    # already-bound replacement seat, exactly as production's own
    # ``_reuse`` early return does on every rotate() call -- that is
    # ordinary bookkeeping, not a rebind. What must never happen is a
    # fresh capability issue or retire.
    second = await rotation.rotate("cell-demo")

    assert second.phase == "channel_registration"
    assert second.replacement_session == str(REPLACEMENT_SESSION)
    assert capability_path.is_file()
    assert capability_path.read_bytes() == token_after_first
    assert seater.retire_failed_seat_calls == []


@pytest.mark.asyncio
async def test_abandon_retires_the_replacements_capability_file(
    database: Database,
    queue: QueueService,
    profiles: ProfilePool,
    runner: RecordingRunner,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """The other half of the S5 rule: once the attempt is genuinely
    abandoned, the replacement's capability IS retired -- the file is
    removed, not merely left to rot."""

    cells, capabilities, seater, rotation = _capability_stuck_registration_rotation(
        database, queue, profiles, runner, handoffs, bindings, tmp_path
    )
    await start_cell(cells, queue)
    submit_handoff(handoffs)
    capability_path = capabilities.path_for(str(REPLACEMENT_SESSION))

    pending = await rotation.rotate("cell-demo")
    assert pending.phase == "channel_registration"
    assert capability_path.is_file()

    abandoned = await rotation.abandon("cell-demo")

    assert abandoned.ok is True
    assert abandoned.phase == "abandoned"
    assert not capability_path.exists()
    assert seater.retire_failed_seat_calls == [
        ("cell-demo", str(REPLACEMENT_SESSION), "rotation_abandoned")
    ]


@pytest.mark.asyncio
async def test_completed_rotation_retires_the_incumbents_capability_file(
    database: Database,
    queue: QueueService,
    handoffs: HandoffService,
    bindings: CmuxSurfaceBindings,
    runner: RecordingRunner,
    profiles: ProfilePool,
    tmp_path: Path,
) -> None:
    """The third leg of the S5 rule: a COMPLETED retirement (the old
    incumbent's seat, closed only after the transfer commits) still
    retires its capability -- while the replacement's own capability,
    now the active lead's channel, is left completely untouched."""

    replacement_ids = iter([REPLACEMENT_SESSION, THIRD_SESSION])
    cells = make_cells_with_replacements(
        database, queue, profiles, runner, handoffs, tmp_path, replacement_ids
    )
    await start_cell(cells, queue)
    incumbent_binding = bindings.bind_lead(
        project_key="demo",
        cell_id="cell-demo",
        session_id=str(SESSION_ID),
        profile_alias="max-a",
        ref=CmuxSurfaceRef(workspace_uuid="ws-incumbent", surface_uuid="sf-incumbent"),
    )
    capabilities = ChannelCapabilities(database=database, state_dir=tmp_path / "state")
    incumbent_capability = capabilities.issue(str(SESSION_ID))
    submit_handoff(handoffs)
    seater = CapabilityRecordingSeater(bindings, database, capabilities)
    rotation = make_rotation(database, handoffs, cells, bindings, seater)

    report = await rotation.rotate("cell-demo")

    assert report.ok is True
    assert report.phase == "complete"
    assert seater.close_retired_calls == [incumbent_binding.binding_id]
    assert not incumbent_capability.exists()
    replacement_capability = capabilities.path_for(str(REPLACEMENT_SESSION))
    assert replacement_capability.is_file()
