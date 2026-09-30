"""Tests for ``restore-channel`` -- the supported post-reboot recovery for
a managed Builder seat that came back without its hermes-control channel
(INFRA-297, correction c3fda0b5 packet 1), including both live shapes of
2026-09-09: agent surface 12 / worker 4 / stale config 13, and PR2
surface 3 / worker 3 / stale config 4."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_orchestrator.activation import RuntimeActivator
from hermes_orchestrator.channel_hub import (
    ChannelCapabilities,
    ChannelLauncher,
    channel_registration_status,
)
from hermes_orchestrator.channel_restore import (
    OWN_REFUSAL_REASONS,
    ChannelAlreadyActive,
    RestoreChannel,
    RestoreChannelRefused,
    RestoreChannelReport,
    config_matches,
    restore_channel_command,
    resume_command_loads_exactly,
)
from hermes_orchestrator.channel_trust import (
    APPROVED_PROMPT_PATTERN,
    ChannelTrustAnchors,
    _dist_tree_sha256,
)
from hermes_orchestrator.cmux import (
    CmuxCliAdapter,
    CmuxSurfaceProcesses,
    CmuxSurfaceRef,
    CmuxUnavailable,
    resume_command_after_managed_env_prefix,
)
from hermes_orchestrator.cmux_surfaces import (
    ChannelTrustConfirmer,
    CmuxSurfaceBindings,
    TrustWatchRefused,
)
from hermes_orchestrator.control_operations import ControlOperations
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventInput, EventStore
from hermes_orchestrator.lead_children import LeadChildTracker
from hermes_orchestrator.lead_restart import REFUSAL_REASONS, production_evidence_source
from hermes_orchestrator.managed_launches import record_managed_launch
from hermes_orchestrator.process_identity import (
    ClaudeRootAmbiguous,
    ProcessCandidate,
    live_claude_root,
)
from hermes_orchestrator.stalls import StallEvidence
from hermes_orchestrator.system_winddown import (
    complete_resume,
    request_resume,
    request_wind_down,
)
from tests.test_cmux import FakeFactory, FakeProcess
from tests.test_lead_restart import FakeChildren, FakePort, root


def _control_server(document: dict) -> dict:
    """The one control-channel entry of a channel config, under whichever
    accepted spelling it carries.

    INFRA-394: the launcher writes ``harness-control`` from now on while
    a config (or an anchor) left on disk before the rename carries
    ``hermes-control``. These fixtures deliberately keep BOTH shapes --
    a stale legacy config, a legacy anchor row, a legacy live resume
    command -- so this reader is how a test says "the control server"
    without pinning which spelling produced it."""

    servers = document["mcpServers"]
    keys = [key for key in ("harness-control", "hermes-control") if key in servers]
    assert len(keys) == 1, servers
    return servers[keys[0]]


NOW = datetime(2026, 9, 9, 21, 0, 0, tzinfo=UTC)
BOOT = datetime(2026, 9, 9, 20, 15, 29, tzinfo=UTC)
BEFORE_BOOT = datetime(2026, 9, 9, 18, 35, 0, tzinfo=UTC)
HEALTHY = StallEvidence()
#: Real OS process creation timestamps are wall-clock epoch seconds, and
#: INFRA-319 (Sol correction C10 round 2) decides successor authority by
#: asking whether a process was created by THIS restore's own respawn
#: attempt -- so the fixture's incumbent must genuinely predate the
#: restore and its replacement must genuinely follow the respawn.
SEAT_CREATE_TIME = NOW.timestamp() - 200.0
#: A matching process that already existed when the restore began: newer
#: than the incumbent, but created BEFORE the respawn attempt, so it is
#: never this respawn's own successor.
PRE_RESPAWN_CREATE_TIME = NOW.timestamp() - 100.0
#: The process this restore's respawn actually produced.
REPLACEMENT_CREATE_TIME = NOW.timestamp() + 1.0
CMUX_BIN = "/Applications/cmux.app/Contents/Resources/bin/cmux"
#: The exact development-channel confirmation dialog Claude CLI 2.1.267
#: shows for the managed launch (INFRA-300 production evidence).
DIALOG_TEXT = (
    "WARNING Loading development channels\n"
    "Channel: server:hermes-control\n"
    "1. I am using this for local development\n"
    "2. Exit\n"
    "Press Enter to confirm"
)


class ConfirmingPort(FakePort):
    """The restart test port plus the two bounded trust-gate operations:
    a readable screen and the single fixed Enter keypress."""

    def __init__(self) -> None:
        super().__init__()
        self.screen = ""
        self.screen_error: Exception | None = None
        self.confirmed: list[CmuxSurfaceRef] = []
        self.read_calls = 0
        #: Real seconds the gate's FINAL live read (every read after the
        #: watch snapshot) takes before answering.
        self.final_read_delay = 0.0
        #: Real seconds the one Enter takes before it lands.
        self.press_delay = 0.0
        #: Runs inside the awaited respawn, before it returns.
        self.on_respawn: Callable[[], None] | None = None
        #: When set, every read goes through this (a real adapter).
        self.read_delegate: Callable[[CmuxSurfaceRef, int], Awaitable[str]] | None = (
            None
        )
        #: INFRA-319 (C10 round 3): the pids cmux itself attributes to the
        #: surface this port respawned -- by construction the intended
        #: replacement (9001) -- as ``workspace_processes`` reports them.
        #: A racing unrelated process is never attributed here.
        self.surface_pids: list[int] = [9001]
        #: INFRA-475: cmux's live layout, workspace -> surface -> the pids
        #: in that surface's process tree. By default the seat (1001)
        #: runs in the bound surface, as it does in production.
        self.workspaces: dict[str, dict[str, list[int]]] = {
            REF.workspace_uuid: {REF.surface_uuid: [1001]}
        }
        #: Real seconds the attribution read takes; how many reads were
        #: cancelled mid-flight (reaped by the gate) and how many finished.
        self.attribution_delay = 0.0
        self.attribution_cancelled = 0
        self.attribution_completed = 0

    async def respawn_surface(self, ref: CmuxSurfaceRef, command: str) -> None:
        await super().respawn_surface(ref, command)
        if self.on_respawn is not None:
            self.on_respawn()

    async def live_workspace_uuids(self) -> frozenset[str]:
        return frozenset(self.workspaces)

    async def workspace_processes(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceProcesses, ...]:
        """cmux's ``top --workspace <uuid> --processes`` over the modelled
        layout. A workspace cmux no longer has (the stored UUID after a
        cmux restore re-minted it) fails exactly as the CLI does. After a
        respawn, the respawned surface's tree is ``surface_pids``."""

        key = next(
            (
                uuid
                for uuid in self.workspaces
                if uuid.lower() == workspace_uuid.lower()
            ),
            None,
        )
        if key is None:
            raise CmuxUnavailable("cmux top: no such workspace")
        surfaces = {
            surface: list(pids) for surface, pids in self.workspaces[key].items()
        }
        if self.respawn_calls:
            ref = self.respawn_calls[-1][0]
            if ref.workspace_uuid.lower() == key.lower():
                if self.attribution_delay:
                    try:
                        await asyncio.sleep(self.attribution_delay)
                    except asyncio.CancelledError:
                        self.attribution_cancelled += 1
                        raise
                self.attribution_completed += 1
                surfaces[ref.surface_uuid] = list(self.surface_pids)
        return tuple(
            CmuxSurfaceProcesses(
                pane_uuid="pane",
                surface_uuid=surface,
                process_names=tuple("claude" for _ in pids),
                process_ids=tuple(pids),
            )
            for surface, pids in surfaces.items()
        )

    async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
        self.read_calls += 1
        if self.read_delegate is not None:
            return await self.read_delegate(ref, lines)
        if self.screen_error is not None:
            raise self.screen_error
        if self.final_read_delay and (
            threading.current_thread() is not threading.main_thread()
        ):
            # Only the gate's bounded final read (which runs off the
            # loop thread by construction) is slow; watch polls are not.
            await asyncio.sleep(self.final_read_delay)
        return self.screen

    async def confirm_channel_dialog(self, ref: CmuxSurfaceRef) -> None:
        if self.press_delay:
            await asyncio.sleep(self.press_delay)
        self.confirmed.append(ref)


@dataclass(frozen=True, slots=True)
class Shape:
    """One live Builder shape."""

    name: str
    project: str
    cell: str
    session: str
    profile: str
    surface_generation: int
    worker_generation: int
    stale_config_generation: int
    cwd: str
    #: The immutable runtime whose entry the live anchor pins.
    anchor_runtime: str


AGENT = Shape(
    name="agent",
    project="agent-orchestration",
    cell="a07da635-fbff-4f1b-b806-9b889db6554a",
    session="9eec08d5-fdb3-449d-ad31-f635d5abfd23",
    profile="max-c",
    surface_generation=12,
    worker_generation=4,
    stale_config_generation=13,
    cwd="/Users/josystem/hermes-orchestrator-live",
    anchor_runtime="d64099453a5e389830650cfff38d10c2d31ee4c4",
)
PR2 = Shape(
    name="pr2",
    project="pr2",
    cell="3c63019b-440f-4e96-b1d8-d7d8d2896277",
    session="ed6b5862-4986-4974-b0dc-aadaa3a468e3",
    profile="max-b",
    surface_generation=3,
    worker_generation=3,
    stale_config_generation=4,
    cwd="/Users/josystem/Work/jo-loans-pr2-harness",
    anchor_runtime="f562cc740c6db3d82f897eaac220c8fa56d382c2",
)
ACTIVE_RUNTIME = "15b4dfcdca5546417ac37884eaa4cd9e38afb58e"
REF = CmuxSurfaceRef(
    workspace_uuid="C5F5EB4B-1876-4CD2-B028-DD0DC3BCCC29",
    surface_uuid="17FDB10C-2A8D-4208-A8F4-10D5C02FC223",
)


def live_cmux_resume_binding(shape: Shape) -> str:
    """The exact ``agent-hook`` resume command cmux itself stored for the
    live agent surface (``cmux surface resume get --json``, 2026-09-09):
    a ``cd`` guard, ``/bin/sh -c``, the ``CMUX_CLAUDE_WRAPPER_SHIM``
    printf dance, and a plain ``--resume`` with NO channel. restore-channel
    must never read, trust, or persist it."""

    return (
        f"cd -- '{shape.cwd}' 2>/dev/null || [ ! -d '{shape.cwd}' ] && "
        '/bin/sh -c \'"$([ -x "${CMUX_CLAUDE_WRAPPER_SHIM:-}" ] && '
        "printf '\\''%s'\\'' \"$CMUX_CLAUDE_WRAPPER_SHIM\" || printf claude)\" "
        f"'\\''--resume'\\'' '\\''{shape.session}'\\'' "
        "'\\''--permission-mode'\\'' '\\''bypassPermissions'\\'''"
    )


@pytest.fixture
def database(tmp_path: Path) -> Iterator[Database]:
    value = Database.open(tmp_path / "state.db")
    try:
        yield value
    finally:
        value.close()


@pytest.fixture
def bindings(database: Database) -> CmuxSurfaceBindings:
    return CmuxSurfaceBindings(
        database=database, events=EventStore(database), now=lambda: NOW
    )


class Fixture:
    """One seeded shape plus the real code-owned launcher over tmp paths."""

    def __init__(
        self,
        database: Database,
        bindings: CmuxSurfaceBindings,
        tmp_path: Path,
        shape: Shape,
    ) -> None:
        self.database = database
        self.bindings = bindings
        self.shape = shape
        self.state_dir = tmp_path / "state"
        (self.state_dir / "channels").mkdir(parents=True)
        # The anchor's immutable runtime and the ACTIVE runtime carry
        # byte-identical hermes-control packages at different paths.
        self.old_root = self._package_root(shape.anchor_runtime)
        self.old_entry = self.old_root / "dist" / "src" / "main.js"
        self.old_entry.parent.mkdir(parents=True)
        self.old_entry.write_text("// sidecar\n")
        (self.old_root / "package.json").write_text(
            json.dumps({"name": "hermes-control", "version": "1.0.0"})
        )
        self.active_root = self._package_root(ACTIVE_RUNTIME)
        shutil.copytree(self.old_root, self.active_root)
        self.entry = self.active_root / "dist" / "src" / "main.js"
        # The DB's active runtime generation is the ACTIVE pointer's
        # directory, as runtime-activate records it (critique D1).
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO runtime_activations("
                "activation_id, schema_version, generation, binary_path, "
                "checkout_root, git_sha, database_schema, state, reason, "
                "activated_at, updated_at) VALUES "
                "('activation-active', 1, 174, '/bin/hermes', ?, ?, ?, "
                "'active', NULL, ?, ?)",
                (
                    str(self.state_dir / "runtimes" / ACTIVE_RUNTIME),
                    ACTIVE_RUNTIME,
                    database.schema_version(),
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
        self.node = tmp_path / "bin" / "node"
        self.node.parent.mkdir()
        self.node.write_text("#!/bin/sh\nexit 0\n")
        self.node.chmod(0o755)
        # The anchored executable: ``$HOME/.local/bin/claude`` is a symlink
        # to the installed version, exactly as in production; the managed
        # launch names it bare and the code-owned search path resolves it.
        self.home = tmp_path / "home"
        self.claude_real = (
            self.home / ".local" / "share" / "claude" / "versions" / "2.1.267"
        )
        self.claude_real.parent.mkdir(parents=True)
        self.claude_real.write_text("#!/bin/sh\nexit 0\n")
        self.claude_real.chmod(0o755)
        self.claude_bin = self.home / ".local" / "bin"
        self.claude_bin.mkdir(parents=True)
        self.anchored_claude = self.claude_bin / "claude"
        self.anchored_claude.symlink_to(self.claude_real)
        self.search_path = f"{tmp_path / 'codex'}:{self.claude_bin}:/opt/homebrew/bin"
        self.capabilities = ChannelCapabilities(
            database=database, state_dir=self.state_dir, now=lambda: NOW
        )
        self.anchors = ChannelTrustAnchors(database, events=EventStore(database))
        self.launcher = ChannelLauncher(
            state_dir=self.state_dir,
            capabilities=self.capabilities,
            sidecar_entry=self.entry,
            node_binary=self.node,
        )
        self.config_path = self.launcher.config_path_for(shape.session)
        self.port = ConfirmingPort()
        self.control = ControlOperations(
            self.database, events=EventStore(self.database), now=lambda: NOW
        )
        self.table: list[ProcessCandidate] = [self.seat_process()]

    def seat_process(self, **overrides: object) -> ProcessCandidate:
        """The live managed seat exactly as the process table shows it:
        the exact session argv, the launch-owned workspace, a readable
        creation time, and the OS executable actually running (the
        anchored ``claude`` symlink production resolves)."""

        fields: dict[str, object] = {
            "pid": 1001,
            "ppid": 1,
            "argv": self.seat_argv(),
            "create_time": SEAT_CREATE_TIME,
            "cwd": self.shape.cwd,
            "executable": str(self.anchored_claude),
        }
        fields.update(overrides)
        return ProcessCandidate(**fields)  # type: ignore[arg-type]

    def _package_root(self, runtime: str) -> Path:
        return self.state_dir / "runtimes" / runtime / "channels" / "hermes-control"

    def claude_argv(self, command: str | None = None) -> tuple[str, ...]:
        """The managed launch's claude argv, bare ``claude`` first."""

        tokens = shlex.split(command or self.managed_command())
        return tuple(tokens[3:])  # after ``env K=V K=V``

    def anchored_argv(self, command: str | None = None) -> tuple[str, ...]:
        """The same argv with its executable normalized to the anchored
        absolute path -- the anchor template shape production records."""

        return (str(self.anchored_claude), *self.claude_argv(command)[1:])

    def normalized_command(self) -> str:
        """The durable managed command exactly as ``restore-channel``
        respawns it: the bare ``claude`` normalized to the anchored
        absolute executable (INFRA-299) AND the development-channel
        entry normalized to the canonical spelling (INFRA-394 Reviewer
        correction, packet 1) -- the regenerated config's sole
        ``mcpServers`` key is ``harness-control``, and Claude Code
        resolves ``server:<name>`` against that key."""

        tokens = shlex.split(self.managed_command())
        argv = [
            "server:harness-control" if token == "server:hermes-control" else token
            for token in self.anchored_argv()
        ]
        return shlex.join([*tokens[:3], *argv])

    def seat_argv(self) -> tuple[str, ...]:
        return ("claude", "--resume", self.shape.session, "--permission-mode", "x")

    def sidecar_argv(self) -> tuple[str, ...]:
        return (str(self.node), str(self.entry))

    def managed_command(self, config: Path | None = None) -> str:
        shape = self.shape
        prompt = self.state_dir / "runtimes" / "d640994" / "prompts" / "claude-lead.md"
        return (
            f"env CMUX_CLAUDE_HOOKS_DISABLED=1 CMUX_CLAUDE_HOOK_CMUX_BIN={CMUX_BIN} "
            f"claude --resume {shape.session} --dangerously-skip-permissions "
            f"--append-system-prompt-file {prompt} "
            f"--mcp-config {config or self.config_path} "
            "--dangerously-load-development-channels server:hermes-control"
        )

    def seed(
        self,
        *,
        registration_state: str | None = "closed",
        closed_at: datetime | None = BEFORE_BOOT + timedelta(hours=2),
        close_reason: str | None = "hub_lost",
        connected_at: datetime = BEFORE_BOOT,
        with_package: bool = True,
        launch_command: str | None = "default",
        launch_cwd: str | None = "default",
        launch_pid: int | None = 1001,
        launch_create_time: float | None = SEAT_CREATE_TIME,
        stale_config: bool = True,
        anchor_at_active: bool = False,
        anchor_template: tuple[str, ...] | None = None,
    ) -> None:
        shape = self.shape
        anchor_entry = self.entry if anchor_at_active else self.old_entry
        anchor_root = self.active_root if anchor_at_active else self.old_root
        binding = self.bindings.bind_lead(
            project_key=shape.project,
            cell_id=shape.cell,
            session_id=shape.session,
            profile_alias=shape.profile,
            ref=REF,
        )
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE cmux_surface_bindings SET generation = ? WHERE binding_id = ?",
                (shape.surface_generation, binding.binding_id),
            )
            connection.execute(
                "INSERT INTO process_leases(lease_id, worker_id, project_key, "
                "kind, pid, pgid, executable, cwd, create_time, state, "
                "acquired_at, updated_at) VALUES ('lease-seat', ?, ?, "
                "'claude_lead', 1001, 1001, 'claude', ?, 1.0, 'stopped', ?, ?)",
                (
                    shape.session,
                    shape.project,
                    shape.cwd,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO project_cells(cell_id, project_key, state, "
                "profile_alias, session_id, lane_role, created_at, updated_at) "
                "VALUES (?, ?, 'active', ?, ?, 'development', ?, ?)",
                (
                    shape.cell,
                    shape.project,
                    shape.profile,
                    shape.session,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
            if registration_state is not None:
                connection.execute(
                    "INSERT INTO channel_registrations(registration_id, project_key, "
                    "cell_id, session_id, profile_alias, generation, state, "
                    "connected_at, closed_at, close_reason, peer_pid, seat_pid) "
                    "VALUES ('reg-prior', ?, ?, ?, ?, ?, ?, ?, ?, ?, 3001, 63054)",
                    (
                        shape.project,
                        shape.cell,
                        shape.session,
                        shape.profile,
                        shape.surface_generation,
                        registration_state,
                        connected_at.isoformat(),
                        None if closed_at is None else closed_at.isoformat(),
                        close_reason,
                    ),
                )
            connection.execute(
                "INSERT INTO channel_trust_anchors("
                "anchor_id, cell_id, profile_alias, canonical_entry_path, "
                "entry_owner_uid, entry_sha256, dist_tree_sha256, "
                "manifest_name, manifest_version, channel_entry, build_mtime, "
                "launch_argv_template_json, workspace_uuid, surface_uuid, "
                "session_id, prompt_pattern, state, created_at, retired_at) "
                "VALUES ('anchor-1', ?, ?, ?, ?, ?, ?, "
                "'hermes-control', '1.0.0', 'server:hermes-control', ?, ?, ?, ?, "
                "?, ?, 'active', ?, NULL)",
                (
                    shape.cell,
                    shape.profile,
                    str(anchor_entry),
                    os.getuid(),
                    hashlib.sha256(anchor_entry.read_bytes()).hexdigest(),
                    _dist_tree_sha256(anchor_root),
                    datetime.fromtimestamp(
                        anchor_entry.stat().st_mtime, tz=UTC
                    ).isoformat(),
                    json.dumps(list(anchor_template or self.anchored_argv())),
                    REF.workspace_uuid,
                    REF.surface_uuid,
                    shape.session,
                    APPROVED_PROMPT_PATTERN,
                    NOW.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO worker_bindings(binding_id, cell_id, generation, "
                "session_id, profile_alias, state, bound_at) VALUES "
                "('worker-1', ?, ?, ?, ?, 'active', ?)",
                (
                    shape.cell,
                    shape.worker_generation,
                    shape.session,
                    shape.profile,
                    NOW.isoformat(),
                ),
            )
            if with_package:
                connection.execute(
                    "INSERT INTO role_package_snapshots(content_hash, package_id, "
                    "role, canonical_json, created_at) VALUES ('pkg', 'impl', "
                    "'implementer', '{}', ?)",
                    (NOW.isoformat(),),
                )
                connection.execute(
                    "INSERT INTO seat_package_bindings(seat_id, generation, "
                    "content_hash, bound_at) VALUES (?, ?, 'pkg', ?)",
                    (shape.cell, shape.worker_generation, NOW.isoformat()),
                )
        if launch_command is not None:
            record_managed_launch(
                self.database,
                cell_id=shape.cell,
                session_id=shape.session,
                generation=shape.surface_generation,
                settings_sha256=None,
                env={
                    "CMUX_CLAUDE_HOOKS_DISABLED": "1",
                    "CMUX_CLAUDE_HOOK_CMUX_BIN": CMUX_BIN,
                },
                command=(
                    self.managed_command()
                    if launch_command == "default"
                    else launch_command
                ),
                # INFRA-319 (C09): production's ``_activate_lead_seat``
                # records the exact workspace it launched into; the
                # historical reconciliation proves a live seat against
                # THIS, never against the candidate's own observation.
                launch_cwd=launch_cwd if launch_cwd != "default" else shape.cwd,
                # INFRA-319 (C09 round 2): the causally established
                # incarnation ``associate_seat_pid`` records once the
                # live root is positively proven for this binding.
                launch_pid=launch_pid,
                launch_create_time=launch_create_time,
                now=lambda: BEFORE_BOOT,
            )
        if stale_config:
            # The failed post-boot relaunch left the canonical file naming
            # the LOST generation and a retired capability path.
            self.config_path.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "hermes-control": {
                                "type": "stdio",
                                "command": str(self.node),
                                "args": [str(self.entry)],
                                "env": {
                                    "HERMES_CONTROL_GENERATION": str(
                                        shape.stale_config_generation
                                    )
                                },
                            }
                        }
                    }
                )
            )

    def replace_process_lease_with_fable_worktree(self, path: str) -> None:
        """Leave only an active Fable issue-worktree as legacy cwd evidence."""

        with self.database.transaction() as connection:
            connection.execute("DELETE FROM process_leases")
            connection.execute(
                "INSERT INTO work_claims(claim_id, project_key, issue_id, cell_id, "
                "role, child_lane, state, opened_at, updated_at) VALUES "
                "('claim-legacy', ?, 'INFRA-315', ?, 'development', '', "
                "'active', ?, ?)",
                (
                    self.shape.project,
                    self.shape.cell,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )
            connection.execute(
                "INSERT INTO worktree_leases(lease_id, project_key, issue_id, "
                "repo_path, path, branch, remote, state, writer_role, cleanup_owner, "
                "acquired_at, updated_at) VALUES ('lease-legacy', ?, 'INFRA-315', "
                "'/Users/josystem/hermes-orchestrator', ?, 'feature/infra-315', "
                "'origin', 'active', 'fable', NULL, ?, ?)",
                (
                    self.shape.project,
                    path,
                    NOW.isoformat(),
                    NOW.isoformat(),
                ),
            )

    def root_probe(self, session_id: str) -> object | None:
        """``default_root_probe`` over the fake table: the production
        ``live_claude_root`` predicate, ambiguity as the ``True`` sentinel."""

        try:
            return live_claude_root(session_id, processes=lambda: tuple(self.table))
        except ClaudeRootAmbiguous:
            return True

    def real_children(self) -> LeadChildTracker:
        return LeadChildTracker(self.database, control=self.control, now=lambda: NOW)

    def confirmer(
        self, *, wait_seconds: int = 30, real_time: bool = False
    ) -> ChannelTrustConfirmer:
        """The REAL code-owned trust gate over the fake surface: the live
        argv is the relaunched seat's (the anchored absolute executable),
        the entry resolver is the active runtime's entry, and the clock
        ticks without sleeping -- or, for the elapsed-time proofs, the
        real monotonic clock with real (short) polls."""

        ticks = iter(tick / 10 for tick in range(100_000))

        async def _yield(_seconds: float) -> None:
            await asyncio.sleep(0)

        return ChannelTrustConfirmer(
            database=self.database,
            events=EventStore(self.database),
            control=self.control,
            port=self.port,
            entry_resolver=lambda: self.entry,
            live_argv=lambda _session: list(self.anchored_argv()),
            wait_seconds=wait_seconds,
            poll_seconds=0.01 if real_time else 2.0,
            clock=time.monotonic if real_time else (lambda: next(ticks)),
            sleep=asyncio.sleep if real_time else _yield,
        )

    def register_replacement(self, post_respawn_children=None) -> None:
        """The relaunched seat (pid 9001) hosts its sidecar (peer 4001)
        as a direct child, which registers active for this exact seat."""

        self.table[:] = [
            self.replacement_seat(),
            *(
                post_respawn_children
                if post_respawn_children is not None
                else (ProcessCandidate(pid=4001, ppid=9001, argv=self.sidecar_argv()),)
            ),
        ]
        with self.database.transaction() as connection:
            connection.execute(
                "INSERT INTO channel_registrations(registration_id, project_key, "
                "cell_id, session_id, profile_alias, generation, state, "
                "connected_at, peer_pid, seat_pid) VALUES ('reg-new', ?, ?, ?, "
                "?, ?, 'active', ?, 4001, 9001)",
                (
                    self.shape.project,
                    self.shape.cell,
                    self.shape.session,
                    self.shape.profile,
                    self.shape.surface_generation,
                    (NOW + timedelta(seconds=1)).isoformat(),
                ),
            )

    def replacement_seat(self, **overrides: object) -> ProcessCandidate:
        """The relaunched seat as the process table shows it: pid 9001,
        the anchored claude argv naming this session, in the durable
        lead location."""

        fields: dict[str, object] = {
            "pid": 9001,
            "ppid": 1,
            "argv": self.seat_argv(),
            # A respawn is by construction a NEWER process incarnation
            # than the incumbent it replaced (INFRA-319, C10).
            "create_time": REPLACEMENT_CREATE_TIME,
            "cwd": self.shape.cwd,
            "executable": str(self.anchored_claude),
        }
        fields.update(overrides)
        return ProcessCandidate(**fields)  # type: ignore[arg-type]

    def replace_active_lead(self) -> tuple[str, str]:
        """A concurrent replacement: the cell's active lead binding now
        carries a different (valid) session, surface, and generation."""

        session = str(uuid.uuid4())
        surface = str(uuid.uuid4())
        with self.database.transaction() as connection:
            connection.execute(
                "UPDATE cmux_surface_bindings SET session_id = ?, surface_uuid = ?, "
                "generation = generation + 1 WHERE role = 'lead' AND cell_id = ? "
                "AND state = 'active'",
                (session, surface, self.shape.cell),
            )
        return session, surface

    def identity_snapshot(self) -> dict[str, object]:
        anchor = self.anchors.active_for_cell(self.shape.cell)
        assert anchor is not None
        counts = {
            table: self.database.scalar(f"SELECT COUNT(*) FROM {table}")
            for table in (
                "channel_registrations",
                "lead_assignments",
                "work_claims",
                "worktree_leases",
                "channel_trust_anchors",
                "cmux_surface_bindings",
            )
        }
        return {
            **counts,
            "anchor": (anchor.anchor_id, anchor.session_id, anchor.surface_uuid),
        }

    def operation(
        self,
        *,
        children: object | None = None,
        root_probe=None,
        sleep=None,
        evidence_source=None,
        confirmer="default",
        now=None,
        clock=None,
        **options,
    ) -> RestoreChannel:
        async def _default_sleep(_seconds: float) -> None:
            return None

        return RestoreChannel(
            self.database,
            self.bindings,
            self.port,
            state_dir=self.state_dir,
            launcher=self.launcher,
            capabilities=self.capabilities,
            anchors=self.anchors,
            evidence_source=evidence_source or (lambda _binding: HEALTHY),
            children=children if children is not None else FakeChildren(),
            root_probe=root_probe or self.root_probe,
            search_path=self.search_path,
            now=now or (lambda: NOW),
            sleep=sleep or _default_sleep,
            confirmer=self.confirmer() if confirmer == "default" else confirmer,
            processes=lambda: tuple(self.table),
            pid_exists=lambda pid: any(item.pid == pid for item in self.table),
            # A constant clock keeps the reconnect wait sleep-counted;
            # the elapsed-time proofs pass the real monotonic clock.
            clock=clock or (lambda: 0.0),
            **options,
        )

    def refusal(self, operation: RestoreChannel | None = None) -> RestoreChannelRefused:
        with pytest.raises(RestoreChannelRefused) as excinfo:
            asyncio.run(
                (operation or self.operation()).run(self.shape.cell, wait_seconds=1)
            )
        assert self.port.respawn_calls == []
        return excinfo.value

    def verified_run(
        self,
        *,
        post_respawn_children=None,
        children=None,
        evidence_source=None,
        dialog: str | None = DIALOG_TEXT,
        register_immediately: bool = False,
        wait_seconds: int = 8,
        real_time_gate: bool = False,
        real_time_restart: bool = False,
        before_dialog: Callable[[], None] | None = None,
        vanish_after_respawn: bool = False,
        late_process: bool = False,
        ambiguous_root: bool = False,
        racing_seat: bool = False,
        replacement: ProcessCandidate | None = None,
        register_at: float | None = None,
        **options,
    ) -> RestoreChannelReport:
        post_respawn_probes = 0
        scheduled = False

        def _root_probe(session_id: str) -> object | None:
            # The incumbent until the respawn; the replacement after.
            nonlocal post_respawn_probes
            if not self.port.respawn_calls:
                return self.root_probe(session_id)
            post_respawn_probes += 1
            if vanish_after_respawn:
                return None
            if ambiguous_root:
                # More than one unrelated live claude root names the
                # session: the production probe's ambiguity sentinel.
                return True
            if racing_seat:
                # The REAL production predicate over the live table, so
                # an unrelated process that also names this session is
                # resolved exactly as production would resolve it.
                return self.root_probe(session_id)
            if late_process and post_respawn_probes == 1:
                # The respawn RPC returned, but Claude is not yet in the
                # process table on the very first look.
                return None
            return root(9001)

        async def _sleep_and_register(_seconds: float) -> None:
            # The relaunched Claude stops at its development-channel
            # dialog; only once the code-owned gate confirmed it does
            # Claude Code host the sidecar (peer 4001) as its own direct
            # child, which then registers. Yield so the concurrently
            # running trust-confirm watcher makes progress, exactly as a
            # real one-second sleep would let it. Each call is one
            # second of the restart's reconnect window (the claim
            # heartbeat's renewal-interval sleeps share this hook and are
            # not counted).
            nonlocal scheduled
            if _seconds == 1.0:
                self.restart_sleeps += 1
                if register_at is not None and not scheduled:
                    # The exact replacement registers ``register_at``
                    # real seconds after the respawn, on its own.
                    scheduled = True
                    asyncio.get_running_loop().call_later(
                        register_at, self.register_replacement
                    )
            if real_time_restart:
                await asyncio.sleep(_seconds)
            if register_immediately:
                # An already-trusted launch: no dialog ever, the sidecar
                # registers on the first poll.
                await asyncio.sleep(0)
            elif dialog is None:
                # The relaunched seat never shows the dialog the gate
                # can prove: nothing is confirmed, nothing registers.
                await asyncio.sleep(0)
                return
            else:
                if not self.port.screen:
                    # The relaunched seat is in the process table by the
                    # time its dialog shows.
                    self.table[:] = [
                        replacement
                        if replacement is not None
                        else self.replacement_seat()
                    ]
                    if before_dialog is not None:
                        before_dialog()
                    self.port.screen = dialog
                await asyncio.sleep(0)
                if not self.port.confirmed:
                    return
            if self.database.scalar(
                "SELECT COUNT(*) FROM channel_registrations WHERE state = 'active'"
            ):
                return
            self.register_replacement(post_respawn_children)

        self.restart_sleeps = 0
        operation = self.operation(
            root_probe=_root_probe,
            sleep=_sleep_and_register,
            children=children,
            evidence_source=evidence_source,
            confirmer=self.confirmer(real_time=True) if real_time_gate else "default",
            clock=time.monotonic if real_time_restart else None,
            **options,
        )
        self.last_operation = operation
        return asyncio.run(operation.run(self.shape.cell, wait_seconds=wait_seconds))

    def config_document(self) -> dict:
        return json.loads(self.config_path.read_text())

    def active_anchor_entry(self) -> str:
        anchor = self.anchors.active_for_cell(self.shape.cell)
        assert anchor is not None
        return anchor.canonical_entry_path

    def restore_events(self) -> list[str]:
        return [
            str(row["event_type"])
            for row in self.database.execute(
                "SELECT event_type FROM events WHERE event_type LIKE "
                "'channel_restore.%' ORDER BY sequence"
            ).fetchall()
        ]


@pytest.fixture(params=[AGENT, PR2], ids=lambda shape: shape.name)
def fx(
    request: pytest.FixtureRequest,
    database: Database,
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> Fixture:
    return Fixture(database, bindings, tmp_path, request.param)


def test_command_argv_shape_and_reason_vocabulary() -> None:
    assert restore_channel_command("demo", AGENT.session) == [
        "hermes-orchestrator",
        "restore-channel",
        "--project",
        "demo",
        "--session",
        AGENT.session,
    ]
    assert all(reason not in REFUSAL_REASONS for reason in OWN_REFUSAL_REASONS[1:])
    for shared in ("children_active", "restart_in_progress", "claim_lost"):
        assert shared in REFUSAL_REASONS


def test_resume_command_loads_exactly_the_canonical_path(tmp_path: Path) -> None:
    canonical = tmp_path / "channels" / f"{AGENT.session}.mcp.json"
    good = (
        f"claude --resume {AGENT.session} --mcp-config {canonical} "
        "--dangerously-load-development-channels server:hermes-control"
    )
    assert resume_command_loads_exactly(good, canonical)
    wrong_path = good.replace(str(canonical), f"/tmp/{AGENT.session}.mcp.json")
    assert not resume_command_loads_exactly(wrong_path, canonical)
    assert not resume_command_loads_exactly(
        good + f" --mcp-config {canonical}", canonical
    )
    assert not resume_command_loads_exactly(
        good.replace(
            " --dangerously-load-development-channels server:hermes-control", ""
        ),
        canonical,
    )
    assert not resume_command_loads_exactly(live_cmux_resume_binding(AGENT), canonical)
    assert not resume_command_loads_exactly("claude 'unterminated", canonical)


@pytest.mark.parametrize(
    "anchor_at_active", [False, True], ids=["old-anchor", "already-rebound"]
)
def test_live_shape_relaunches_once_with_the_regenerated_canonical_config(
    fx: Fixture, anchor_at_active: bool
) -> None:
    """The production-shaped proof, both live shapes: the seat's cmux
    resume binding is the plain agent-hook payload and the canonical
    config on disk is stale (13 against surface 12 / worker 4; 4 against
    surface 3 / worker 3). ONE restore-channel run regenerates the config
    at the exact active surface generation under the restart claim,
    respawns the same surface once with the durable managed-launch
    command, verifies the direct-child sidecar, and touches no
    assignment/claim/lease/child record. The cmux resume text is never
    read: the port forbids every call but respawn_surface."""

    shape = fx.shape
    fx.seed(anchor_at_active=anchor_at_active)
    assert fx.active_anchor_entry() == str(
        fx.entry if anchor_at_active else fx.old_entry
    )
    assert _control_server(fx.config_document())["env"] == {
        "HERMES_CONTROL_GENERATION": str(shape.stale_config_generation)
    }
    before = {
        table: fx.database.scalar(f"SELECT COUNT(*) FROM {table}")
        for table in (
            "lead_assignments",
            "work_claims",
            "worktree_leases",
            "cmux_surface_bindings",
            "worker_bindings",
        )
    }

    report = fx.verified_run(
        children=fx.real_children(),
        evidence_source=production_evidence_source(
            fx.database, root_probe=fx.root_probe, now=lambda: NOW
        ),
    )

    # The respawned command is the durable managed command with its bare
    # ``claude`` normalized to the anchored absolute executable (INFRA-299).
    assert fx.port.respawn_calls == [(REF, fx.normalized_command())]
    assert report.resume_command == fx.normalized_command()
    assert report.restart.verified is True
    assert report.sidecar_unique is True
    # INFRA-300: the one call proved the exact anchored dialog and the
    # code-owned gate auto-confirmed it -- one Enter on the exact bound
    # surface, one durable receipt -- before the reconnect proof closed.
    assert report.trust_confirmed is True
    assert report.trust_receipt_operation_id is not None
    assert report.trust_watch_outcome == "confirmed"
    assert report.trust_confirm_error is None
    assert fx.port.confirmed == [REF]
    # Lifecycle: prompt confirmation and registration completed inside
    # ONE shared window (well under the 8-second reconnect bound; the
    # gate's own 30-second window never ran serially) and the watcher
    # was joined before the report was built.
    assert fx.restart_sleeps <= 3
    assert fx.last_operation.last_trust_watch is not None
    assert fx.last_operation.last_trust_watch.outcome == "confirmed"
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM control_operations "
            "WHERE kind = 'channel.auto_confirmed'"
        )
        == 1
    )
    assert (report.surface_generation, report.worker_generation) == (
        shape.surface_generation,
        shape.worker_generation,
    )
    assert report.config_path == str(fx.config_path)
    document = fx.config_document()
    assert (
        config_matches(
            document,
            state_dir=fx.state_dir,
            project_key=shape.project,
            cell_id=shape.cell,
            session_id=shape.session,
            profile_alias=shape.profile,
            surface_generation=shape.surface_generation,
            canonical_entry_path=str(fx.entry),
            capability_path=fx.capabilities.path_for(shape.session),
        )
        is None
    )
    assert _control_server(document)["env"][
        "HERMES_CONTROL_GENERATION"
    ] == str(shape.surface_generation)
    assert fx.capabilities.path_for(shape.session).is_file()
    binding = fx.bindings.active_lead(shape.cell)
    assert binding is not None
    assert (binding.session_id, binding.generation, binding.ref) == (
        shape.session,
        shape.surface_generation,
        REF,
    )
    after = {
        table: fx.database.scalar(f"SELECT COUNT(*) FROM {table}") for table in before
    }
    assert after == before
    kinds = [
        str(row["event_type"])
        for row in fx.database.execute(
            "SELECT event_type FROM events WHERE event_type LIKE 'channel_restore.%'"
        ).fetchall()
    ]
    # The anchor names the ACTIVE runtime entry: re-captured when it
    # named an older runtime (INFRA-475: advisory, never a refusal),
    # kept when it already described this launch; the regenerated
    # config names exactly that entry.
    assert fx.active_anchor_entry() == str(fx.entry)
    assert _control_server(document)["args"] == [str(fx.entry)]
    assert report.canonical_entry_path == str(fx.entry)
    assert kinds == (
        ["channel_restore.config_regenerated"]
        if anchor_at_active
        else [
            "channel_restore.anchor_recaptured",
            "channel_restore.config_regenerated",
        ]
    )


@pytest.mark.parametrize("same_file", [True, False], ids=["same-file", "other-file"])
def test_a_bare_anchor_spelling_is_kept_only_for_the_same_resolved_executable(
    fx: Fixture, same_file: bool
) -> None:
    """INFRA-579 S4: a migrated anchor template keeps the live bare
    ``claude`` spelling. Restore chooses the anchored spelling through the
    shared managed-executable resolver: a bare anchor resolving (over the
    managed search path) to the same real file the launch runs is kept --
    no mismatch, no re-capture; an anchor naming a different ``claude``
    file is still a mismatch and is re-captured with the launch's own
    absolute executable."""

    if same_file:
        anchored_binary = "claude"
    else:
        other = fx.home / "other" / "bin" / "claude"
        other.parent.mkdir(parents=True)
        other.write_text("#!/bin/sh\nexit 0\n")
        other.chmod(0o755)
        anchored_binary = str(other)
    fx.seed(
        anchor_at_active=True,
        anchor_template=(anchored_binary, *fx.anchored_argv()[1:]),
    )

    report = fx.verified_run(
        children=fx.real_children(),
        evidence_source=production_evidence_source(
            fx.database, root_probe=fx.root_probe, now=lambda: NOW
        ),
    )

    kinds = [
        str(row["event_type"])
        for row in fx.database.execute(
            "SELECT event_type FROM events WHERE event_type LIKE 'channel_restore.%'"
        ).fetchall()
    ]
    respawned = shlex.split(report.resume_command)
    if same_file:
        assert kinds == ["channel_restore.config_regenerated"]
        assert respawned[3] == "claude"
    else:
        assert kinds == [
            "channel_restore.anchor_recaptured",
            "channel_restore.config_regenerated",
        ]
        assert respawned[3] == str(fx.anchored_claude)
        assert report.resume_command == fx.normalized_command()


def test_the_respawned_command_loads_the_regenerated_config_s_sole_server(
    fx: Fixture,
) -> None:
    """INFRA-394 (Reviewer correction, packet 1), both live shapes: the
    ONE string Claude Code resolves the development channel by.

    ``--dangerously-load-development-channels server:<name>`` is looked
    up by NAME in the ``mcpServers`` map of the ``--mcp-config`` the
    same command carries. Every durable managed launch on this host was
    composed before the rename and says ``server:hermes-control``,
    while ``ChannelLauncher.generate`` now writes exactly one server
    keyed ``harness-control`` -- so the restore has to bring the two
    onto one spelling or the relaunched seat comes up with no control
    channel at all and nothing refuses.

    Both sides of that pair accept either spelling on their own
    (``resume_command_loads_exactly``, ``config_matches``), so neither
    of those validators can see this: the assertion here is the literal
    string equality between the regenerated config's sole key and the
    name the respawned command loads, read out of the exact arguments
    the respawn was called with."""

    fx.seed(anchor_at_active=True)
    stored = str(
        fx.database.execute(
            "SELECT command FROM managed_launches ORDER BY rowid DESC LIMIT 1"
        ).fetchone()["command"]
    )
    # The live precondition this packet is about.
    assert "--dangerously-load-development-channels server:hermes-control" in stored
    assert list(fx.config_document()["mcpServers"]) == ["hermes-control"]

    report = fx.verified_run()

    assert report.restart.verified is True
    [(ref, command)] = fx.port.respawn_calls
    assert ref == REF
    tokens = shlex.split(command)
    loaded_entry = tokens[
        tokens.index("--dangerously-load-development-channels") + 1
    ]
    loaded_config = Path(tokens[tokens.index("--mcp-config") + 1])
    # The respawned command loads the config this run regenerated ...
    assert loaded_config == fx.config_path
    document = json.loads(loaded_config.read_text())
    # ... and the SOLE server that config declares is exactly the name
    # that command asked Claude Code to load.
    assert loaded_entry.startswith("server:")
    assert list(document["mcpServers"]) == [loaded_entry.split(":", 1)[1]]
    # Spelled out, so a future rename that moves only one side fails
    # here rather than in production.
    assert loaded_entry == "server:harness-control"
    assert list(document["mcpServers"]) == ["harness-control"]
    assert report.resume_command == command


def test_a_regenerated_config_whose_key_the_command_does_not_load_never_respawns(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pair is proved under the claim, immediately before the
    respawn. A config whose sole server key is not the name the durable
    command loads -- valid on its own to ``config_matches``, which
    accepts either spelling -- refuses with nothing terminated, instead
    of relaunching a seat that would silently have no control channel."""

    fx.seed(anchor_at_active=True)
    real_generate = fx.launcher.generate

    def generate_under_the_other_spelling(**kwargs):  # type: ignore[no-untyped-def]
        path = real_generate(**kwargs)
        document = json.loads(path.read_text())
        [key] = list(document["mcpServers"])
        document["mcpServers"] = {"hermes-control": document["mcpServers"][key]}
        path.write_text(json.dumps(document, indent=2, sort_keys=True))
        return path

    monkeypatch.setattr(fx.launcher, "generate", generate_under_the_other_spelling)

    error = fx.refusal()

    assert error.reason == "regeneration_failed"
    assert "runtime-activate" in (error.clear or "")
    assert fx.port.respawn_calls == []
    assert fx.restore_events() == ["channel_restore.refused"]


def test_refuses_respawn_while_system_wound_down(fx: Fixture) -> None:
    """INFRA-330: ``RestoreChannel`` inherits ``lead_restart``'s gate
    verbatim -- it shares the exact respawn call -- so the restore
    refuses, zero-write on the launch side, while the durable system
    operating state is not "on", and the same restore proceeds once the
    operator explicitly resumes -- exactly the live-shape happy path."""

    fx.seed(anchor_at_active=True)
    events = EventStore(fx.database)
    request_wind_down(fx.database, events=events, actor="operator", reason="test off")

    error = fx.refusal()
    assert error.reason == "system_held"
    assert "winding_down" in error.detail
    assert fx.port.respawn_calls == []

    request_resume(fx.database, events=events, actor="operator", reason="test on")
    complete_resume(fx.database, events=events)

    report = fx.verified_run(
        children=fx.real_children(),
        evidence_source=production_evidence_source(
            fx.database, root_probe=fx.root_probe, now=lambda: NOW
        ),
    )
    assert report.restart.verified is True
    assert fx.port.respawn_calls == [(REF, fx.normalized_command())]


def test_a_second_or_foreign_child_makes_the_restore_fail_closed(fx: Fixture) -> None:
    fx.seed()
    report = fx.verified_run(
        post_respawn_children=(
            ProcessCandidate(pid=4001, ppid=9001, argv=fx.sidecar_argv()),
            ProcessCandidate(pid=4002, ppid=9001, argv=fx.sidecar_argv()),
        )
    )
    assert report.restart.verified is True
    assert report.sidecar_unique is False


def test_a_regeneration_that_does_not_reprove_never_respawns(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path, monkeypatch
) -> None:
    """Same filename, wrong content: the generator (or anything racing it)
    left a file that is not the canonical config for this exact identity.
    The re-proof after regeneration fails, no command is returned, the
    restart machinery refuses with nothing terminated, and the failure
    is journaled."""

    fx = Fixture(database, bindings, tmp_path, AGENT)
    fx.seed()
    real_generate = fx.launcher.generate

    def generate_for_the_wrong_session(**kwargs):  # type: ignore[no-untyped-def]
        path = real_generate(**kwargs)
        document = json.loads(path.read_text())
        _control_server(document)["env"]["HERMES_CONTROL_SESSION"] = (
            PR2.session
        )
        path.write_text(json.dumps(document))
        return path

    monkeypatch.setattr(fx.launcher, "generate", generate_for_the_wrong_session)
    error = fx.refusal()
    assert error.reason == "regeneration_failed"
    # The anchor was re-captured for the active runtime (it named the
    # old one) before the regenerated file failed its re-proof; nothing
    # respawned, and the refusal is journaled under its own name.
    assert fx.restore_events() == [
        "channel_restore.anchor_recaptured",
        "channel_restore.refused",
    ]
    # A missing node binary is the same shape: nothing terminated.
    fx.node.unlink()
    monkeypatch.setattr(fx.launcher, "generate", real_generate)
    assert fx.refusal().reason == "regeneration_failed"


def test_a_dialog_that_never_appears_presses_nothing_and_stays_unverified(
    fx: Fixture,
) -> None:
    fx.seed()
    report = fx.verified_run(dialog=None)
    assert report.trust_confirmed is None
    assert fx.port.confirmed == []
    # Nothing registered because nothing confirmed: the restart reports
    # unverified and the CLI fails closed.
    assert report.restart.verified is False
    # One shared deadline: the restart's 8-second window elapsed exactly
    # once; the watcher shares that deadline, so it either ran out at
    # the same moment (absent) or was cancelled and joined then -- never
    # a second serial window.
    assert fx.restart_sleeps == 8
    assert report.trust_watch_outcome in {"absent", "cancelled"}
    assert report.trust_confirm_error is None


@pytest.mark.parametrize(
    "dialog",
    [
        DIALOG_TEXT.replace("server:hermes-control", "server:other-channel"),
        DIALOG_TEXT.replace(
            "I am using this for local development", "Trust everything"
        ),
    ],
    ids=["foreign-channel", "foreign-prompt"],
)
def test_a_foreign_or_ambiguous_dialog_is_never_confirmed(
    fx: Fixture, dialog: str
) -> None:
    fx.seed()
    report = fx.verified_run(dialog=dialog)
    assert fx.port.confirmed == []
    assert report.trust_confirmed is not True
    assert report.restart.verified is False
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM control_operations "
            "WHERE kind = 'channel.auto_confirmed'"
        )
        == 0
    )


def test_an_already_trusted_launch_registers_without_waiting_out_the_gate(
    fx: Fixture,
) -> None:
    """INFRA-300 lifecycle (1): a launch that shows no dialog and
    registers immediately completes promptly -- the restart verifies on
    its first poll and the unnecessary watcher (30-second window) is
    cancelled and joined at once, never awaited to its own timeout."""

    fx.seed()
    report = fx.verified_run(register_immediately=True)
    assert report.restart.verified is True
    assert fx.port.confirmed == []
    assert fx.restart_sleeps == 1
    assert report.trust_watch_outcome in {"cancelled", "absent"}
    assert report.trust_confirmed is None
    assert report.trust_confirm_error is None
    assert fx.last_operation.last_trust_watch is not None
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM control_operations WHERE kind LIKE 'channel.%'"
        )
        == 0
    )


def test_a_restart_exception_after_the_respawn_joins_the_watcher(
    fx: Fixture,
) -> None:
    """INFRA-300 lifecycle (2): when the restart raises AFTER the respawn
    (here its clock fails on the post-respawn stamp) the exception
    propagates, but the just-started watcher is cancelled and joined on
    the way out: no key pressed, no live task, no registration, no trust
    receipt, and the restart claim released."""

    fx.seed()

    def _now() -> datetime:
        if fx.port.respawn_calls:
            raise RuntimeError("clock lost after respawn")
        return NOW

    async def _sleep(_seconds: float) -> None:
        await asyncio.sleep(0)

    children = FakeChildren()
    operation = fx.operation(now=_now, sleep=_sleep, children=children)
    with pytest.raises(RuntimeError, match="clock lost after respawn"):
        asyncio.run(operation.run(fx.shape.cell, wait_seconds=8))
    assert len(fx.port.respawn_calls) == 1
    assert operation.last_trust_watch is not None
    assert operation.last_trust_watch.outcome == "cancelled"
    assert fx.port.confirmed == []
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM channel_registrations WHERE state = 'active'"
        )
        == 0
    )
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM control_operations WHERE kind LIKE 'channel.%'"
        )
        == 0
    )
    assert [outcome for _session, _token, outcome in children.released] == ["failed"]


def test_a_failing_watcher_is_reported_explicitly_and_fails_closed(
    fx: Fixture,
) -> None:
    """INFRA-300 lifecycle (4): a watcher exception is never a silent
    ``None`` hidden behind the reconnect timeout -- the report names the
    failure and journals it, and the restore stays unverified."""

    fx.seed()
    fx.port.screen_error = RuntimeError("surface reader exploded")
    report = fx.verified_run(dialog=None)
    assert report.restart.verified is False
    assert report.trust_watch_outcome == "failed"
    assert report.trust_confirm_error == "RuntimeError: surface reader exploded"
    assert report.trust_confirmed is None
    assert fx.port.confirmed == []
    assert "channel_restore.trust_confirm_failed" in fx.restore_events()
    payload = report.as_payload()
    assert payload["trust_watch_outcome"] == "failed"
    assert payload["trust_confirm_error"] == "RuntimeError: surface reader exploded"
    # The failure ended the watcher long before the window; the restart
    # still ran its own bounded window exactly once.
    assert fx.restart_sleeps == 8


def test_a_refusal_under_the_claim_never_starts_a_watcher(fx: Fixture) -> None:
    """INFRA-300 lifecycle (5): a pre-respawn refusal (here the seat's
    active children forbid a restart) is a terminal path with no watcher
    at all -- settled as ``not_started``, nothing to join."""

    fx.seed()
    operation = fx.operation(children=FakeChildren(active=True))
    with pytest.raises(RestoreChannelRefused) as excinfo:
        asyncio.run(operation.run(fx.shape.cell, wait_seconds=8))
    assert excinfo.value.reason == "children_active"
    assert fx.port.respawn_calls == []
    assert operation.last_trust_watch is not None
    assert operation.last_trust_watch.outcome == "not_started"


# -- Sol correction 01676fe1 -------------------------------------------------


def test_a_slow_final_read_never_confirms_after_the_shared_deadline(
    fx: Fixture,
) -> None:
    """Packet 1: the REAL gate on the real clock, a one-second restore
    deadline, and a final live read that takes 1.5 seconds. The read is
    bounded by the deadline's remaining budget: no Enter after expiry,
    an explicit ``expired`` result, the restore unverified, and the whole
    restore ends at the deadline -- never stretched to the read's length
    nor into a second window."""

    fx.seed()
    fx.port.final_read_delay = 1.5
    started = time.monotonic()
    report = fx.verified_run(wait_seconds=1, real_time_gate=True)
    elapsed = time.monotonic() - started
    assert fx.port.confirmed == []
    assert report.restart.verified is False
    assert report.trust_watch_outcome == "expired"
    assert report.trust_confirm_error is not None
    assert "deadline" in report.trust_confirm_error
    assert report.trust_confirmed is None
    assert 0.8 <= elapsed < 1.45, elapsed
    assert fx.port.read_calls == 2
    assert "channel_restore.trust_watch_refused" in fx.restore_events()
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM control_operations "
            "WHERE kind = 'channel.auto_confirmed'"
        )
        == 0
    )
    assert fx.last_operation.last_trust_watch is not None
    assert fx.last_operation.last_trust_watch.outcome == "expired"


def test_a_slow_press_is_bounded_by_the_shared_deadline_and_left_ambiguous(
    fx: Fixture,
) -> None:
    """Packet 1: the one Enter is itself bounded by the remaining budget.
    A press that outlives the deadline is cut off there and, exactly as
    before, recorded as the gate's explicit ambiguous outcome -- never a
    success and never a second window."""

    fx.seed()
    fx.port.press_delay = 1.5
    started = time.monotonic()
    report = fx.verified_run(wait_seconds=1, real_time_gate=True)
    elapsed = time.monotonic() - started
    assert report.restart.verified is False
    assert report.trust_watch_outcome == "refused"
    assert report.trust_confirmed is False
    assert report.trust_first_failure == "confirm_outcome_ambiguous"
    assert 0.8 <= elapsed < 1.45, elapsed
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM control_operations "
            "WHERE kind = 'channel.confirm_ambiguous'"
        )
        == 1
    )


@dataclass
class TrackedProcess(FakeProcess):
    """The cmux CLI child the watcher's read owns: hangs until killed,
    and records that it was reaped."""

    waited: bool = False

    async def wait(self) -> int:
        self.waited = True
        return self.returncode


def _adapter_backed_restore(
    fx: Fixture, scenario: str, *, wait_seconds: int = 3
) -> tuple[RestoreChannel, TrackedProcess, FakeFactory]:
    """The production ``CmuxCliAdapter`` (its real ``_spawn``) serves
    every screen read over a controlled child that never answers, so a
    watcher read is genuinely in flight when the restore ends."""

    process = TrackedProcess(hang=True)
    factory = FakeFactory(results=[process])
    real_adapter = CmuxCliAdapter(
        ("/apps/cmux",), process_factory=factory, timeout_seconds=3600
    )

    async def _read(ref: CmuxSurfaceRef, lines: int) -> str:
        return await real_adapter.read_screen(ref, lines=lines)

    fx.port.read_delegate = _read

    polls = 0

    def _root_probe(session_id: str) -> object | None:
        if not fx.port.respawn_calls:
            return fx.root_probe(session_id)
        if scenario == "restart_exception" and polls:
            # The first post-respawn poll, with the watcher's read in
            # flight: the restart raises from its verification loop.
            raise RuntimeError("probe lost after respawn")
        return root(9001)

    async def _sleep(seconds: float) -> None:
        nonlocal polls
        await asyncio.sleep(0)
        if seconds != 1.0:
            return
        polls += 1
        # The watcher is now inside the adapter's read, its child alive.
        assert factory.calls and not process.killed
        if polls == 1 and scenario == "immediate_registration":
            fx.register_replacement()
        elif polls == 1 and scenario == "outer_cancellation":
            current = asyncio.current_task()
            assert current is not None
            current.cancel()
            await asyncio.sleep(0)

    operation = fx.operation(root_probe=_root_probe, sleep=_sleep)
    return operation, process, factory


@pytest.mark.parametrize(
    "scenario",
    [
        "immediate_registration",
        "deadline_expiry",
        "restart_exception",
        "outer_cancellation",
    ],
)
def test_settling_the_watcher_reaps_its_in_flight_cmux_child(
    fx: Fixture, scenario: str
) -> None:
    """Packet 2: whichever way the restore ends while the watcher's read
    is in flight -- early verified registration, the shared deadline
    expiring, a restart exception after the respawn, or the restore
    itself being cancelled -- the production adapter kills and reaps the
    child it owns before the cancellation propagates, so no process, no
    task, and no later prompt action survives the settled watcher."""

    fx.seed()
    operation, process, factory = _adapter_backed_restore(fx, scenario)
    run = operation.run(fx.shape.cell, wait_seconds=3)
    if scenario == "restart_exception":
        with pytest.raises(RuntimeError, match="probe lost after respawn"):
            asyncio.run(run)
    elif scenario == "outer_cancellation":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(run)
    else:
        report = asyncio.run(run)
        assert report.restart.verified is (scenario == "immediate_registration")
        assert report.trust_watch_outcome == "cancelled"
    assert len(factory.calls) == 1
    assert process.killed is True
    assert process.waited is True
    assert fx.port.confirmed == []
    assert operation.last_trust_watch is not None
    assert operation.last_trust_watch.outcome == "cancelled"
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM control_operations WHERE kind LIKE 'channel.%'"
        )
        == 0
    )


def test_a_replacement_seated_during_the_respawn_is_never_confirmed(
    fx: Fixture,
) -> None:
    """Packet 3: the active lead binding is replaced (a valid different
    session, surface, and generation) while the respawn is awaited, and
    the genuine anchored dialog then shows. The watcher is bound to the
    identity this restore measured and claimed: it never starts, nothing
    is confirmed or rebound for the replacement, and the restore reports
    an explicit identity drift for the original session."""

    fx.seed(anchor_at_active=True)
    before = fx.identity_snapshot()
    fx.port.on_respawn = lambda: fx.replace_active_lead()
    report = fx.verified_run()
    assert fx.port.confirmed == []
    assert report.restart.verified is False
    assert report.trust_watch_outcome == "identity_drift"
    assert report.trust_confirm_error == "session_id changed while the restore ran"
    assert report.trust_confirmed is None
    assert report.restart.session_id == fx.shape.session
    assert "channel_restore.trust_watch_refused" in fx.restore_events()
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM control_operations WHERE kind LIKE 'channel.%'"
        )
        == 0
    )
    after = fx.identity_snapshot()
    assert after == before
    assert fx.active_anchor_entry() == str(fx.entry)


def test_identity_drift_at_the_final_boundary_sends_no_key(fx: Fixture) -> None:
    """Packet 3: the watcher started for the exact frozen seat (the
    pre-start identity check passed at the respawn); the active binding
    was then replaced before the genuine dialog showed. The gate proves
    the dialog and claims, but the frozen-identity guard at its final
    boundary refuses before the live re-read: no Enter, no rebind, the
    original anchor and every unrelated row preserved, and an explicit
    drift result."""

    fx.seed(anchor_at_active=True)
    before = fx.identity_snapshot()
    report = fx.verified_run(before_dialog=lambda: fx.replace_active_lead())
    assert fx.port.confirmed == []
    assert fx.port.read_calls == 1
    assert report.restart.verified is False
    assert report.trust_watch_outcome == "identity_drift"
    assert report.trust_confirm_error == "session_id changed while the restore ran"
    assert "channel_restore.trust_watch_refused" in fx.restore_events()
    kinds = [
        str(row["kind"])
        for row in fx.database.execute(
            "SELECT kind FROM control_operations WHERE kind LIKE 'channel.%' "
            "ORDER BY rowid"
        ).fetchall()
    ]
    assert "channel.confirm_claimed" in kinds
    assert "channel.auto_confirmed" not in kinds
    assert "channel.confirm_ambiguous" not in kinds
    assert "channel.rebind_refused" not in kinds
    assert fx.identity_snapshot() == before


def test_drift_between_the_final_read_and_the_press_sends_no_key(
    fx: Fixture,
) -> None:
    """The frozen-identity guard runs immediately before the Enter too:
    a guard that holds before and after the final read but fails at the
    press boundary sends no key. The gate records its fail-closed
    ambiguous keypress state (the claim stays) and the caller learns the
    explicit cause."""

    fx.seed(anchor_at_active=True)
    binding = fx.bindings.active_lead(fx.shape.cell)
    assert binding is not None
    fx.port.screen = DIALOG_TEXT
    calls = 0

    def _guard() -> None:
        nonlocal calls
        calls += 1
        if calls >= 3:
            raise RuntimeError("session_id changed while the restore ran")

    with pytest.raises(TrustWatchRefused, match="session_id changed"):
        asyncio.run(
            fx.confirmer().confirm_seat(
                binding, wait_seconds=8, allow_rebind=False, effect_guard=_guard
            )
        )
    assert calls == 3
    assert fx.port.confirmed == []
    assert fx.port.read_calls == 2
    kinds = [
        str(row["kind"])
        for row in fx.database.execute(
            "SELECT kind FROM control_operations WHERE kind LIKE 'channel.%' "
            "ORDER BY rowid"
        ).fetchall()
    ]
    assert "channel.confirm_claimed" in kinds
    assert "channel.confirm_ambiguous" in kinds
    assert "channel.auto_confirmed" not in kinds


# -- Sol correction ff1fe964 -------------------------------------------------


def test_gate_time_consumes_the_single_restart_deadline(fx: Fixture) -> None:
    """Packet 1: the REAL gate and REAL restart sleeps on the real clock,
    a three-second budget, and a final live read that would take ten
    seconds. The read is cut at the remaining budget and the restart's
    reconnect wait -- an elapsed deadline, not a count of polls -- ends
    at that same moment: the whole post-respawn wait finishes near the
    one deadline, never gate budget plus the remaining polls, with zero
    late Enter and every owned resource settled."""

    fx.seed()
    fx.port.final_read_delay = 10.0
    started = time.monotonic()
    report = fx.verified_run(
        wait_seconds=3, real_time_gate=True, real_time_restart=True
    )
    elapsed = time.monotonic() - started
    assert fx.port.confirmed == []
    assert report.restart.verified is False
    assert report.trust_watch_outcome == "expired"
    assert 2.7 <= elapsed < 4.6, elapsed
    assert fx.restart_sleeps <= 2
    assert fx.last_operation.last_trust_watch is not None
    assert fx.last_operation.last_trust_watch.outcome == "expired"


def test_a_seat_process_that_appears_after_the_respawn_still_confirms(
    fx: Fixture,
) -> None:
    """Packet 2, both shapes: the process is absent on the very first
    post-respawn look and present before the genuine dialog. The one
    call waits for it within the shared budget, confirms once, registers,
    and verifies -- every durable identity preserved."""

    fx.seed(anchor_at_active=True)
    before = fx.identity_snapshot()
    report = fx.verified_run(late_process=True)
    assert report.restart.verified is True
    assert report.trust_confirmed is True
    assert report.trust_watch_outcome == "confirmed"
    assert fx.port.confirmed == [REF]
    assert fx.restart_sleeps <= 4
    after = fx.identity_snapshot()
    assert {k: v for k, v in after.items() if k != "channel_registrations"} == {
        k: v for k, v in before.items() if k != "channel_registrations"
    }


# -- Sol correction f31336c4 -------------------------------------------------


@pytest.mark.parametrize(
    ("wait_seconds", "register_at"),
    [(1, 0.1), (3, 2.1)],
    ids=["one-second-window", "final-interval-of-three"],
)
def test_a_registration_inside_the_window_is_verified_before_the_deadline_ends(
    fx: Fixture, wait_seconds: int, register_at: float
) -> None:
    """Real monotonic time and real sleeps: an already-trusted launch
    whose exact replacement registers shortly after the respawn verifies
    inside a one-second window, and one that registers during the LAST
    interval of a three-second window verifies too -- the deadline is
    checked before each interval, never after it, so the final
    inspection always happens and no second window is ever spent."""

    fx.seed(anchor_at_active=True)
    started = time.monotonic()
    report = fx.verified_run(
        dialog=None,
        wait_seconds=wait_seconds,
        real_time_gate=True,
        real_time_restart=True,
        register_at=register_at,
    )
    elapsed = time.monotonic() - started
    assert report.restart.verified is True
    assert report.restart.verified_registration_id == "reg-new"
    assert report.restart.verified_seat_pid == 9001
    assert fx.port.confirmed == []
    assert report.trust_watch_outcome in {"absent", "cancelled"}
    assert elapsed < wait_seconds + 1.5, elapsed
    assert fx.restart_sleeps <= wait_seconds


def test_restore_succeeds_only_the_process_the_respawned_surface_owns(
    fx: Fixture,
) -> None:
    """C10 round 3, the other half: the sole matching root is the
    intended replacement by every prior test, but cmux reports the
    respawned surface running a DIFFERENT process. Positive attribution
    to the exact respawn is what succeeds the authority, so nothing is
    confirmed and no second authority row is written."""

    fx.seed(anchor_at_active=True)
    fx.port.surface_pids = [9003]

    report = fx.verified_run()

    assert fx.port.confirmed == []
    assert report.restart.verified is False


def test_a_slow_surface_attribution_never_outlives_the_shared_deadline(
    fx: Fixture,
) -> None:
    """C10 round 4: the REAL gate on the real clock, a one-second restore
    deadline, and a surface-attribution read that takes 1.7 seconds. The
    read runs under the deadline's remaining budget: the restore ends at
    the deadline -- never stretched to the lookup's length nor into a
    separate window -- unverified, with no confirmation, no succeeded
    authority, and the lookup reaped rather than completed."""

    fx.seed(anchor_at_active=True)
    fx.port.attribution_delay = 1.7
    started = time.monotonic()
    report = fx.verified_run(wait_seconds=1, real_time_gate=True)
    elapsed = time.monotonic() - started
    assert fx.port.confirmed == []
    assert report.restart.verified is False
    assert report.trust_watch_outcome != "confirmed"
    assert report.trust_confirmed is not True
    assert elapsed < 1.45, elapsed
    assert fx.port.attribution_completed == 0
    assert fx.port.attribution_cancelled >= 1


def test_guard_time_reduces_surface_attribution_budget(fx, monkeypatch) -> None:
    """The final attribution may use only time left AFTER identity proof."""
    fx.seed(anchor_at_active=True)
    original = RestoreChannel._require_frozen_identity

    def slow_guard(operation):
        original(operation)
        time.sleep(0.6)
        fx.port.attribution_delay = 1.7

    monkeypatch.setattr(RestoreChannel, "_require_frozen_identity", slow_guard)
    started = time.monotonic()
    report = fx.verified_run(wait_seconds=1, real_time_gate=True)
    assert time.monotonic() - started < 1.45
    assert not fx.port.confirmed
    assert not report.restart.verified
    assert fx.port.attribution_cancelled >= 1


def test_early_registration_during_surface_attribution_settles_promptly(
    fx: Fixture,
) -> None:
    """C10 round 4: the exact replacement registers on its own while the
    gate is still awaiting a slow attribution read. The restart settles
    on that registration and cancels the watcher; the cancellation lands
    in the attribution and reaps it, so the restore returns well before
    the lookup would have finished and never waits out any separate
    attribution window."""

    fx.seed(anchor_at_active=True)
    fx.port.attribution_delay = 3.0
    # The dialog is on screen the moment the watcher starts, so the
    # attribution read is in flight when the registration lands.
    fx.port.screen = DIALOG_TEXT
    started = time.monotonic()
    report = fx.verified_run(
        wait_seconds=4,
        real_time_gate=True,
        real_time_restart=True,
        register_at=0.2,
    )
    elapsed = time.monotonic() - started
    assert fx.port.confirmed == []
    assert elapsed < 2.6, elapsed
    assert fx.port.attribution_completed == 0
    assert fx.port.attribution_cancelled >= 1
    assert report.trust_watch_outcome == "cancelled"


def _route_wrapper(fx: Fixture) -> tuple[Path, Path]:
    # The recorded launch's own process is gone (the seat now running is
    # a later resume of the same session), and the seat's issue worktree
    # is a Fable lease -- the shape rehome-lead is for.
    fx.seed(
        anchor_at_active=True,
        launch_pid=63054,
        launch_create_time=BEFORE_BOOT.timestamp(),
    )
    fx.replace_process_lease_with_fable_worktree("/different/issue/worktree")
    repo = fx.state_dir.parent / "config-repo"
    config = repo / "config"
    config.mkdir(parents=True)
    (config / "profiles.yaml").write_text(
        "profiles:\n"
        + "".join(
            f"  - alias: max-{suffix}\n    config_dir: {repo / suffix}\n"
            for suffix in "abcd"
        )
    )
    providers = config / "providers.yaml"
    providers.write_text(
        f"default_max_alias: {fx.shape.profile}\n"
        f"claude_executable: {fx.anchored_claude}\n"
    )
    wrapper = fx.state_dir / "bin" / "hermes-orchestrator"
    wrapper.parent.mkdir()
    wrapper.write_text("#!/bin/sh\nexit 0\n")
    wrapper.chmod(0o755)
    tokens = shlex.split(fx.managed_command())
    command = shlex.join(
        [
            *tokens[:3],
            str(wrapper),
            "--repo-root",
            str(repo),
            "--state-dir",
            str(fx.state_dir),
            "claude-launch",
            "--route",
            fx.shape.profile,
            "--",
            *tokens[4:],
        ]
    )
    with fx.database.transaction() as connection:
        connection.execute("UPDATE managed_launches SET command = ?", (command,))
    return wrapper, providers


def test_same_boot_restore_preserves_profile_route_wrapper(fx: Fixture) -> None:
    wrapper, _ = _route_wrapper(fx)
    report = fx.verified_run()
    assert report.restart.verified and report.sidecar_unique
    command = fx.port.respawn_calls[0][1]
    assert str(wrapper) in command
    assert f"claude-launch --route {fx.shape.profile} -- --resume" in command


@pytest.mark.parametrize(
    "drift", ["route", "state", "missing_wrapper", "executable", "malformed_yaml"]
)
def test_restore_refuses_unproven_route_wrapper(fx: Fixture, drift: str) -> None:
    wrapper, providers = _route_wrapper(fx)
    if drift == "missing_wrapper":
        wrapper.unlink()
    elif drift == "malformed_yaml":
        # Critique minor: a YAMLError is a named refusal, not a crash.
        providers.write_text("default_max_alias: [unclosed\n")
    elif drift == "executable":
        providers.write_text(
            f"default_max_alias: {fx.shape.profile}\n"
            "claude_executable: /foreign/claude\n"
        )
    else:
        with fx.database.transaction() as connection:
            command = connection.execute(
                "SELECT command FROM managed_launches"
            ).fetchone()[0]
            if drift == "route":
                command = command.replace(
                    f"--route {fx.shape.profile}", "--route max-a"
                )
            else:
                command = command.replace(str(fx.state_dir), "/foreign/state")
            connection.execute("UPDATE managed_launches SET command = ?", (command,))
    error = fx.refusal()
    assert error.reason == (
        "executable_missing"
        if drift in {"missing_wrapper", "executable", "malformed_yaml"}
        else "managed_launch_command_invalid"
    )
    assert error.clear
    if drift == "malformed_yaml":
        # The clear names the exact file the route wrapper loads.
        assert error.clear.startswith("fix ")
        assert "/config/providers.yaml, then" in error.clear
    if drift == "executable":
        assert "claude_executable" in error.clear


_STALE_GRANT = "01234567-89ab-7cde-8f01-23456789abcd"
_CURRENT_GRANT = "fedcba98-7654-7321-8fed-cba987654321"


def _credential_wrapper(fx: Fixture, *, cell: str | None = None) -> str:
    """INFRA-587: the recorded launch starts with the closed
    seat-credential wrapper (a granted seat)."""

    from hermes_orchestrator.cmux import seat_credential_prefix

    fx.seed(anchor_at_active=True)
    tokens = shlex.split(fx.managed_command())
    wrapper = seat_credential_prefix(
        repo_root=fx.state_dir.parent / "config-repo",
        state_dir=fx.state_dir,
        cell_id=cell or fx.shape.cell,
        grant_id=_STALE_GRANT,
        launch_id="none",
    )
    command = shlex.join([*tokens[:3], *wrapper, *tokens[3:]])
    with fx.database.transaction() as connection:
        connection.execute("UPDATE managed_launches SET command = ?", (command,))
    return shlex.join(wrapper)


def test_same_boot_restore_preserves_the_seat_credential_wrapper(
    fx: Fixture,
) -> None:
    wrapper = _credential_wrapper(fx)
    report = fx.verified_run()
    assert report.restart.verified and report.sidecar_unique
    command = fx.port.respawn_calls[0][1]
    # Kept verbatim right after the managed env prefix, before the
    # (anchored) claude launch.
    tokens = shlex.split(command)
    wrapped = shlex.split(wrapper)
    assert tokens[3 : 3 + len(wrapped)] == wrapped
    rest = tokens[3 + len(wrapped) :]
    assert Path(rest[0]).name == "claude"
    assert rest[1:3] == ["--resume", fx.shape.session]
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in command


def test_restore_refuses_a_credential_wrapper_naming_another_cell(
    fx: Fixture,
) -> None:
    _credential_wrapper(fx, cell="cell-foreign")
    error = fx.refusal()
    assert error.reason == "managed_launch_command_invalid"


def test_restore_of_a_granted_cell_gains_its_wrapper(fx: Fixture) -> None:
    """INFRA-587: the recorded launch predates the grant, so it has no
    wrapper; the restore composes one in, never drifting the seat onto
    its stored login."""

    from hermes_orchestrator.cmux import seat_credential_prefix

    fx.seed(anchor_at_active=True)
    wrapper = seat_credential_prefix(
        repo_root=fx.state_dir.parent / "config-repo",
        state_dir=fx.state_dir,
        cell_id=fx.shape.cell,
        grant_id=_CURRENT_GRANT,
        launch_id="none",
    )
    report = fx.verified_run(
        seat_credential_prefix=lambda cell: wrapper if cell == fx.shape.cell else None
    )
    assert report.restart.verified
    tokens = shlex.split(fx.port.respawn_calls[0][1])
    assert tokens[3 : 3 + len(wrapper)] == list(wrapper)
    rest = tokens[3 + len(wrapper) :]
    assert Path(rest[0]).name == "claude"
    assert rest[1:3] == ["--resume", fx.shape.session]


def test_restore_recomposes_a_stored_wrapper_for_the_current_grant(
    fx: Fixture,
) -> None:
    """Correction 760829dc packet 11: a stored wrapper naming a
    superseded grant (or the old interpreter) is replaced by the freshly
    composed one, so the restored launch names the CURRENT grant and the
    grant's launch status can become effective."""

    from hermes_orchestrator.cmux import seat_credential_prefix

    stale = _credential_wrapper(fx)
    fresh = seat_credential_prefix(
        repo_root=fx.state_dir.parent / "config-repo",
        state_dir=fx.state_dir,
        cell_id=fx.shape.cell,
        grant_id=_CURRENT_GRANT,
        launch_id="none",
    )
    report = fx.verified_run(
        seat_credential_prefix=lambda cell: fresh if cell == fx.shape.cell else None
    )
    assert report.restart.verified
    command = fx.port.respawn_calls[0][1]
    tokens = shlex.split(command)
    assert tokens[3 : 3 + len(fresh)] == list(fresh)
    assert stale not in command and _STALE_GRANT not in command
    rest = tokens[3 + len(fresh) :]
    assert Path(rest[0]).name == "claude"


def test_restore_refuses_a_grant_it_cannot_read(fx: Fixture) -> None:
    """INFRA-587 re-critique: removed the redundant state-dir/cell
    re-check on a wrapper the resolver ITSELF just composed from this
    same ``state_dir`` and ``cell_id`` (it cannot name another cell in
    production -- ``seat_credential_prefix_for`` closes over both). The
    other, still-real cause of ``grant_pending_relaunch`` here is the
    resolver failing to read the grant at all."""

    fx.seed(anchor_at_active=True)

    def _unreadable(_cell: str) -> tuple[str, ...]:
        raise OSError("state database missing")

    error = fx.refusal(fx.operation(seat_credential_prefix=_unreadable))
    assert error.reason == "grant_pending_relaunch"
    assert "could not be read" in error.detail


# -- INFRA-475: one command restores the channel --------------------------

#: The workspace/surface cmux re-minted when it restored its windows after
#: the 2026-09-22 crash (the live residual binding's pair).
NEW_REF = CmuxSurfaceRef(
    workspace_uuid="E111EAF5-6ED0-41DC-A036-C870ECF1EFA8",
    surface_uuid="D9AC7D53-AD9C-466D-94F2-3B57ADFC585F",
)


def _plain_resume_argv(fx: Fixture) -> tuple[str, ...]:
    """What cmux's crash restore (or a hand ``--resume``) runs: the plain
    wrapper-shim resume with NO ``--mcp-config`` and no channel flag."""

    return (
        str(fx.anchored_claude),
        "--resume",
        fx.shape.session,
        "--permission-mode",
        "bypassPermissions",
    )


def _assert_one_command_restored(fx: Fixture, report: RestoreChannelReport) -> None:
    """The acceptance shape: ONE run, one respawn, the seat's registration
    is active and is the one this relaunch produced, nothing refused."""

    assert report.restart.verified is True
    assert report.sidecar_unique is True
    assert len(fx.port.respawn_calls) == 1
    status = channel_registration_status(
        fx.database, cell_id=fx.shape.cell, session_id=fx.shape.session
    )
    assert status.active
    assert status.registration_id == report.restart.verified_registration_id
    refused = fx.database.scalar(
        "SELECT COUNT(*) FROM events WHERE event_type IN "
        "('channel_restore.refused', 'lead_restart.refused')"
    )
    assert refused == 0


def test_a_closed_registration_with_a_live_seat_restores_with_one_command(
    fx: Fixture,
) -> None:
    """The 2026-09-22 incident: cmux crashed at 14:55Z, the hub closed the
    registration ``disconnected`` AFTER cmux had already resumed the seat
    (no reboot, so the host boot is older than the registration), and
    the runtime activated since then ships a sidecar whose content
    differs from the anchored one. Before INFRA-475 this was
    ``no_reboot_boundary``, then the replacement-ordering proof, then an
    anchor carry-forward refusal reported as ``resume_command_missing``.
    Now ONE run relaunches the live seat and the registration is active."""

    fx.entry.write_text("// sidecar, next runtime\n")
    fx.seed(
        close_reason="disconnected",
        connected_at=NOW - timedelta(hours=3),
        closed_at=NOW - timedelta(minutes=5),
    )

    report = fx.verified_run(
        children=fx.real_children(),
        evidence_source=production_evidence_source(
            fx.database, root_probe=fx.root_probe, now=lambda: NOW
        ),
    )

    _assert_one_command_restored(fx, report)
    assert report.trust_confirmed is True
    assert fx.port.respawn_calls == [(REF, fx.normalized_command())]
    anchor = fx.anchors.active_for_cell(fx.shape.cell)
    assert anchor is not None
    assert anchor.canonical_entry_path == str(fx.entry)
    assert anchor.prompt_pattern == APPROVED_PROMPT_PATTERN
    assert fx.restore_events() == [
        "channel_restore.anchor_recaptured",
        "channel_restore.config_regenerated",
    ]


def test_a_cmux_restore_that_re_minted_the_surface_is_found_by_session(
    fx: Fixture,
) -> None:
    """cmux mints new workspace and surface UUIDs when it restores, so
    ``cmux top --workspace <bound uuid>`` fails (refusal 1 in the
    ticket). The seat is found by session in cmux's process accounting,
    the binding and anchor follow it, and the relaunch, the dialog Enter,
    and the verification all happen in the surface it actually runs in."""

    fx.seed(anchor_at_active=True)
    fx.port.workspaces = {
        NEW_REF.workspace_uuid: {
            "0B1D2C3E-0000-4000-8000-000000000001": [555],
            NEW_REF.surface_uuid: [1001],
        }
    }

    report = fx.verified_run()

    _assert_one_command_restored(fx, report)
    assert fx.port.respawn_calls[0][0] == NEW_REF
    assert fx.port.confirmed == [NEW_REF]
    assert (report.workspace_uuid, report.surface_uuid) == (
        NEW_REF.workspace_uuid,
        NEW_REF.surface_uuid,
    )
    binding = fx.bindings.active_lead(fx.shape.cell)
    assert binding is not None
    assert binding.ref == NEW_REF
    assert (binding.session_id, binding.generation) == (
        fx.shape.session,
        fx.shape.surface_generation,
    )
    anchor = fx.anchors.active_for_cell(fx.shape.cell)
    assert anchor is not None
    assert (anchor.workspace_uuid, anchor.surface_uuid) == (
        NEW_REF.workspace_uuid,
        NEW_REF.surface_uuid,
    )
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'cmux_binding.surface_followed'"
        )
        == 1
    )


def test_a_hand_resume_without_mcp_config_and_unproven_prompt_restores(
    fx: Fixture,
) -> None:
    """A hand ``claude --resume`` without ``--mcp-config``, after a rotation
    whose dialog the operator confirmed by hand so the anchor has no
    ``prompt_pattern`` (refusal 4, ``anchor_identity_mismatch``). The
    anchor is re-captured with the code-owned prompt and the relaunch
    carries the canonical channel."""

    fx.seed(anchor_at_active=True)
    fx.table[:] = [fx.seat_process(argv=_plain_resume_argv(fx))]
    with fx.database.transaction() as connection:
        connection.execute("UPDATE channel_trust_anchors SET prompt_pattern = NULL")

    report = fx.verified_run()

    _assert_one_command_restored(fx, report)
    command = fx.port.respawn_calls[0][1]
    assert f"--mcp-config {fx.config_path}" in command
    assert "--dangerously-load-development-channels server:harness-control" in command
    anchor = fx.anchors.active_for_cell(fx.shape.cell)
    assert anchor is not None and anchor.prompt_pattern == APPROVED_PROMPT_PATTERN
    assert fx.restore_events()[0] == "channel_restore.anchor_recaptured"


@pytest.mark.parametrize(
    "shape",
    [
        "never-registered",
        "closed-with-foreign-reason",
        "sidecar-still-live",
        "no-package-binding",
        "no-trust-anchor",
        "seat-cwd-outside-lead-locations",
        "stall-detector-not-consulted",
        "stored-config-path-elsewhere",
    ],
)
def test_states_the_old_proofs_refused_now_restore(fx: Fixture, shape: str) -> None:
    """Each of these refused before INFRA-475 with no clearing command
    (``no_prior_registration``, ``prior_registration_open``,
    ``sidecar_present``, ``package_authority_missing``,
    ``no_trust_anchor``, ``incumbent_location_unproven``,
    ``seat_is_stalled``, ``managed_launch_command_invalid``). None of
    them made the relaunch unsafe, so each now restores in one run."""

    seed: dict[str, object] = {}
    if shape == "never-registered":
        seed["registration_state"] = None
    elif shape == "closed-with-foreign-reason":
        seed["close_reason"] = "because"
    elif shape == "no-package-binding":
        seed["with_package"] = False
    elif shape == "stored-config-path-elsewhere":
        seed["launch_command"] = fx.managed_command(
            Path(f"/tmp/{fx.shape.session}.mcp.json")
        )
    fx.seed(**seed)  # type: ignore[arg-type]
    evidence_source = None
    if shape == "sidecar-still-live":
        fx.table.append(ProcessCandidate(pid=1101, ppid=1001, argv=fx.sidecar_argv()))
    elif shape == "no-trust-anchor":
        with fx.database.transaction() as connection:
            connection.execute("UPDATE channel_trust_anchors SET state = 'retired'")
    elif shape == "seat-cwd-outside-lead-locations":
        fx.table[:] = [fx.seat_process(cwd="/tmp/somewhere-else")]
    elif shape == "stall-detector-not-consulted":

        def evidence_source(_binding: object) -> StallEvidence:
            raise AssertionError("restore-channel never consults the stall detector")

    report = fx.verified_run(evidence_source=evidence_source)

    _assert_one_command_restored(fx, report)
    assert f"--mcp-config {fx.config_path}" in fx.port.respawn_calls[0][1]


def test_incumbent_running_from_the_project_root_restores(fx: Fixture) -> None:
    """INFRA-488: the PR2 Builder's incumbent seat runs from the
    project's own main checkout (``fx.shape.cwd``), never from one of
    the cell's per-issue worktrees -- exactly the 2026-09-22 incident
    (pid running ``claude --resume <session>`` with cwd
    ``/Users/josystem/Work/jo-loans-pr2-reboot``, the project root, not
    an issue worktree). Before INFRA-475, restore-channel's incumbent
    proof accepted only a cwd inside ``durable_lead_cwds`` -- built from
    a ``process_leases`` ``claude_lead`` row (dead: nothing has written
    one since the lead role flipped to Claude Code, INFRA-393) or a
    Fable issue-worktree lease -- so the only durable-lead-location
    evidence in the db named OTHER issues' worktrees and never the
    project root, and the incumbent refused
    ``incumbent_location_unproven`` even though ``channel-reconnect``
    proved the exact same pid by its own ``--resume <session>`` process,
    wherever it ran. INFRA-475 deleted the location check from
    restore-channel entirely: through the real production
    ``RestoreChannel`` entry point (:meth:`Fixture.operation`, wired
    exactly like the CLI's ``_restore_channel``), the incumbent is now
    found by session id and cmux's own process accounting, so this
    project-root seat restores in one run."""

    fx.seed()
    # The only durable-lead-location evidence left in the db names
    # another issue's worktree, never the project root the seat
    # actually runs in -- the incident's "not one of this cell/
    # session's durable lead locations [...19 worktrees...]" detail.
    fx.replace_process_lease_with_fable_worktree(
        str(Path(fx.shape.cwd).parent / "jo-loans-issue-1ALL-2953")
    )
    assert fx.table[0].cwd == fx.shape.cwd
    assert fx.table[0].argv == fx.seat_argv()

    report = fx.verified_run()

    _assert_one_command_restored(fx, report)


def test_an_active_channel_is_a_successful_no_op(fx: Fixture) -> None:
    """The goal state is not a refusal: a second run after a successful
    restore (or a run against a seat that is fine) reports the active
    registration, exits successfully, and touches nothing."""

    fx.seed()
    first = fx.verified_run()
    assert first.restart.verified is True
    events = fx.database.scalar("SELECT COUNT(*) FROM events")

    again = asyncio.run(fx.operation().run(fx.shape.cell, wait_seconds=1))

    assert isinstance(again, ChannelAlreadyActive)
    assert again.registration_id == first.restart.verified_registration_id
    assert again.as_payload()["already_active"] is True
    assert len(fx.port.respawn_calls) == 1
    assert fx.database.scalar("SELECT COUNT(*) FROM events") == events


def test_active_children_refuse_with_the_child_list_and_the_clearing_command(
    fx: Fixture,
) -> None:
    fx.seed()
    error = fx.refusal(fx.operation(children=FakeChildren(active=True)))
    assert error.reason == "children_active"
    assert "child-a" in error.detail
    assert error.clear is not None
    assert f"child-stop --session {fx.shape.session} --child" in error.clear
    assert f"restore-channel --project {fx.shape.project}" in error.clear
    [row] = fx.database.execute(
        "SELECT payload_json FROM events WHERE event_type = 'channel_restore.refused'"
    ).fetchall()
    payload = json.loads(row["payload_json"])
    assert (payload["reason"], payload["clear"]) == ("children_active", error.clear)


@pytest.mark.parametrize(
    ("case", "reason", "clears_with"),
    [
        ("binding-lost", "no_active_lead", "rotate-lead --cell"),
        ("seat-gone", "seat_not_alive", "rotate-lead --cell"),
        ("two-copies", "seat_ambiguous", "kill <pid>"),
        ("outside-cmux", "seat_outside_cmux", "kill 1001"),
        ("never-launched-by-harness", "no_managed_launch_command", "rotate-lead"),
        ("launch-without-config", "managed_launch_command_invalid", "rotate-lead"),
        ("claude-not-installed", "executable_missing", "managed PATH"),
        ("wound-down", "system_held", "system-resume"),
        ("concurrent-restore", "restart_in_progress", "restore-channel"),
    ],
)
def test_every_remaining_refusal_names_the_command_that_clears_it(
    fx: Fixture, case: str, reason: str, clears_with: str
) -> None:
    seed: dict[str, object] = {}
    if case == "never-launched-by-harness":
        seed["launch_command"] = None
    elif case == "launch-without-config":
        seed["launch_command"] = fx.managed_command().replace(
            f" --mcp-config {fx.config_path}", ""
        )
    fx.seed(**seed)  # type: ignore[arg-type]
    options: dict[str, object] = {}
    if case == "binding-lost":
        with fx.database.transaction() as connection:
            connection.execute("UPDATE cmux_surface_bindings SET state = 'lost'")
    elif case == "seat-gone":
        fx.table[:] = []
    elif case == "two-copies":
        fx.table.append(fx.seat_process(pid=1002, create_time=SEAT_CREATE_TIME + 5))
    elif case == "outside-cmux":
        fx.port.workspaces = {REF.workspace_uuid: {REF.surface_uuid: [777]}}
    elif case == "claude-not-installed":
        fx.search_path = str(fx.state_dir / "no-claude-here")
    elif case == "wound-down":
        request_wind_down(
            fx.database, events=EventStore(fx.database), actor="operator", reason="t"
        )
    elif case == "concurrent-restore":
        options["children"] = FakeChildren(claim_held=True)

    error = fx.refusal(fx.operation(**options))  # type: ignore[arg-type]

    assert error.reason == reason
    assert error.clear is not None and clears_with in error.clear
    assert f"clear with: {error.clear}" in str(error)
    assert fx.port.respawn_calls == []
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'channel_restore.refused' "
            "AND json_extract(payload_json, '$.reason') = ?",
            (reason,),
        )
        == 1
    )


#: Another seat's cmux workspace and surface (security critique B1).
OTHER_REF = CmuxSurfaceRef(
    workspace_uuid="BBBBBBBB-0000-4000-8000-000000000001",
    surface_uuid="BBBBBBBB-0000-4000-8000-000000000002",
)
OTHER_SESSION = "bbbbbbbb-0000-4000-8000-00000000000b"


def _assert_nothing_moved(fx: Fixture, reason: str) -> None:
    """Zero respawns (``fx.refusal`` asserts it), the lead binding still
    on its own surface, no follow journaled, one refusal journaled."""

    binding = fx.bindings.active_lead(fx.shape.cell)
    assert binding is not None
    assert (binding.workspace_uuid, binding.surface_uuid) == (
        REF.workspace_uuid,
        REF.surface_uuid,
    )
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'cmux_binding.surface_followed'"
        )
        == 0
    )
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM cmux_surface_bindings WHERE state = 'active' "
            "AND lower(surface_uuid) = lower(?)",
            (OTHER_REF.surface_uuid,),
        )
        <= 1
    )
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'channel_restore.refused' "
            "AND json_extract(payload_json, '$.reason') = ?",
            (reason,),
        )
        == 1
    )


def test_a_nested_resume_inside_the_coordinators_surface_never_respawns_it(
    fx: Fixture,
) -> None:
    """Security critique B1, its probe exactly. Seat A's own claude is
    gone (cmux restored a plain shell); a nested ``claude -p --resume
    <A>`` runs under a tool shell in the Coordinator's surface. Before
    the fix, restore-channel for A followed the binding onto the
    Coordinator's surface and respawned it, leaving two active bindings
    on one surface. Now it refuses with nothing respawned or moved."""

    fx.seed(anchor_at_active=True)
    fx.bindings.bind_orchestrator(ref=OTHER_REF)
    fx.port.workspaces = {
        REF.workspace_uuid: {REF.surface_uuid: [500]},  # plain shell only
        OTHER_REF.workspace_uuid: {OTHER_REF.surface_uuid: [6999, 7000, 7100, 1001]},
    }
    fx.table[:] = [
        fx.seat_process(
            pid=1001,
            ppid=7100,
            argv=("claude", "-p", "--resume", fx.shape.session, "summarize"),
        )
    ]

    error = fx.refusal()

    assert error.reason == "surface_held"
    assert "orchestrator" in error.detail
    assert error.clear is not None
    assert "pid 1001" in error.clear and "kill 1001" in error.clear
    assert "lstart" in error.clear and "summarize" not in error.clear
    assert f"rotate-lead --cell {fx.shape.cell}" in error.clear
    orchestrator = fx.database.execute(
        "SELECT workspace_uuid, surface_uuid FROM cmux_surface_bindings "
        "WHERE role = 'orchestrator' AND state = 'active'"
    ).fetchone()
    assert tuple(orchestrator) == (OTHER_REF.workspace_uuid, OTHER_REF.surface_uuid)
    _assert_nothing_moved(fx, "surface_held")


def test_a_hand_resume_in_another_leads_surface_refuses_as_held(
    fx: Fixture,
) -> None:
    """Check 2 alone: a top-level ``claude --resume <A>`` (not nested)
    in a surface another lead or Builder seat binding holds. The found
    surface is that seat's, never A's new home."""

    fx.seed(anchor_at_active=True)
    fx.bindings.bind_lead(
        project_key=fx.shape.project,
        cell_id="cell-builder-b",
        session_id=OTHER_SESSION,
        profile_alias=fx.shape.profile,
        ref=OTHER_REF,
        lane_role="builder",
    )
    fx.port.workspaces = {
        REF.workspace_uuid: {REF.surface_uuid: [500]},
        OTHER_REF.workspace_uuid: {OTHER_REF.surface_uuid: [6999, 1001]},
    }
    fx.table[:] = [
        ProcessCandidate(pid=6999, ppid=1, argv=("-zsh",)),
        fx.seat_process(pid=1001, ppid=6999),
    ]

    error = fx.refusal()

    assert error.reason == "surface_held"
    assert "cell-builder-b" in error.detail
    _assert_nothing_moved(fx, "surface_held")


def test_a_resume_nested_under_another_claude_is_never_the_seat(
    fx: Fixture,
) -> None:
    """Check 1 alone: the nested resume runs in a surface NO binding
    holds (an operator pane), under another claude's tool shell. A
    claude under a claude is a child or tool call, so it is refused as
    a match and nothing is respawned."""

    fx.seed(anchor_at_active=True)
    fx.port.workspaces = {
        REF.workspace_uuid: {REF.surface_uuid: [500]},
        OTHER_REF.workspace_uuid: {OTHER_REF.surface_uuid: [6999, 7000, 7100, 1001]},
    }
    fx.table[:] = [
        ProcessCandidate(pid=6999, ppid=1, argv=("-zsh",)),
        ProcessCandidate(
            pid=7000, ppid=6999, argv=("claude", "--resume", OTHER_SESSION)
        ),
        ProcessCandidate(pid=7100, ppid=7000, argv=("/bin/zsh", "-c", "claude ...")),
        fx.seat_process(
            pid=1001,
            ppid=7100,
            argv=("claude", "-p", "--resume", fx.shape.session, "summarize"),
        ),
    ]

    error = fx.refusal()

    assert error.reason == "seat_nested"
    assert "pid 7000" in error.detail
    assert error.clear is not None and "kill 1001" in error.clear
    assert f"rotate-lead --cell {fx.shape.cell}" in error.clear
    _assert_nothing_moved(fx, "seat_nested")


def test_a_same_session_claude_parent_is_a_shim_not_a_nesting(fx: Fixture) -> None:
    """The lineage :func:`scan_claude_roots` collapses (a resident
    ``claude`` shim of the SAME session above the real root) is still
    the seat, so check 1 never fires on it."""

    fx.seed(anchor_at_active=True)
    fx.table[:] = [
        fx.seat_process(pid=990, ppid=1),
        fx.seat_process(pid=1001, ppid=990),
    ]
    fx.port.workspaces = {REF.workspace_uuid: {REF.surface_uuid: [990, 1001]}}

    report = fx.verified_run()

    _assert_one_command_restored(fx, report)


@pytest.mark.parametrize("where", ["outside-every-runtime", "no-active-generation"])
def test_a_sidecar_outside_the_active_generation_is_never_anchored(
    fx: Fixture, tmp_path: Path, where: str
) -> None:
    """Critique D1 (probe ``sidecar_outside_any_runtime``): the ACTIVE
    pointer redirected to an arbitrary temp dir, or no active generation
    at all. The anchor is re-captured only for a sidecar inside the DB's
    active runtime generation; otherwise the refusal names
    ``runtime-activate``, nothing is respawned, and the old anchor stays
    active."""

    fx.seed()
    if where == "outside-every-runtime":
        evil_root = tmp_path / "evil" / "channels" / "hermes-control"
        shutil.copytree(fx.active_root, evil_root)
        fx.entry = evil_root / "dist" / "src" / "main.js"
        fx.launcher = ChannelLauncher(
            state_dir=fx.state_dir,
            capabilities=fx.capabilities,
            sidecar_entry=fx.entry,
            node_binary=fx.node,
        )
    else:
        with fx.database.transaction() as connection:
            connection.execute(
                "UPDATE runtime_activations SET state = 'superseded'"
            )

    error = fx.refusal()

    assert error.reason == "runtime_entry_unusable"
    assert error.clear is not None and "runtime-activate" in error.clear
    anchor = fx.anchors.active_for_cell(fx.shape.cell)
    assert anchor is not None and anchor.anchor_id == "anchor-1"


# --- INFRA-496: the activation seal on the sidecar ------------------------


def _activate_fixture_runtime(fx: Fixture) -> None:
    """Re-activate the fixture's ACTIVE artifact through the production
    activator (the rollback path ``runtime-activate`` shares), so the new
    active generation carries the sidecar seal exactly as recorded."""

    artifact = fx.state_dir / "runtimes" / ACTIVE_RUNTIME
    (artifact / "RUNTIME_SHA").write_text(ACTIVE_RUNTIME + "\n", encoding="ascii")
    activator = RuntimeActivator(fx.database, events=EventStore(fx.database))
    current = activator.current()
    assert current is not None
    activator.reactivate(current)


def _drift(path: Path, content: str) -> None:
    path.chmod(0o644)
    path.write_text(content)


def test_a_sealed_sidecar_that_still_matches_is_recaptured_silently(
    fx: Fixture,
) -> None:
    """Match: the anchor names the old runtime, the active generation's
    sidecar is sealed and unchanged, so the restore re-captures exactly as
    before the seal existed."""

    _activate_fixture_runtime(fx)
    assert not os.access(fx.entry, os.W_OK)
    fx.seed()

    report = fx.verified_run()

    _assert_one_command_restored(fx, report)
    assert fx.active_anchor_entry() == str(fx.entry)
    assert fx.restore_events() == [
        "channel_restore.anchor_recaptured",
        "channel_restore.config_regenerated",
    ]


@pytest.mark.parametrize("where", ["entry", "added-file"])
def test_a_drifted_sidecar_refuses_naming_runtime_activate(
    fx: Fixture, where: str
) -> None:
    """Drift: a sealed sidecar file edited (or a file added) after
    activation. The re-capture refuses ``sidecar_drifted`` naming
    ``runtime-activate``; nothing is anchored, configured or relaunched,
    and the only write is the journaled refusal."""

    _activate_fixture_runtime(fx)
    fx.seed()
    if where == "entry":
        _drift(fx.entry, "// sidecar, edited by hand\n")
    else:
        (fx.active_root / "dist" / "src" / "extra.js").write_text("// new\n")
    config_before = fx.config_path.read_bytes()
    anchors_before = fx.database.execute(
        "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
    ).fetchall()

    error = fx.refusal()

    assert error.reason == "sidecar_drifted"
    assert "changed since activation" in error.detail
    assert error.clear is not None
    assert error.clear.startswith("`hermes-orchestrator runtime-activate` re-seals")
    assert "runtimes/<sha>" in error.clear
    assert "restore-channel" in error.clear
    _assert_nothing_moved(fx, "sidecar_drifted")
    assert fx.config_path.read_bytes() == config_before
    assert [tuple(row) for row in anchors_before] == [
        tuple(row)
        for row in fx.database.execute(
            "SELECT anchor_id, state FROM channel_trust_anchors ORDER BY anchor_id"
        ).fetchall()
    ]
    assert fx.restore_events() == ["channel_restore.refused"]


def test_runtime_activate_clears_a_drifted_sidecar(fx: Fixture) -> None:
    """Follow-on: the named clear re-seals the bytes on disk as a new
    generation, and the same restore then re-captures."""

    _activate_fixture_runtime(fx)
    fx.seed()
    _drift(fx.entry, "// sidecar, edited by hand\n")
    assert fx.refusal().reason == "sidecar_drifted"

    _activate_fixture_runtime(fx)
    report = fx.verified_run()

    assert report.restart.verified is True
    assert fx.active_anchor_entry() == str(fx.entry)


def test_a_generation_activated_before_the_seal_keeps_the_path_check(
    fx: Fixture,
) -> None:
    """Pre-INFRA-496 generations recorded no seal (their
    ``runtime_activation.active`` payload has no ``sidecar_seal``). They
    keep the path-only check, so a changed sidecar under the active
    checkout root still re-captures and existing seats still restore."""

    with fx.database.transaction() as connection:
        EventStore(fx.database).append(
            connection,
            EventInput(
                event_type="runtime_activation.active",
                aggregate_type="runtime_activation",
                aggregate_id="activation-active",
                payload={
                    "generation": 174,
                    "checkout_root": str(fx.state_dir / "runtimes" / ACTIVE_RUNTIME),
                    "git_sha": ACTIVE_RUNTIME,
                    "reason": None,
                },
            ),
        )
    fx.entry.write_text("// sidecar, next runtime\n")
    fx.seed()

    report = fx.verified_run()

    _assert_one_command_restored(fx, report)
    assert fx.restore_events()[0] == "channel_restore.anchor_recaptured"


def test_a_failed_recapture_keeps_the_old_anchor_active(fx: Fixture) -> None:
    """Critique M1: retiring the old anchor and capturing the new one is
    ONE transaction, so a capture that fails (here the active sidecar
    lost its manifest) leaves the cell's anchor exactly as it was."""

    fx.seed()
    (fx.active_root / "package.json").unlink()

    error = fx.refusal()

    assert error.reason == "runtime_entry_unusable"
    anchor = fx.anchors.active_for_cell(fx.shape.cell)
    assert anchor is not None and anchor.anchor_id == "anchor-1"
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM events "
            "WHERE event_type = 'channel_trust_anchor.retired'"
        )
        == 0
    )


def test_a_binding_that_moves_under_the_claim_refuses_before_any_effect(
    fx: Fixture,
) -> None:
    """The one drift check left under the claim: the binding this restore
    planned against (same session, surface, generation) is still the
    active one. A rotation that lands in between refuses with nothing
    relaunched and names the rerun."""

    fx.seed(anchor_at_active=True)
    children = FakeChildren()
    acquire = children.acquire_restart_claim

    def acquire_then_rotate(session_id: str, **kwargs: object) -> str:
        token = acquire(session_id, **kwargs)  # type: ignore[arg-type]
        fx.replace_active_lead()
        return token

    children.acquire_restart_claim = acquire_then_rotate  # type: ignore[method-assign]
    error = fx.refusal(fx.operation(children=children))
    assert error.reason == "binding_changed"
    assert error.clear is not None and "restore-channel" in error.clear
    # The claim is released on the way out.
    assert len(children.released) == 1


# --- INFRA-436: the context ceiling across a restore ----------------------


@pytest.mark.parametrize(
    ("stored_ceiling", "policy_ceiling"),
    [
        # A seat bound before the ceiling existed, restored under it.
        (0, 200_000),
        # A raised policy reaches the seat on its next restore.
        (200_000, 300_000),
        # The documented clearing command, on the restore path: policy
        # 0 must actually clear a ceiling the seat was born with. The
        # durable command is recomposed with ``env={}``, which keeps the
        # stored prefix verbatim -- so this only holds because the
        # respawn REPLACES that prefix with the one the evidence builder
        # rebuilds from the CURRENT policy.
        (200_000, 0),
    ],
)
def test_the_context_ceiling_tracks_the_policy_across_a_restore(
    fx: Fixture, stored_ceiling: int, policy_ceiling: int
) -> None:
    """INFRA-436: ``restore-channel`` respawns through the same
    ``managed_launch_evidence`` builder ``restart-stalled-lead`` does,
    so the ceiling a restored seat comes up under is the CURRENT
    ``policy.lead_context_ceiling_tokens`` -- never whatever ceiling its
    stored command happens to carry."""

    from hermes_orchestrator.cmux import AUTO_COMPACT_WINDOW_ENV
    from hermes_orchestrator.lead_restart import production_managed_launch_evidence
    from hermes_orchestrator.profiles import ProfileRegistry

    stored_tokens = shlex.split(fx.managed_command())
    if stored_ceiling:
        stored_tokens.insert(3, f"{AUTO_COMPACT_WINDOW_ENV}={stored_ceiling}")
    fx.seed(anchor_at_active=True, launch_command=shlex.join(stored_tokens))

    # The PRODUCTION evidence builder over a real profile registry -- the
    # one ``restore-channel`` is wired with in ``cli.py`` -- so this fails
    # if that builder stops re-deriving the ceiling.
    profiles = fx.state_dir.parent / "ceiling-profiles"
    for suffix in "abcd":
        (profiles / suffix).mkdir(parents=True)
        (profiles / suffix / "settings.json").write_text("{}", encoding="utf-8")
    (profiles / "profiles.yaml").write_text(
        "profiles:\n"
        + "".join(
            f"  - alias: max-{suffix}\n    config_dir: {profiles / suffix}\n"
            for suffix in "abcd"
        ),
        encoding="utf-8",
    )

    report = fx.verified_run(
        children=fx.real_children(),
        managed_launch_evidence=production_managed_launch_evidence(
            fx.database,
            ProfileRegistry.load(profiles / "profiles.yaml"),
            cmux_cli=CMUX_BIN,
            auto_compact_window=policy_ceiling,
        ),
    )

    assert report.restart.verified is True
    [(_ref, sent)] = fx.port.respawn_calls
    tokens = shlex.split(sent)
    assert [
        token for token in tokens if token.startswith(f"{AUTO_COMPACT_WINDOW_ENV}=")
    ] == ([f"{AUTO_COMPACT_WINDOW_ENV}={policy_ceiling}"] if policy_ceiling else [])
    # The seat identity the respawn is proven from is untouched: the
    # argv after the prefix is exactly the normalized managed command's.
    assert resume_command_after_managed_env_prefix(tokens) == tuple(
        shlex.split(fx.normalized_command())[3:]
    )


# --- Correction c230cc9a, packet 1: the seat is re-proved under the claim --

#: A different pane in the seat's own workspace.
PANE_Q = "CCCCCCCC-0000-4000-8000-00000000000C"


def _race_after_claim(fx: Fixture, race: Callable[[], None]) -> FakeChildren:
    children = FakeChildren()
    acquire = children.acquire_restart_claim

    def acquire_then_race(session_id: str, **kwargs: object) -> str:
        token = acquire(session_id, **kwargs)  # type: ignore[arg-type]
        race()
        return token

    children.acquire_restart_claim = acquire_then_race  # type: ignore[method-assign]
    return children


@pytest.mark.parametrize(
    "race",
    [
        # The operator quit S in pane P and started their own claude there.
        "quit_and_replaced_in_the_pane",
        # The operator re-resumed S in another pane Q.
        "moved_to_another_pane",
        # The same root, but cmux now attributes it to pane Q, and P runs
        # something else.
        "attributed_to_another_pane",
        # S quit and nothing resumes it.
        "root_gone",
        # Two copies of S now run.
        "root_ambiguous",
        # cmux stopped answering between the plan and the respawn.
        "cmux_unreadable",
    ],
)
def test_a_seat_that_moves_after_the_claim_is_never_respawned(
    fx: Fixture, race: str
) -> None:
    """Critique of 63e78032: the seat was proved once, before the claim.
    Under the claim, immediately before the respawn, the session's only
    live root must still be the planned pid in the planned surface;
    otherwise nothing is killed, the claim is released, and the clear is
    the rerun (never a kill or a rotation)."""

    fx.seed(anchor_at_active=True)
    operator_claude = ProcessCandidate(
        pid=4242,
        ppid=1,
        argv=("claude",),
        create_time=PRE_RESPAWN_CREATE_TIME,
        cwd=fx.shape.cwd,
        executable=str(fx.anchored_claude),
    )

    def mutate() -> None:
        if race == "quit_and_replaced_in_the_pane":
            fx.table[:] = [operator_claude]
            fx.port.workspaces = {REF.workspace_uuid: {REF.surface_uuid: [4242]}}
        elif race == "moved_to_another_pane":
            fx.table[:] = [
                fx.seat_process(pid=5555, create_time=PRE_RESPAWN_CREATE_TIME)
            ]
            fx.port.workspaces = {
                REF.workspace_uuid: {REF.surface_uuid: [], PANE_Q: [5555]}
            }
        elif race == "attributed_to_another_pane":
            fx.table[:] = [fx.seat_process(), operator_claude]
            fx.port.workspaces = {
                REF.workspace_uuid: {REF.surface_uuid: [4242], PANE_Q: [1001]}
            }
        elif race == "root_gone":
            fx.table[:] = []
        elif race == "root_ambiguous":
            fx.table.append(
                fx.seat_process(pid=1002, create_time=SEAT_CREATE_TIME + 5)
            )
        elif race == "cmux_unreadable":
            fx.port.workspaces = {}

    children = _race_after_claim(fx, mutate)
    error = fx.refusal(fx.operation(children=children))

    assert error.reason == (
        "cmux_unavailable" if race == "cmux_unreadable" else "seat_moved"
    )
    assert error.clear is not None
    assert f"restore-channel --project {fx.shape.project}" in error.clear
    assert "kill" not in error.clear and "rotate-lead" not in error.clear
    # Nothing killed: no respawn (``fx.refusal`` asserts it) and the
    # claim is released on the way out.
    assert len(children.released) == 1
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'lead_restart.respawned'"
        )
        == 0
    )
    assert (
        fx.database.scalar(
            "SELECT COUNT(*) FROM events WHERE event_type = 'channel_restore.refused' "
            "AND json_extract(payload_json, '$.reason') = ?",
            (error.reason,),
        )
        == 1
    )


# --- Correction c230cc9a, packet 2: cmux unavailable is not outside cmux ---


@pytest.mark.parametrize(
    "outage",
    [
        # Both reads fail: the socket is not answering yet.
        "nothing_answers",
        # The listing fails; the bound workspace answers without the seat,
        # so the search could not run.
        "listing_fails",
        # The listing answers, but no workspace read succeeds.
        "no_workspace_read",
    ],
)
def test_an_unreadable_cmux_is_never_reported_as_outside_cmux(
    fx: Fixture, outage: str
) -> None:
    fx.seed(anchor_at_active=True)

    async def refuse_listing() -> frozenset[str]:
        raise CmuxUnavailable("cmux: socket not answering")

    async def refuse_every_read(_workspace_uuid: str) -> tuple[object, ...]:
        raise CmuxUnavailable("cmux: socket not answering")

    if outage == "nothing_answers":
        fx.port.live_workspace_uuids = refuse_listing  # type: ignore[method-assign]
        fx.port.workspace_processes = refuse_every_read  # type: ignore[method-assign]
    elif outage == "listing_fails":
        fx.port.live_workspace_uuids = refuse_listing  # type: ignore[method-assign]
        fx.port.workspaces = {REF.workspace_uuid: {REF.surface_uuid: [777]}}
    else:
        fx.port.workspaces = {OTHER_REF.workspace_uuid: {}}
        fx.port.workspace_processes = refuse_every_read  # type: ignore[method-assign]

    error = fx.refusal()

    assert error.reason == "cmux_unavailable"
    assert error.clear is not None
    assert "kill" not in error.clear and "rotate-lead" not in error.clear
    assert "cmux list-workspaces" in error.clear
    assert f"restore-channel --project {fx.shape.project}" in error.clear
    _assert_nothing_moved(fx, "cmux_unavailable")


def test_a_cmux_that_answers_without_the_seat_is_still_outside_cmux(
    fx: Fixture,
) -> None:
    """A stale bound workspace is skipped; another workspace answers and
    no surface owns the pid, so the seat is genuinely outside cmux."""

    fx.seed(anchor_at_active=True)
    fx.port.workspaces = {OTHER_REF.workspace_uuid: {OTHER_REF.surface_uuid: [777]}}
    error = fx.refusal()
    assert error.reason == "seat_outside_cmux"


@pytest.mark.parametrize("route", ["bare", "absolute"])
def test_a_missing_executable_names_the_fix_not_a_bare_rerun(
    fx: Fixture, route: str
) -> None:
    if route == "bare":
        fx.seed()
        fx.search_path = str(fx.state_dir / "no-claude-here")
        expected = "managed PATH"
    else:
        missing = fx.state_dir / "gone" / "claude"
        fx.seed(
            launch_command=fx.managed_command().replace(
                " claude --resume", f" {missing} --resume"
            )
        )
        expected = "managed_launches"
    error = fx.refusal()
    assert error.reason == "executable_missing"
    assert error.clear is not None and expected in error.clear
    assert not error.clear.startswith("`")


def test_an_invalid_resume_command_names_the_managed_launches_row(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hermes_orchestrator.lead_restart as lead_restart

    fx.seed(anchor_at_active=True)
    monkeypatch.setattr(lead_restart, "_validate_resume_command", lambda *_a: False)
    error = fx.refusal()
    assert error.reason == "resume_command_invalid"
    assert error.clear is not None
    assert "managed_launches" in error.clear
    assert f"rotate-lead --cell {fx.shape.cell}" in error.clear
