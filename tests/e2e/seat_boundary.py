"""INFRA-580 scenario (b): the seat-side external boundaries.

``tests/e2e/fakes.py`` fakes the network boundaries (Linear, GitHub,
CircleCI, Codex, the keychain). A seat lifecycle also crosses three
PROCESS boundaries no one-shot CLI command owns, faked here and nowhere
else:

* **cmux** -- :class:`FakeCmux` stands in for ``CmuxCliAdapter`` (the
  ``cmux`` binary). It creates workspaces with deterministic identities,
  answers per-surface process attribution (``top --processes``), and
  renders each surface's screen from the fake Claude process in it.
* **the Claude processes** -- :class:`ClaudeFleet` is the host process
  table. Every command cmux launches that is a ``claude`` launch becomes
  one fake process (a shell pid owning the surface, the ``claude`` root
  as its child) whose argv is the launched command's own tokens. The
  process shows the development-channel confirmation dialog until Enter
  is pressed (by the trust gate through cmux, or by the operator's hand
  -- :meth:`ClaudeFleet.operator_presses_enter`), then loads its
  ``--mcp-config`` and its harness-control sidecar registers.
* **the sidecar registration** -- the daemon's ``ChannelHub`` is not
  running under a one-shot command, so a loaded channel's registration
  is replayed through the REAL hub's own decision and registration
  transaction (``_refuse_registration`` -> ``_complete_registration``,
  which also runs ``capture_after_confirmation``) with the identity and
  capability read from the config file the real ``ChannelLauncher``
  wrote. The sidecar connects asynchronously in production; here it
  registers at the next observation point (:meth:`ClaudeFleet.settle`),
  never inside a CLI transaction.

Nothing here reads the host process table, a keychain, a profile folder
or ``~/.claude*``: every path is under the test's tmp root.
"""

from __future__ import annotations

import functools
import json
import shlex
import shutil
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hermes_orchestrator.channel_names import CHANNEL_SERVER_NAME
from hermes_orchestrator.channel_trust import APPROVED_PROMPT_MARKERS
from hermes_orchestrator.cmux import (
    CmuxSurfaceKind,
    CmuxSurfaceProcesses,
    CmuxSurfaceRef,
)
from hermes_orchestrator.process_identity import ProcessCandidate
from tests.test_cmux_surfaces import FakePort

_REF_NAMESPACE = uuid.UUID("5ea7b0a1-0000-4000-8000-000000000580")

#: The development-channel confirmation dialog Claude Code renders for a
#: ``--dangerously-load-development-channels`` launch: the four
#: operator-approved marker literals, in order.
DIALOG_SCREEN = (
    "WARNING: {0}\n  {1}\n  {2}\n  1. {2}\n  2. Exit\n{3} . Esc to cancel\n"
).format(*APPROVED_PROMPT_MARKERS)

#: A loaded seat's idle prompt.
IDLE_SCREEN = "> \n  ? for shortcuts\n"


@dataclass
class ClaudeProcess:
    """One fake ``claude`` root and the shell cmux attributes it to."""

    session_id: str
    ref: CmuxSurfaceRef
    argv: tuple[str, ...]
    cwd: str
    shell_pid: int
    pid: int
    create_time: float
    env: dict[str, str]
    confirmed: bool = False
    confirmed_by: str | None = None
    registered: bool = False
    alive: bool = True
    #: A Claude that hung before rendering anything (no dialog, no
    #: prompt): the gate never sees a dialog and the sidecar never loads.
    hung: bool = False

    @property
    def sidecar_pid(self) -> int:
        return self.pid + 1

    @property
    def model(self) -> str | None:
        if "--model" not in self.argv:
            return None
        return self.argv[self.argv.index("--model") + 1]

    @property
    def mcp_config(self) -> Path | None:
        if "--mcp-config" not in self.argv:
            return None
        return Path(self.argv[self.argv.index("--mcp-config") + 1])

    @property
    def sidecar_argv(self) -> tuple[str, ...]:
        """``node <entry>`` exactly as the channel config spawns it."""

        config = self.mcp_config
        assert config is not None
        server = json.loads(config.read_text(encoding="utf-8"))["mcpServers"][
            CHANNEL_SERVER_NAME
        ]
        return (str(server["command"]), *(str(arg) for arg in server["args"]))


def _claude_argv(command: str) -> tuple[str, ...] | None:
    """The ``claude`` process argv a pane command execs, or ``None`` when
    the command is not a claude launch."""

    tokens = shlex.split(command)
    for index, token in enumerate(tokens):
        if Path(token).name == "claude":
            argv = tuple(tokens[index:])
            if "--session-id" in argv or "--resume" in argv:
                return argv
    return None


def _selected_session(argv: tuple[str, ...]) -> str:
    for flag in ("--session-id", "--resume"):
        if flag in argv:
            return argv[argv.index(flag) + 1]
    raise AssertionError(f"no session selector in {argv!r}")


@dataclass
class ClaudeFleet:
    """The host's fake Claude processes, keyed by surface."""

    state_dir: Path
    processes: list[ClaudeProcess] = field(default_factory=list)
    registrations: list[tuple[str, str | None]] = field(default_factory=list)
    #: How many of the next workspace launches start a hung Claude.
    hang_next_launches: int = 0
    _next_pid: int = 40_000

    # -- the process table ------------------------------------------------

    def spawn(
        self, ref: CmuxSurfaceRef, command: str, *, cwd: Path, env: dict[str, str]
    ) -> ClaudeProcess | None:
        argv = _claude_argv(command)
        if argv is None:
            return None
        self._next_pid += 10
        process = ClaudeProcess(
            session_id=_selected_session(argv),
            ref=ref,
            argv=argv,
            cwd=str(cwd),
            shell_pid=self._next_pid,
            pid=self._next_pid + 2,
            create_time=1_788_000_000.0 + self._next_pid,
            env=dict(env),
        )
        self.processes.append(process)
        return process

    def at(self, ref: CmuxSurfaceRef) -> ClaudeProcess | None:
        for process in reversed(self.processes):
            if process.ref == ref and process.alive:
                return process
        return None

    def of(self, session_id: str) -> list[ClaudeProcess]:
        return [
            process
            for process in self.processes
            if process.alive and process.session_id == session_id
        ]

    def one(self, session_id: str) -> ClaudeProcess:
        [process] = self.of(session_id)
        return process

    def exit_workspace(self, workspace_uuid: str) -> None:
        for process in self.processes:
            if process.ref.workspace_uuid == workspace_uuid:
                process.alive = False

    def candidates(self) -> tuple[ProcessCandidate, ...]:
        """``process_identity._default_processes``: the psutil scan. Each
        seat is its surface's shell, the ``claude`` root under it, and --
        once the channel loaded -- the ``node`` sidecar under that."""

        table: list[ProcessCandidate] = []
        for process in self.processes:
            if not process.alive:
                continue
            table.append(
                ProcessCandidate(
                    pid=process.shell_pid,
                    ppid=1,
                    argv=("-zsh",),
                    create_time=process.create_time - 1,
                    cwd=process.cwd,
                    executable="/bin/zsh",
                    venv_launcher=None,
                )
            )
            table.append(
                ProcessCandidate(
                    pid=process.pid,
                    ppid=process.shell_pid,
                    argv=process.argv,
                    create_time=process.create_time,
                    cwd=process.cwd,
                    executable=process.argv[0],
                    venv_launcher=None,
                )
            )
            if process.confirmed:
                table.append(
                    ProcessCandidate(
                        pid=process.sidecar_pid,
                        ppid=process.pid,
                        argv=process.sidecar_argv,
                        create_time=process.create_time + 1,
                        cwd=process.cwd,
                        executable="node",
                        venv_launcher=None,
                    )
                )
        return tuple(table)

    def lineage(self, pid: int) -> tuple[tuple[str, ...], ...] | None:
        """``process_identity.read_process_lineage`` over this table."""

        by_pid = {item.pid: item for item in self.candidates()}
        chain: list[tuple[str, ...]] = []
        current = by_pid.get(pid)
        while current is not None:
            chain.append(current.argv)
            current = by_pid.get(current.ppid)
        return tuple(chain) or None

    def parent(self, pid: int) -> int | None:
        by_pid = {item.pid: item for item in self.candidates()}
        return None if pid not in by_pid else by_pid[pid].ppid

    def ps_lines(self, session_id: str) -> list[str]:
        """``cmux_surfaces._managed_claude_process_lines``: ``ps -axo args=``."""

        return [
            " ".join(process.argv)
            for process in self.of(session_id)
            if " --resume " in " ".join(process.argv)
            or " --session-id " in " ".join(process.argv)
        ]

    def live_argv(self, session_id: str) -> list[str]:
        """``cmux_surfaces.live_claude_argv``: the one live argv, or []."""

        matches = self.of(session_id)
        return list(matches[0].argv) if len(matches) == 1 else []

    # -- the confirmation dialog and the sidecar -------------------------

    def screen(self, ref: CmuxSurfaceRef) -> str:
        process = self.at(ref)
        if process is None or process.hung:
            return ""
        if process.mcp_config is not None and not process.confirmed:
            return DIALOG_SCREEN
        return IDLE_SCREEN

    def press_enter(self, ref: CmuxSurfaceRef, *, by: str) -> None:
        process = self.at(ref)
        if process is not None and not process.confirmed and not process.hung:
            process.confirmed = True
            process.confirmed_by = by

    def operator_presses_enter(self, session_id: str) -> None:
        """The operator's one manual trust event: Enter in the dialog."""

        process = self.one(session_id)
        self.press_enter(process.ref, by="operator")
        self.settle()

    @staticmethod
    def _registration(process: ClaudeProcess) -> dict[str, object]:
        """The sidecar's ``register`` message, from the config and the
        capability file the real ``ChannelLauncher`` wrote."""

        from hermes_orchestrator.channel_hub import PROTOCOL_VERSION
        from hermes_orchestrator.channel_names import read_control_env

        config = process.mcp_config
        assert config is not None
        servers = json.loads(config.read_text(encoding="utf-8"))["mcpServers"]
        env = servers[CHANNEL_SERVER_NAME]["env"]

        def value(suffix: str) -> str:
            return str(read_control_env(env, suffix))

        capability = Path(value("CAPABILITY_FILE")).read_text(encoding="utf-8")
        return {
            "op": "register",
            "proto": PROTOCOL_VERSION,
            "project": value("PROJECT"),
            "cell_id": value("CELL"),
            "session_id": value("SESSION"),
            "profile": value("PROFILE"),
            "generation": int(value("GENERATION")),
            "capability": capability.strip(),
        }

    def _hub(self, database: Any) -> Any:
        """The hub composed as ``open_runtime`` composes the daemon's,
        with the process-table readers answered by this fleet."""

        from hermes_orchestrator.channel_hub import (
            ChannelCapabilities,
            ChannelHub,
            seat_process_proof,
        )
        from hermes_orchestrator.channel_trust import ChannelTrustAnchors
        from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
        from hermes_orchestrator.control_operations import ControlOperations
        from hermes_orchestrator.events import EventStore
        from hermes_orchestrator.process_identity import live_claude_root

        events = EventStore(database)
        return ChannelHub(
            database=database,
            bindings=CmuxSurfaceBindings(database=database, events=events),
            capabilities=ChannelCapabilities(
                database=database, state_dir=self.state_dir
            ),
            socket_path=self.state_dir / "hub.sock",
            control=ControlOperations(database, events=events),
            anchors=ChannelTrustAnchors(database, events=events),
            parent_pid=self.parent,
            seat_proof=functools.partial(seat_process_proof, lineage=self.lineage),
            lineage=self.lineage,
            seat_root_probe=live_claude_root,
        )

    def hand_resume(self, session_id: str) -> ClaudeProcess:
        """A cmux crash / hand ``claude --resume``: the seat's process
        and its sidecar die (the hub sees the socket disconnect) and the
        SAME session comes back in the same surface as a plain resume,
        with no ``--mcp-config`` and so no channel."""

        from hermes_orchestrator.db import Database

        old = self.one(session_id)
        old.alive = False
        database = Database.open(self.state_dir / "state.db")
        try:
            self._hub(database)._close_registration(session_id, reason="disconnected")
        finally:
            database.close()
        command = shlex.join(
            ["claude", "--resume", session_id, "--dangerously-skip-permissions"]
        )
        process = self.spawn(old.ref, command, cwd=Path(old.cwd), env=old.env)
        assert process is not None
        return process

    def settle(self) -> list[str]:
        """Every confirmed, not-yet-registered channel registers now,
        through the real hub's registration decision and transaction.
        Returns the refusal reasons (empty when every one registered)."""

        refusals: list[str] = []
        pending = [
            process
            for process in self.processes
            if process.alive and process.confirmed and not process.registered
        ]
        if not pending:
            return refusals
        from hermes_orchestrator.db import Database

        database = Database.open(self.state_dir / "state.db")
        try:
            hub = self._hub(database)
            for process in pending:
                message = self._registration(process)
                peer = process.sidecar_pid
                # ``ChannelHub._handle``'s register branch, in order.
                reason = hub._refuse_registration(message, peer_pid=peer)
                if reason is not None:
                    hub._record_channel_blocked(message, reason, peer_pid=peer)
                else:
                    reason = hub._seat_process_conflict(
                        session_id=str(message["session_id"]),
                        cell_id=str(message["cell_id"]),
                        peer_pid=peer,
                    ) or hub._ownership_conflict(
                        session_id=str(message["session_id"]),
                        incoming_generation=int(message["generation"]),  # type: ignore[call-overload]
                        prior_writer=None,
                        new_pid=peer,
                    )
                if reason is None:
                    reason = hub._complete_registration(
                        message, prior_writer=None, peer_pid=peer
                    )
                if reason is None:
                    hub._associate_seat_pid_for_registration(
                        cell_id=str(message["cell_id"]),
                        session_id=str(message["session_id"]),
                        generation=int(message["generation"]),  # type: ignore[call-overload]
                    )
                self.registrations.append((process.session_id, reason))
                if reason is None:
                    process.registered = True
                else:
                    refusals.append(reason)
        finally:
            database.close()
        return refusals


@dataclass
class FakeCmux(FakePort):
    """``CmuxCliAdapter``: workspaces with deterministic identities whose
    panes run :class:`ClaudeFleet` processes."""

    fleet: ClaudeFleet | None = None
    launches: list[dict[str, Any]] = field(default_factory=list)
    respawns: list[tuple[CmuxSurfaceRef, str]] = field(default_factory=list)
    notifications: list[tuple[str, str]] = field(default_factory=list)
    envelopes: list[CmuxSurfaceRef] = field(default_factory=list)
    serial: int = 0

    def _fresh_ref(self) -> CmuxSurfaceRef:
        self.serial += 1
        return CmuxSurfaceRef(
            workspace_uuid=str(uuid.uuid5(_REF_NAMESPACE, f"workspace-{self.serial}")),
            surface_uuid=str(uuid.uuid5(_REF_NAMESPACE, f"surface-{self.serial}")),
        )

    async def create_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        command: str | None = None,
        env: dict[str, str] | None = None,
        resolve_marker: str | None = None,
    ) -> CmuxSurfaceRef:
        if not self.next_refs:
            self.next_refs.append(self._fresh_ref())
        ref = await super().create_workspace(
            title=title,
            cwd=cwd,
            command=command,
            env=env,
            resolve_marker=resolve_marker,
        )
        assert self.fleet is not None
        process = (
            None
            if command is None
            else self.fleet.spawn(ref, command, cwd=cwd, env=dict(env or {}))
        )
        if process is not None and self.fleet.hang_next_launches > 0:
            self.fleet.hang_next_launches -= 1
            process.hung = True
        self.launches.append(
            {
                "ref": ref,
                "command": command,
                "session_id": None if process is None else process.session_id,
                "model": None if process is None else process.model,
            }
        )
        return ref

    async def close_workspace(self, workspace_uuid: str) -> None:
        await super().close_workspace(workspace_uuid)
        assert self.fleet is not None
        self.fleet.exit_workspace(workspace_uuid)

    async def read_screen(self, ref: CmuxSurfaceRef, *, lines: int = 60) -> str:
        self._maybe_fail("read_screen")
        self.screen_reads += 1
        assert self.fleet is not None
        return self.fleet.screen(ref)

    async def confirm_channel_dialog(self, ref: CmuxSurfaceRef) -> None:
        await super().confirm_channel_dialog(ref)
        assert self.fleet is not None
        self.fleet.press_enter(ref, by="trust_gate")
        # The accepted dialog loads the channel: the sidecar connects and
        # registers with the hub straight away.
        self.fleet.settle()

    async def workspace_titles(self) -> dict[str, str]:
        live = {ref.workspace_uuid for ref in self.live}
        return {uuid_: title for uuid_, title in self.titles.items() if uuid_ in live}

    async def workspace_surface_uuids(self, workspace_uuid: str) -> frozenset[str]:
        return frozenset(
            ref.surface_uuid
            for ref in self.live
            if ref.workspace_uuid == workspace_uuid
        )

    async def workspace_surfaces(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceKind, ...]:
        return tuple(
            CmuxSurfaceKind(
                pane_uuid=str(uuid.uuid5(_REF_NAMESPACE, ref.surface_uuid)),
                surface_uuid=ref.surface_uuid,
                kind="terminal",
                url=None,
            )
            for ref in sorted(self.live, key=lambda item: item.surface_uuid)
            if ref.workspace_uuid == workspace_uuid
        )

    async def close_surface(self, ref: CmuxSurfaceRef) -> None:
        self.live.discard(ref)
        assert self.fleet is not None
        process = self.fleet.at(ref)
        if process is not None:
            process.alive = False

    async def respawn_surface(self, ref: CmuxSurfaceRef, command: str) -> None:
        """``respawn-pane``: the pane's process is killed and ``command``
        runs in the SAME surface."""

        self.respawns.append((ref, command))
        assert self.fleet is not None
        old = self.fleet.at(ref)
        if old is not None:
            old.alive = False
        self.fleet.spawn(
            ref,
            command,
            cwd=Path(old.cwd) if old is not None else self.fleet.state_dir,
            env={} if old is None else old.env,
        )

    async def set_progress(
        self, workspace_uuid: str, fraction: float, label: str
    ) -> None:
        return None

    async def notify(self, workspace_uuid: str, title: str, body: str) -> None:
        self.notifications.append((workspace_uuid, title))

    async def focus_workspace(self, workspace_uuid: str) -> None:
        return None

    async def set_hibernation(self, enabled: bool) -> None:
        return None

    async def deliver_intake_envelope(self, ref: CmuxSurfaceRef, envelope: str) -> None:
        self.envelopes.append(ref)

    async def workspace_processes(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceProcesses, ...]:
        # The sidecar has had its chance to connect by the time cmux is
        # polled again (see the module docstring).
        assert self.fleet is not None
        self.fleet.settle()
        return tuple(
            CmuxSurfaceProcesses(
                pane_uuid=str(uuid.uuid5(_REF_NAMESPACE, process.ref.surface_uuid)),
                surface_uuid=process.ref.surface_uuid,
                process_names=("zsh", "claude"),
                process_ids=(process.shell_pid, process.pid),
            )
            for process in self.fleet.processes
            if process.alive and process.ref.workspace_uuid == workspace_uuid
        )


# --- the seat host: config, runtime generations, and the seams ----------

#: The pooled first-party profiles. Their config dirs live under the
#: test's tmp root -- never a real ``~/.claude*`` folder.
PROFILE_ALIASES = ("max-a", "max-b", "max-c", "max-d")

#: The implementer model before and after the runtime-generation change.
MODEL_BEFORE = "opus"
MODEL_AFTER = "claude-opus-5-5"


def roles_yaml(project: str, *, model: str) -> str:
    return f"""\
version: 2
templates:
  orchestrator:
    kind: orchestrator
    purpose: Global portfolio orchestrator
    runtime: hermes
    model: gpt-5.6-sol
    visible_panel: true
    role_package: portfolio-orchestrator-v1
    wake_route: orchestrator-surface
  implementer:
    kind: implementer
    purpose: Project lead
    runtime: claude-code
    model: {model}
    visible_panel: true
    role_package: project-implementer-v1
    wake_route: channel
  claude-merger:
    kind: merger
    purpose: Bounded merger/reviewer on Claude Code
    runtime: claude-code
    model: {model}
    visible_panel: true
    role_package: bounded-merger-v1
    wake_route: none
defaults:
  implementer: implementer
  merger: claude-merger
assignments:
  - project: null
    role: orchestrator
    required: true
    lane_role: orchestrator
  - project: {project}
    role: implementer
    required: true
    lane_role: development
  - project: {project}
    role: claude-merger
    required: true
    lane_role: merger
"""


@dataclass
class SeatHost:
    """The seat-side boundary of one scenario: the fake cmux, the fake
    Claude process table, and the activated runtime generations."""

    root: Path
    repo_root: Path
    state_dir: Path
    project: str
    fleet: ClaudeFleet
    cmux: FakeCmux
    monkeypatch: Any
    generations: list[Path] = field(default_factory=list)

    @property
    def active_generation(self) -> Path:
        return self.generations[-1]

    def activate_generation(self, git_sha: str) -> Path:
        """Stage and activate one runtime artifact, the way a deploy
        does: ``<state>/runtimes/<sha>`` carrying the prompts and the
        SAME harness-control sidecar build, then the ``ACTIVE`` pointer
        rewritten to it."""

        generation = self.state_dir / "runtimes" / git_sha
        shutil.copytree(self.repo_root / "prompts", generation / "prompts")
        package = generation / "channels" / "hermes-control"
        (package / "dist" / "src").mkdir(parents=True)
        (package / "package.json").write_text(
            '{"name": "harness-control", "version": "1.0.0"}\n', encoding="utf-8"
        )
        (package / "dist" / "src" / "main.js").write_text(
            "// harness-control sidecar (never executed)\n", encoding="utf-8"
        )
        (self.state_dir / "runtimes" / "ACTIVE").write_text(
            f"{generation}\n", encoding="utf-8"
        )
        # A state dir with ``runtimes/ACTIVE`` is a DEPLOYED one, which
        # only the activated runtime's own code may open
        # (``db._live_database_mode``, ``candidate_code_live_state``).
        # On a real host the operator's command runs through
        # ``<state>/bin/hermes-orchestrator`` from inside that artifact;
        # here the code under test stands in for the artifact's copy, so
        # the deployed-identity check sees it located there. Nothing
        # else reads this module path (migrations resolve at import).
        import hermes_orchestrator.db as db_module

        self.monkeypatch.setattr(
            db_module,
            "__file__",
            str(generation / "src" / "hermes_orchestrator" / "db.py"),
        )
        # The ledger half of ``runtime-activate``: the durable
        # ``runtime_activations`` row (with its sidecar seal) that
        # restore-channel's anchor re-capture reads, then the pointer,
        # through the production writer. Only the artifact
        # materialization (a git export plus ``uv sync``) is skipped.
        from hermes_orchestrator.activation import RuntimeActivator
        from hermes_orchestrator.db import Database
        from hermes_orchestrator.events import EventStore

        database = Database.open(self.state_dir / "state.db")
        try:
            activator = RuntimeActivator(database, events=EventStore(database))
            prior = activator.current()
            activator._commit_active_artifact(
                binary_path=generation / ".venv" / "bin" / "hermes-orchestrator",
                checkout_root=generation,
                git_sha=git_sha,
                reason=f"artifact of {self.repo_root}",
                expected_active_id=None if prior is None else prior.activation_id,
            )
        finally:
            database.close()
        self.generations.append(generation)
        return generation

    def set_model(self, model: str) -> None:
        (self.repo_root / "config" / "roles.yaml").write_text(
            roles_yaml(self.project, model=model), encoding="utf-8"
        )


def install_seat_host(
    monkeypatch: Any, *, root: Path, repo_root: Path, state_dir: Path, project: str
) -> SeatHost:
    """Write the seat configuration and install the process-boundary
    fakes; return the host. Everything is under ``root``."""

    import hermes_orchestrator.cli as cli_module
    from hermes_orchestrator import cmux_surfaces, process_identity
    from hermes_orchestrator.hook_install import HookCommandSet, HookInstaller
    from hermes_orchestrator.profiles import ProfileHealth
    from tests.e2e.fakes import replace_everywhere

    config = repo_root / "config"
    (config / "cmux.yaml").write_text("cli:\n  - /usr/bin/false\n", encoding="utf-8")
    profile_dirs = {alias: root / "profiles" / alias for alias in PROFILE_ALIASES}
    for directory in profile_dirs.values():
        directory.mkdir(parents=True)
    (config / "profiles.yaml").write_text(
        "profiles:\n"
        + "".join(
            f"  - alias: {alias}\n    config_dir: {directory}\n"
            for alias, directory in profile_dirs.items()
        ),
        encoding="utf-8",
    )
    base = f"{state_dir}/bin/hermes-orchestrator --repo-root {repo_root}"
    # ``hooks-install`` has run on this host (the review lane pre-proves it).
    HookInstaller(
        profiles=profile_dirs,
        managed=True,
        commands=HookCommandSet(
            stop=f"{base} stop-callback",
            subagent_stop=f"{base} child-stop",
            child_start=f"{base} child-start",
            subagent_gate=f"{base} subagent-gate --freeze-dir {state_dir}/freezes",
            resume_gate=f"{base} resume-gate",
            cmux_hook=base,
        ),
    ).install()

    fleet = ClaudeFleet(state_dir=state_dir)
    cmux = FakeCmux(fleet=fleet)
    host = SeatHost(
        root=root,
        repo_root=repo_root,
        state_dir=state_dir,
        project=project,
        fleet=fleet,
        cmux=cmux,
        monkeypatch=monkeypatch,
    )
    host.set_model(MODEL_BEFORE)

    # The Node binary the REAL channel launcher resolves with
    # ``shutil.which``; never executed (the sidecar is simulated above).
    bin_dir = root / "bin"
    bin_dir.mkdir()
    node = bin_dir / "node"
    node.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    node.chmod(0o755)
    import os

    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    # cmux.
    from hermes_orchestrator.cmux import CmuxCliAdapter

    replace_everywhere(monkeypatch, CmuxCliAdapter, lambda *a, **k: cmux)

    # ``claude auth status``: every pooled profile is healthy.
    def _eligible(self: object, alias: str) -> ProfileHealth:
        from datetime import UTC, datetime

        return ProfileHealth(
            profile_alias=alias,
            eligible=True,
            reason="eligible",
            last_checked_at=datetime.now(UTC),
        )

    monkeypatch.setattr(cli_module.ClaudeProfileProbe, "check", _eligible)
    monkeypatch.setattr(
        "hermes_orchestrator.attribution_source._active_git_sha", lambda _: "a" * 40
    )

    # The host process table (psutil / ps), answered by the fleet.
    monkeypatch.setattr(process_identity, "_default_processes", fleet.candidates)
    monkeypatch.setattr(cmux_surfaces, "_managed_claude_process_lines", fleet.ps_lines)
    replace_everywhere(monkeypatch, cmux_surfaces.live_claude_argv, fleet.live_argv)

    replace_everywhere(
        monkeypatch, process_identity.read_process_lineage, fleet.lineage
    )
    # A one-shot rotation waits for the replacement's registration; the
    # fake sidecar registers at the first poll, so a stuck wait is short.
    monkeypatch.setattr(cli_module, "ROTATION_REGISTRATION_WAIT_SECONDS", 3.0)
    # The seater's one bounded dialog watch: the fake dialog is on screen
    # at the first poll, so only a hung pane ever reaches this bound.
    confirmer_init = cmux_surfaces.ChannelTrustConfirmer.__init__

    def short_watch(self: object, *args: Any, **kwargs: Any) -> None:
        kwargs["wait_seconds"] = min(int(kwargs.get("wait_seconds", 90)), 2)
        kwargs["poll_seconds"] = 0.2
        confirmer_init(self, *args, **kwargs)

    monkeypatch.setattr(cmux_surfaces.ChannelTrustConfirmer, "__init__", short_watch)
    return host


def record_capacity_evidence(database_path: Path, aliases: tuple[str, ...]) -> None:
    """What ``provider-probe`` records after its ``claude -p`` capacity
    probe (a Claude process -- a true external boundary) answers
    ``CAPACITY_OK``: one current ``available`` fable observation per
    pooled profile."""

    import sqlite3
    from datetime import UTC, datetime

    stamp = datetime.now(UTC).isoformat()
    connection = sqlite3.connect(database_path)
    try:
        connection.executemany(
            "INSERT INTO profile_capacity_observations(profile_alias, model, "
            "state, source, observed_at, resets_at, detail, limit_kind) "
            "VALUES (?, 'fable', 'available', 'provider_limit', ?, NULL, "
            "'CAPACITY_OK', NULL)",
            [(alias, stamp) for alias in aliases],
        )
        connection.commit()
    finally:
        connection.close()
