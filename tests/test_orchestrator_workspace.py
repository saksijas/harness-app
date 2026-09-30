"""INFRA-191 W3: recoverable two-pane Orchestrator workspace lifecycle.

Fake-port lifecycle tests (create, adopt, partial recovery, dead-session
respawn, idempotence, teardown) plus CLI dispatch and the CLI-level
two-real-pane evidence test (Sol correction f28e8484)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from hermes_orchestrator.cmux import (
    CmuxSurfaceKind,
    CmuxSurfaceProcesses,
    CmuxSurfaceRef,
)
from hermes_orchestrator.cmux_surfaces import CmuxSurfaceBindings
from hermes_orchestrator.db import Database
from hermes_orchestrator.events import EventStore
from hermes_orchestrator.launch_packages import LaunchPackage
from hermes_orchestrator.orchestrator_workspace import (
    CONSOLE_ROLE,
    LOWER_ROLE,
    STACK_DIRECTION,
    OrchestratorWorkspaceLifecycle,
    ProcessRecord,
    WorkspaceRefused,
    default_console_url,
    focus_orchestrator_workspace,
    hermes_pane_command,
    inspect_workspace,
    legacy_workspace_marker,
    run_smoke,
    state_namespace,
    workspace_marker,
)
from hermes_orchestrator.provider_sessions import ProviderSessionReceipts

REPO_ROOT = Path("/repo/orchestrator")
STATE_DIR = Path("/state/orchestrator")

# INFRA-341: the upper pane is no longer a terminal running
# ``hermes-orchestrator dashboard`` -- these two constants are now
# pure fixture text kept ONLY so the still-alive generic lineage
# primitives (``lineage_matches``/``argv_matches_expectation``) have
# realistic argv lines to test against; nothing composes them any
# more (``dashboard_pane_command`` is retired).
DASHBOARD_COMMAND = (
    "uv run hermes-orchestrator --repo-root /repo/orchestrator "
    "--state-dir /state/orchestrator dashboard --interval 10"
)
UPPER_MARKER = DASHBOARD_COMMAND.removeprefix("uv run ")
LOWER_WRAPPED = (
    "/Users/x/.hermes/hermes-agent/venv/bin/python "
    "/Users/x/.hermes/hermes-agent/hermes chat --continue orch "
    "--create-if-missing"
)
UPPER_WRAPPED = f"/repo/orchestrator/.venv/bin/python3 /x/bin/{UPPER_MARKER}"
HERMES_COMMAND = "hermes chat --continue orch --create-if-missing"
NS = state_namespace(STATE_DIR)
MARKER = f"[hermes-orch:{NS}:orch]"
LEGACY_MARKER = "[hermes-orch:orch]"
CONSOLE_URL = default_console_url()


@dataclass
class FakePane:
    pane_uuid: str
    surface_uuid: str
    processes: list[str]
    pids: list[int] = field(default_factory=list)
    command: str | None = None
    vanished: bool = False
    # INFRA-341: a pane's surface TYPE ("terminal"|"browser") and, for
    # a browser, its current URL -- from cmux's structured listing.
    # Every existing construction site (``create_two_pane_workspace``,
    # ``seed_workspace``) never sets these, so it defaults to a
    # terminal, exactly the legacy shape.
    kind: str = "terminal"
    url: str | None = None


@dataclass
class FakeWorkspace:
    title: str
    panes: list[FakePane]


@dataclass
class FakeWorkspacePort:
    """A structural stand-in for the cmux adapter's workspace surface."""

    workspaces: dict[str, FakeWorkspace] = field(default_factory=dict)
    created: list[dict[str, object]] = field(default_factory=list)
    respawns: list[tuple[CmuxSurfaceRef, str]] = field(default_factory=list)
    closed: list[str] = field(default_factory=list)
    focused: list[str] = field(default_factory=list)
    host_processes: list[ProcessRecord] = field(default_factory=list)
    counter: int = 0
    pid_counter: int = 1000

    def _next(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}-{self.counter}"

    def _next_pid(self) -> int:
        self.pid_counter += 1
        return self.pid_counter

    def _assign_pids(self, pane: FakePane) -> None:
        pane.pids = [self._next_pid() for _ in pane.processes]

    def _pane(self, surface_uuid: str) -> FakePane:
        for workspace in self.workspaces.values():
            for pane in workspace.panes:
                if pane.surface_uuid == surface_uuid:
                    return pane
        raise AssertionError(f"unknown surface {surface_uuid}")

    def seed_workspace(self, title: str) -> str:
        """A marker-titled workspace nothing durable owns (orphan)."""

        workspace_uuid = self._next("ws")
        pane = FakePane(self._next("pane"), self._next("surf"), ["zsh"])
        self._assign_pids(pane)
        self.workspaces[workspace_uuid] = FakeWorkspace(
            title=title, panes=[pane]
        )
        return workspace_uuid

    def kill_process(self, surface_uuid: str) -> None:
        pane = self._pane(surface_uuid)
        pane.processes = ["zsh"]
        pane.command = None
        self._assign_pids(pane)

    def set_processes(
        self,
        surface_uuid: str,
        names: list[str],
        command: str | None = None,
    ) -> None:
        pane = self._pane(surface_uuid)
        pane.processes = list(names)
        pane.command = command
        pane.vanished = False
        self._assign_pids(pane)

    def navigate_console(self, surface_uuid: str, url: str) -> None:
        """Model an operator navigating a browser surface elsewhere
        (or the console's origin changing): the pane stays a browser,
        only its URL changes."""

        pane = self._pane(surface_uuid)
        pane.url = url

    def vanish_from_table(self, surface_uuid: str) -> None:
        """cmux still reports the pane's pids, ps no longer sees them."""

        self._pane(surface_uuid).vanished = True

    def add_host_process(self, command: str) -> int:
        """An unrelated host process outside every pane's tree."""

        pid = self._next_pid()
        self.host_processes.append(
            ProcessRecord(pid=pid, ppid=1, command=command)
        )
        return pid

    def process_table(self) -> tuple[ProcessRecord, ...]:
        """The fake doubles as the ProcessLineage source: one ps-shaped
        row per live pane process (shells as '-zsh', the launcher pid
        carrying the pane's argv, others as their bare name), plus any
        seeded unrelated host processes."""

        records = list(self.host_processes)
        shells = {"zsh", "bash", "sh", "fish", "tcsh", "login"}
        for workspace in self.workspaces.values():
            for pane in workspace.panes:
                if pane.vanished:
                    continue
                launcher_index = next(
                    (
                        index
                        for index, name in enumerate(pane.processes)
                        if name.lower() not in shells
                    ),
                    None,
                )
                parent = pane.pids[0] if pane.pids else 1
                for index, (name, pid) in enumerate(
                    zip(pane.processes, pane.pids, strict=True)
                ):
                    if name.lower() in shells:
                        command = f"-{name}"
                        ppid = 1
                    elif index == launcher_index and pane.command:
                        command = pane.command
                        ppid = parent
                    else:
                        command = name
                        ppid = parent
                    records.append(
                        ProcessRecord(pid=pid, ppid=ppid, command=command)
                    )
        return tuple(records)

    def drop_pane(self, workspace_uuid: str, surface_uuid: str) -> None:
        workspace = self.workspaces[workspace_uuid]
        workspace.panes = [
            pane
            for pane in workspace.panes
            if pane.surface_uuid != surface_uuid
        ]

    def merge_panes(self, workspace_uuid: str) -> None:
        """Collapse both surfaces into one pane (a tabbed layout)."""

        workspace = self.workspaces[workspace_uuid]
        shared = workspace.panes[0].pane_uuid
        for pane in workspace.panes:
            pane.pane_uuid = shared

    async def create_two_pane_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        upper_command: str,
        lower_command: str,
        env: object = None,
        resolve_marker: str | None = None,
    ) -> tuple[CmuxSurfaceRef, CmuxSurfaceRef]:
        workspace_uuid = self._next("ws")
        upper = FakePane(
            self._next("pane"),
            self._next("surf"),
            ["zsh", upper_command.split()[0]],
            command=upper_command,
        )
        self._assign_pids(upper)
        lower = FakePane(
            self._next("pane"),
            self._next("surf"),
            ["zsh", lower_command.split()[0]],
            command=lower_command,
        )
        self._assign_pids(lower)
        self.workspaces[workspace_uuid] = FakeWorkspace(
            title=title, panes=[upper, lower]
        )
        self.created.append(
            {
                "workspace_uuid": workspace_uuid,
                "title": title,
                "cwd": cwd,
                "upper_command": upper_command,
                "lower_command": lower_command,
                "env": dict(env or {}),  # type: ignore[arg-type]
                "resolve_marker": resolve_marker,
            }
        )
        return (
            CmuxSurfaceRef(
                workspace_uuid=workspace_uuid,
                surface_uuid=upper.surface_uuid,
            ),
            CmuxSurfaceRef(
                workspace_uuid=workspace_uuid,
                surface_uuid=lower.surface_uuid,
            ),
        )

    async def create_console_workspace(
        self,
        *,
        title: str,
        cwd: Path,
        console_url: str,
        lower_command: str,
        env: object = None,
        resolve_marker: str | None = None,
    ) -> tuple[CmuxSurfaceRef, CmuxSurfaceRef]:
        workspace_uuid = self._next("ws")
        console = FakePane(
            self._next("pane"),
            self._next("surf"),
            [],
            kind="browser",
            url=console_url,
        )
        lower = FakePane(
            self._next("pane"),
            self._next("surf"),
            ["zsh", lower_command.split()[0]],
            command=lower_command,
        )
        self._assign_pids(lower)
        self.workspaces[workspace_uuid] = FakeWorkspace(
            title=title, panes=[console, lower]
        )
        self.created.append(
            {
                "workspace_uuid": workspace_uuid,
                "title": title,
                "cwd": cwd,
                "console_url": console_url,
                "lower_command": lower_command,
                "env": dict(env or {}),  # type: ignore[arg-type]
                "resolve_marker": resolve_marker,
            }
        )
        return (
            CmuxSurfaceRef(
                workspace_uuid=workspace_uuid,
                surface_uuid=console.surface_uuid,
            ),
            CmuxSurfaceRef(
                workspace_uuid=workspace_uuid,
                surface_uuid=lower.surface_uuid,
            ),
        )

    async def open_console_surface(
        self,
        workspace_uuid: str,
        *,
        console_url: str,
        direction: str = "left",
    ) -> CmuxSurfaceRef:
        workspace = self.workspaces[workspace_uuid]
        console = FakePane(
            self._next("pane"),
            self._next("surf"),
            [],
            kind="browser",
            url=console_url,
        )
        workspace.panes.insert(0, console)
        return CmuxSurfaceRef(
            workspace_uuid=workspace_uuid, surface_uuid=console.surface_uuid
        )

    async def workspace_surfaces(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceKind, ...]:
        workspace = self.workspaces.get(workspace_uuid)
        if workspace is None:
            return ()
        return tuple(
            CmuxSurfaceKind(
                pane_uuid=pane.pane_uuid,
                surface_uuid=pane.surface_uuid,
                kind=pane.kind,
                url=pane.url,
            )
            for pane in workspace.panes
        )

    async def close_surface(self, ref: CmuxSurfaceRef) -> None:
        self.drop_pane(ref.workspace_uuid, ref.surface_uuid)

    async def focus_workspace(self, workspace_uuid: str) -> None:
        self.focused.append(workspace_uuid)

    async def live_workspace_uuids(self) -> frozenset[str]:
        return frozenset(self.workspaces)

    async def find_workspace_uuids(
        self, *, title_marker: str
    ) -> frozenset[str]:
        # INFRA-287 correction: mirrors the production
        # ``CmuxCliAdapter.find_workspace_uuids`` regex -- a
        # whitespace-delimited-boundary SUBSTRING search, not exact
        # single-token membership -- so a multi-word ``title_marker``
        # (e.g. the full composed ``f"{title} {marker}"`` text used to
        # detect a title-only identity change) matches correctly, the
        # same as it would against the real cmux CLI's workspace
        # listing.
        pattern = re.compile(rf"(?<!\S){re.escape(title_marker)}(?!\S)")
        return frozenset(
            workspace_uuid
            for workspace_uuid, workspace in self.workspaces.items()
            if pattern.search(workspace.title) is not None
        )

    async def workspace_title(self, workspace_uuid: str) -> str | None:
        # INFRA-287 correction: mirrors the production
        # ``CmuxCliAdapter.workspace_title`` -- the untouched, exact
        # title text for one live workspace, never a substring/marker
        # match, so a caller can prove exact identity rather than
        # whitespace-delimited-boundary presence.
        workspace = self.workspaces.get(workspace_uuid)
        return workspace.title if workspace is not None else None

    async def rename_workspace(
        self, workspace_uuid: str, title: str
    ) -> None:
        self.workspaces[workspace_uuid].title = title

    async def respawn_surface(
        self, ref: CmuxSurfaceRef, command: str
    ) -> None:
        self.respawns.append((ref, command))
        pane = self._pane(ref.surface_uuid)
        pane.processes = ["zsh", command.split()[0]]
        pane.command = command
        pane.vanished = False
        self._assign_pids(pane)

    async def workspace_processes(
        self, workspace_uuid: str
    ) -> tuple[CmuxSurfaceProcesses, ...]:
        workspace = self.workspaces.get(workspace_uuid)
        if workspace is None:
            return ()
        return tuple(
            CmuxSurfaceProcesses(
                pane_uuid=pane.pane_uuid,
                surface_uuid=pane.surface_uuid,
                process_names=tuple(pane.processes),
                process_ids=tuple(pane.pids),
            )
            for pane in workspace.panes
        )

    async def close_workspace(self, workspace_uuid: str) -> None:
        self.closed.append(workspace_uuid)
        self.workspaces.pop(workspace_uuid, None)

    async def read_screen(
        self, ref: CmuxSurfaceRef, *, lines: int = 60
    ) -> str:
        processes = " ".join(self._pane(ref.surface_uuid).processes)
        return f"pane {ref.surface_uuid}\nrunning: {processes}\n"


@pytest.fixture
def database(tmp_path: Path) -> Database:
    opened = Database.open(tmp_path / "state.db")
    yield opened
    opened.close()


@pytest.fixture
def bindings(database: Database) -> CmuxSurfaceBindings:
    return CmuxSurfaceBindings(
        database=database, events=EventStore(database)
    )


@pytest.fixture
def provider_sessions(database: Database) -> ProviderSessionReceipts:
    return ProviderSessionReceipts(database, EventStore(database))


def lifecycle(
    port: FakeWorkspacePort, bindings: CmuxSurfaceBindings
) -> OrchestratorWorkspaceLifecycle:
    return OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        console_url=CONSOLE_URL,
        lineage=port,
    )


# ---------------------------------------------------------------------------
# Command grammars
# ---------------------------------------------------------------------------


def test_default_console_url_is_the_canonical_loopback_origin() -> None:
    assert default_console_url() == "http://127.0.0.1:8787/"
    assert default_console_url(port=9999) == "http://127.0.0.1:9999/"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://127.0.0.1:8787/?token=x",
        "http://evil.example.com:8787/",
        "http://user:pass@127.0.0.1:8787/",
        "not-a-url",
    ],
)
def test_lifecycle_refuses_an_unsafe_console_url(
    bindings: CmuxSurfaceBindings, bad_url: str
) -> None:
    port = FakeWorkspacePort()
    with pytest.raises(WorkspaceRefused):
        OrchestratorWorkspaceLifecycle(
            port=port,
            bindings=bindings,
            repo_root=REPO_ROOT,
            state_dir=STATE_DIR,
            name="orch",
            title="Orchestrator",
            console_url=bad_url,
            lineage=port,
        )


def test_hermes_command_is_the_installed_durable_session_launch() -> None:
    assert hermes_pane_command("orch") == HERMES_COMMAND


@pytest.mark.parametrize(
    "name", ["", "two words", "semi;colon", "-leading", "x" * 70]
)
def test_hermes_session_name_is_grammar_bound(name: str) -> None:
    with pytest.raises(WorkspaceRefused):
        hermes_pane_command(name)
    with pytest.raises(WorkspaceRefused):
        workspace_marker(name, namespace=NS)
    with pytest.raises(WorkspaceRefused):
        legacy_workspace_marker(name)


# ---------------------------------------------------------------------------
# Command grammars: a bound role package extends the hermes pane command
# ---------------------------------------------------------------------------


def _package(
    *,
    model: str = "gpt-5.6-sol",
    provider: str | None = None,
    required_skills: tuple[str, ...] = (),
    optional_skills: tuple[str, ...] = (),
    runtime: str = "hermes",
    agents_path: Path | None = Path("/state/orchestrator/packages/abc123/AGENTS.md"),
    package_id: str | None = "project-orchestrator-v1",
    policy_hash: str | None = "1" * 64,
    goal_sha256: str | None = "2" * 64,
    instructions_sha256: str | None = "3" * 64,
) -> LaunchPackage:
    return LaunchPackage(
        content_hash="a" * 64,
        role="orchestrator",
        runtime=runtime,
        model=model,
        capabilities=("structured-control",),
        instructions_path=Path(
            "/state/orchestrator/packages/abc123/instructions.md"
        ),
        required_skills=required_skills,
        optional_skills=optional_skills,
        goal="",
        provider=provider,
        agents_path=agents_path,
        package_id=package_id,
        policy_hash=policy_hash,
        goal_sha256=goal_sha256,
        instructions_sha256=instructions_sha256,
    )


def test_hermes_command_with_no_package_is_byte_identical_to_the_default() -> None:
    assert hermes_pane_command("orch", package=None) == HERMES_COMMAND
    assert hermes_pane_command("orch") == HERMES_COMMAND


def test_hermes_command_composes_model_provider_and_ordered_skills() -> None:
    package = _package(
        model="gpt-5.6-sol",
        provider="openrouter",
        required_skills=("superpowers:testing", "superpowers:git"),
        optional_skills=("superpowers:refactor",),
    )

    command = hermes_pane_command("orch", package=package)

    assert command == (
        "hermes chat --continue orch --create-if-missing "
        "--model gpt-5.6-sol --provider openrouter "
        "--skills superpowers:testing --skills superpowers:git "
        "--skills superpowers:refactor "
        "--in /state/orchestrator/packages/abc123"
    )


def test_hermes_command_omits_provider_when_the_package_declares_none() -> None:
    package = _package(model="claude-opus-4.5", provider=None)

    command = hermes_pane_command("orch", package=package)

    assert command == (
        "hermes chat --continue orch --create-if-missing "
        "--model claude-opus-4.5 "
        "--in /state/orchestrator/packages/abc123"
    )
    assert "--provider" not in command


def test_hermes_command_refuses_a_non_hermes_runtime_package() -> None:
    package = _package(runtime="claude-code")

    with pytest.raises(WorkspaceRefused):
        hermes_pane_command("orch", package=package)


@pytest.mark.parametrize(
    "bad_model", ["", "-leading", "two words", "semi;colon", "$(rm -rf /)"]
)
def test_hermes_command_refuses_an_option_like_or_unsafe_model(
    bad_model: str,
) -> None:
    package = _package(model=bad_model)

    with pytest.raises(WorkspaceRefused):
        hermes_pane_command("orch", package=package)


@pytest.mark.parametrize(
    "bad_provider", ["-leading", "two words", "semi;colon"]
)
def test_hermes_command_refuses_an_option_like_or_unsafe_provider(
    bad_provider: str,
) -> None:
    package = _package(provider=bad_provider)

    with pytest.raises(WorkspaceRefused):
        hermes_pane_command("orch", package=package)


@pytest.mark.parametrize(
    "bad_skill", ["-leading", "two words", "semi;colon", ""]
)
def test_hermes_command_refuses_an_option_like_or_unsafe_skill(
    bad_skill: str,
) -> None:
    package = _package(required_skills=(bad_skill,))

    with pytest.raises(WorkspaceRefused):
        hermes_pane_command("orch", package=package)


def test_hermes_command_refuses_a_package_with_no_materialized_agents_md() -> None:
    package = _package(agents_path=None)

    with pytest.raises(WorkspaceRefused):
        hermes_pane_command("orch", package=package)


def test_hermes_command_refuses_an_unsafe_materialized_directory() -> None:
    package = _package(
        agents_path=Path("/state/orchestrator/packages/ab c/AGENTS.md")
    )

    with pytest.raises(WorkspaceRefused):
        hermes_pane_command("orch", package=package)


def test_lifecycle_composes_the_hermes_command_with_the_resolved_package(
    bindings: CmuxSurfaceBindings,
) -> None:
    """The CLI resolves ONE package per invocation and hands it into
    the lifecycle constructor -- ensure/smoke/respawn all share that
    ONE composed command for the lifetime of this lifecycle instance."""

    port = FakeWorkspacePort()
    package = _package(
        model="gpt-5.6-sol",
        required_skills=("superpowers:testing",),
    )
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package=package,
    )

    assert owner.package is package
    assert owner.hermes_command == (
        "hermes chat --continue orch --create-if-missing "
        "--model gpt-5.6-sol --skills superpowers:testing "
        "--in /state/orchestrator/packages/abc123"
    )
    assert owner.lower_expectation == RoleExpectation(
        executable="hermes",
        arguments=(
            "chat",
            "--continue",
            "orch",
            "--create-if-missing",
            "--model",
            "gpt-5.6-sol",
            "--skills",
            "superpowers:testing",
            "--in",
            "/state/orchestrator/packages/abc123",
        ),
    )


# ---------------------------------------------------------------------------
# Lifecycle: create / adopt / recover
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_builds_two_side_by_side_panes_and_binds_durably(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)

    state = await owner.ensure()

    assert state.outcome == "created"
    [created] = port.created
    assert created["title"] == f"Orchestrator {MARKER}"
    assert created["resolve_marker"] == MARKER
    assert created["cwd"] == REPO_ROOT
    assert created["console_url"] == CONSOLE_URL
    assert created["lower_command"] == HERMES_COMMAND
    assert port.respawns == []
    workspace = port.workspaces[state.workspace_uuid]
    assert len(workspace.panes) == 2
    binding = bindings.active_orchestrator()
    assert binding is not None
    assert binding.workspace_uuid == state.workspace_uuid
    assert binding.surface_uuid == state.upper.surface_uuid
    assert state.upper.surface_uuid != state.lower.surface_uuid
    # INFRA-250 (Sol correction 34fc7619): the active orchestrator
    # binding durably names the exact Hermes session this lifecycle
    # launched (`hermes chat --continue <name>`), not NULL.
    assert binding.session_id == "orch"


def _configured_settings(tmp_path: Path) -> Any:
    """A minimal real ``Settings`` (INFRA-260 correction 4) with the
    orchestrator role configured (``role_package`` only, no
    ``prompt_file`` -- the version-2 topology shape) and a durable
    default prompt asset on disk, so
    ``runtime.resolve_orchestrator_package`` can actually bind a
    package rather than refusing for "no prompt_file"/"unreadable
    prompt". ``tmp_path`` doubles as both ``repo_root`` and
    ``state_dir`` so it lines up with this module's own ``database``
    fixture (``Database.open(tmp_path / "state.db")``)."""

    from hermes_orchestrator.config import load_settings
    from hermes_orchestrator.role_bindings import RoleBindingOverride

    config = tmp_path / "config"
    config.mkdir(exist_ok=True)
    (tmp_path / "prompts").mkdir(exist_ok=True)
    (tmp_path / "prompts" / "hermes-orchestrator.md").write_text(
        "# hermes-orchestrator.md\n\nOrchestrator instructions.\n",
        encoding="utf-8",
    )
    (config / "projects.yaml").write_text("projects: {}\n", encoding="utf-8")
    (config / "policies.yaml").write_text("mode: observe\n", encoding="utf-8")
    settings = load_settings(tmp_path, tmp_path)
    settings.roles.orchestrator = RoleBindingOverride(  # type: ignore[attr-defined]
        role_package="portfolio-orchestrator-v1"
    )
    return settings


def _seed_stale_orchestrator_generation(database: Database, generation: int) -> None:
    """Directly durable-seed a STALE (retired) orchestrator binding at
    ``generation`` with no active row -- the exact shape a generation
    that went stale/lost with its successor never committed leaves
    behind."""

    stamp = "2026-09-07T00:00:00+00:00"
    database.execute(
        "INSERT INTO cmux_surface_bindings("
        "binding_id, role, workspace_uuid, surface_uuid, generation, "
        "state, created_at, updated_at) "
        "VALUES (?, 'orchestrator', ?, ?, ?, 'stale', ?, ?)",
        (
            f"binding-stale-{generation}",
            f"ws-{generation}",
            f"surf-{generation}",
            generation,
            stamp,
            stamp,
        ),
    )


@pytest.mark.asyncio
async def test_recovery_with_a_stale_orchestrator_generation_binds_and_commits_the_ledger_successor(  # noqa: E501
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """INFRA-260 correction 4 (Merger evidence): no ACTIVE orchestrator
    surface does not mean this is a first-ever boot -- a stale/retired
    generation-35 row with no active successor is exactly the
    production shape ("after a generation-35 binding is stale/retired,
    the next created surface is generation 36"). Both the startup
    resolver and ``OrchestratorWorkspaceLifecycle._create`` must derive
    generation 36 -- the cmux ledger's actual next orchestrator
    generation -- never a reused/duplicate generation 1."""

    from hermes_orchestrator.role_packages import RolePackageStore
    from hermes_orchestrator.runtime import resolve_orchestrator_package

    settings = _configured_settings(tmp_path)
    _seed_stale_orchestrator_generation(database, 35)
    assert bindings.active_orchestrator() is None

    # The daemon-startup resolver: recovers the ledger successor (36),
    # never a hard-coded 1.
    startup_package = resolve_orchestrator_package(
        settings, database=database, cmux_bindings=bindings
    )
    assert startup_package is not None

    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package_resolver=(
            lambda generation: resolve_orchestrator_package(
                settings,
                database=database,
                cmux_bindings=bindings,
                generation=generation,
            )
        ),
    )

    state = await owner.ensure()

    assert state.outcome == "created"
    assert state.generation == 36
    binding = bindings.active_orchestrator()
    assert binding is not None
    assert binding.generation == 36

    store = RolePackageStore(database)
    assert store.bound("orchestrator", 36) is not None
    assert store.bound("orchestrator", 1) is None

    rows = database.execute(
        "SELECT generation FROM seat_package_bindings "
        "WHERE seat_id = 'orchestrator' ORDER BY generation"
    ).fetchall()
    assert [int(row["generation"]) for row in rows] == [36]


@pytest.mark.asyncio
async def test_recovery_reuses_a_prebound_successor_package_idempotently(
    database: Database, bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Same stale-generation-35/no-active-row recovery, but generation
    36's package was ALREADY prebound by an interrupted prior create
    (``resolve_orchestrator_package`` durably binds the successor's
    package strictly before the surface itself is committed -- see
    ``_create``). The recovery must reuse that exact immutable package
    row idempotently: same ``content_hash``, no second
    ``seat_package_bindings`` row, and the surface still commits at
    generation 36."""

    from hermes_orchestrator.role_packages import RolePackageStore
    from hermes_orchestrator.runtime import resolve_orchestrator_package

    settings = _configured_settings(tmp_path)
    _seed_stale_orchestrator_generation(database, 35)

    prebound = resolve_orchestrator_package(
        settings, database=database, cmux_bindings=bindings, generation=36
    )
    assert prebound is not None

    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package_resolver=(
            lambda generation: resolve_orchestrator_package(
                settings,
                database=database,
                cmux_bindings=bindings,
                generation=generation,
            )
        ),
    )

    state = await owner.ensure()

    assert state.outcome == "created"
    assert state.generation == 36
    binding = bindings.active_orchestrator()
    assert binding is not None
    assert binding.generation == 36

    store = RolePackageStore(database)
    bound = store.bound("orchestrator", 36)
    assert bound is not None
    assert bound.content_hash == prebound.content_hash

    count = database.scalar(
        "SELECT count(*) FROM seat_package_bindings WHERE seat_id = 'orchestrator'"
    )
    assert count == 1


def _acknowledger(reference: str | None) -> Callable[[str], Any]:
    """A fake ``session_acknowledger``: returns ``reference`` (the
    provider-observed session ref) regardless of the requested name, or
    ``None`` to model "no acknowledgement exists"."""

    async def acknowledge(session_name: str) -> str | None:
        return reference

    return acknowledge


@pytest.mark.asyncio
async def test_create_with_a_bound_package_records_a_provider_session_receipt(
    bindings: CmuxSurfaceBindings, provider_sessions: ProviderSessionReceipts
) -> None:
    """INFRA-215 Slice A (Task 3; hardened per independent review of
    d5d44af): ``_create`` records one durable
    ``provider_session.acknowledged`` receipt ONLY once BOTH the lower
    pane's durable hermes session is proven live via lineage AND a
    genuine provider acknowledgement exists -- the recorded
    ``session_ref`` is that PROVIDER-OBSERVED reference, never the
    caller-requested session name."""

    port = FakeWorkspacePort()
    package = _package(model="gpt-5.6-sol")
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package=package,
        provider_sessions=provider_sessions,
        session_acknowledger=_acknowledger("prov-observed-orch-1"),
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
    )

    state = await owner.ensure()

    assert state.outcome == "created"
    [receipt] = provider_sessions.for_seat("orch", state.generation)
    assert receipt.role == "orchestrator"
    assert receipt.content_hash == package.content_hash
    assert receipt.model == "gpt-5.6-sol"
    assert receipt.runtime == "hermes"
    assert receipt.session_ref == "prov-observed-orch-1"
    assert receipt.transport == "hermes_chat"


@pytest.mark.asyncio
async def test_cohort_is_frozen_at_construction_not_re_resolved_at_the_ack(
    bindings: CmuxSurfaceBindings, provider_sessions: ProviderSessionReceipts
) -> None:
    """INFRA-215 Slice A (hardened per independent review of d5d44af):
    the cohort is resolved and frozen at construction -- before ANY
    launch this instance performs. A live cohort change made AFTER
    construction (and therefore strictly before the launch/ack that
    ``ensure()`` performs) must never be stamped onto the receipt."""

    live_cohort = ["exp-before-launch", "variant-before-launch"]
    port = FakeWorkspacePort()
    package = _package()
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package=package,
        provider_sessions=provider_sessions,
        session_acknowledger=_acknowledger("prov-observed-orch-1"),
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
        cohort=lambda: (live_cohort[0], live_cohort[1]),
    )
    # Mutate the live cohort source AFTER construction (frozen already)
    # but BEFORE the launch/ack ``ensure()`` performs below.
    live_cohort[0] = "exp-after-construction"
    live_cohort[1] = "variant-after-construction"

    state = await owner.ensure()

    assert state.outcome == "created"
    [receipt] = provider_sessions.for_seat("orch", state.generation)
    assert receipt.experiment_id == "exp-before-launch"
    assert receipt.variant_id == "variant-before-launch"


@pytest.mark.asyncio
async def test_create_with_live_lineage_but_no_provider_ack_records_no_receipt(
    bindings: CmuxSurfaceBindings, provider_sessions: ProviderSessionReceipts
) -> None:
    """INFRA-215 Slice A (hardening per independent review of d5d44af):
    the requested ``hermes chat --continue <name>`` argv is live
    (lineage proves it) but no provider acknowledgement exists -- local
    process lineage alone is never a provider/session acknowledgement,
    so no receipt is recorded."""

    port = FakeWorkspacePort()
    package = _package()
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package=package,
        provider_sessions=provider_sessions,
        session_acknowledger=_acknowledger(None),
        acknowledge_attempts=1,
    )

    state = await owner.ensure()

    assert state.outcome == "created"
    assert provider_sessions.for_seat("orch", state.generation) == []


@pytest.mark.asyncio
async def test_create_with_no_acknowledger_wired_records_no_receipt(
    bindings: CmuxSurfaceBindings, provider_sessions: ProviderSessionReceipts
) -> None:
    """No ``session_acknowledger`` at all: lineage proof alone can
    never produce a receipt, regardless of how live the process is."""

    port = FakeWorkspacePort()
    package = _package()
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package=package,
        provider_sessions=provider_sessions,
    )

    state = await owner.ensure()

    assert state.outcome == "created"
    assert provider_sessions.for_seat("orch", state.generation) == []


@pytest.mark.asyncio
async def test_adoption_of_the_same_generation_does_not_duplicate_the_receipt(
    bindings: CmuxSurfaceBindings, provider_sessions: ProviderSessionReceipts
) -> None:
    port = FakeWorkspacePort()
    package = _package()
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package=package,
        provider_sessions=provider_sessions,
        session_acknowledger=_acknowledger("prov-observed-orch-1"),
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
    )

    first = await owner.ensure()
    second = await owner.ensure()
    third = await owner.ensure()

    assert second.outcome == "adopted"
    assert third.outcome == "adopted"
    assert len(provider_sessions.for_seat("orch", first.generation)) == 1


@pytest.mark.asyncio
async def test_respawned_process_with_no_ack_records_no_receipt(
    bindings: CmuxSurfaceBindings, provider_sessions: ProviderSessionReceipts
) -> None:
    """INFRA-215 Slice A (hardening per independent review of d5d44af):
    a dead lower session is respawned and the new process is live
    (lineage proves it after re-correlation) but the provider never
    acknowledges it -- no receipt, even though the seat itself is
    recovered."""

    port = FakeWorkspacePort()
    package = _package()
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package=package,
        provider_sessions=provider_sessions,
        session_acknowledger=_acknowledger("prov-observed-orch-1"),
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
    )

    first = await owner.ensure()
    assert provider_sessions.for_seat("orch", first.generation) != []
    port.kill_process(first.lower.surface_uuid)
    # The acknowledger stops returning a reference from here on --
    # modeling the provider never re-acknowledging the respawned
    # process (e.g. mismatched/absent record in its session store).
    owner._session_acknowledger = _acknowledger(None)

    recovered = await owner.ensure()

    assert recovered.outcome == "recovered"
    assert recovered.respawned == (LOWER_ROLE,)
    # Still exactly the one receipt from the FIRST, genuinely
    # acknowledged launch -- nothing new was recorded for the
    # unacknowledged respawn.
    assert len(provider_sessions.for_seat("orch", first.generation)) == 1


@pytest.mark.asyncio
async def test_unconfigured_lifecycle_records_no_receipt(
    bindings: CmuxSurfaceBindings,
    provider_sessions: ProviderSessionReceipts,
    database: Database,
) -> None:
    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        provider_sessions=provider_sessions,
        session_acknowledger=_acknowledger("prov-observed-orch-1"),
    )

    await owner.ensure()
    await owner.ensure()

    assert (
        database.scalar(
            "SELECT count(*) FROM events WHERE aggregate_type = "
            "'provider_session'"
        )
        == 0
    )


@pytest.mark.asyncio
async def test_a_failing_provider_sessions_collaborator_never_fails_ensure(
    bindings: CmuxSurfaceBindings,
) -> None:
    class ExplodingProviderSessions:
        def record(self, **kwargs: object) -> None:
            raise RuntimeError("boom")

    port = FakeWorkspacePort()
    package = _package()
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package=package,
        provider_sessions=ExplodingProviderSessions(),
        session_acknowledger=_acknowledger("prov-observed-orch-1"),
    )

    state = await owner.ensure()

    assert state.outcome == "created"


@pytest.mark.asyncio
async def test_a_failing_session_acknowledger_never_fails_ensure(
    bindings: CmuxSurfaceBindings, provider_sessions: ProviderSessionReceipts
) -> None:
    async def exploding_acknowledger(session_name: str) -> str | None:
        raise RuntimeError("boom")

    port = FakeWorkspacePort()
    package = _package()
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package=package,
        provider_sessions=provider_sessions,
        session_acknowledger=exploding_acknowledger,
    )

    state = await owner.ensure()

    assert state.outcome == "created"
    assert provider_sessions.for_seat("orch", state.generation) == []


@pytest.mark.asyncio
async def test_console_pane_is_a_browser_surface_at_the_console_origin(
    bindings: CmuxSurfaceBindings,
) -> None:
    # INFRA-341: the console role's proof is surface existence at the
    # right origin -- never process lineage (a browser has no
    # meaningful process tree of its own).
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)

    state = await owner.ensure()

    [created] = port.created
    assert created["console_url"] == CONSOLE_URL
    inspection = await inspect_workspace(owner, state)
    console = next(
        row for row in inspection["surfaces"] if row["role"] == CONSOLE_ROLE
    )
    assert console["role_proven"]
    assert console["kind"] == "browser"
    assert console["url"] == CONSOLE_URL


@pytest.mark.asyncio
async def test_ensure_is_idempotent_and_adopts_the_live_workspace(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)

    first = await owner.ensure()
    second = await owner.ensure()

    assert second.outcome == "adopted"
    assert second.respawned == ()
    assert second.workspace_uuid == first.workspace_uuid
    assert second.upper == first.upper
    assert second.lower == first.lower
    assert second.generation == first.generation
    assert len(port.created) == 1
    assert port.respawns == []
    assert port.closed == []


@pytest.mark.asyncio
async def test_dead_lower_hermes_session_is_respawned_without_duplication(
    bindings: CmuxSurfaceBindings,
) -> None:
    # Sol correction f28e8484: a dead lower Hermes session is restored
    # idempotently — same surface, same durable session command, no new
    # workspace, pane, or session.
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    port.kill_process(first.lower.surface_uuid)

    recovered = await owner.ensure()

    assert recovered.outcome == "recovered"
    assert recovered.respawned == (LOWER_ROLE,)
    assert recovered.workspace_uuid == first.workspace_uuid
    assert recovered.lower == first.lower
    assert port.respawns[-1] == (first.lower, HERMES_COMMAND)
    assert len(port.created) == 1
    assert len(port.respawns) == 1
    # And restored liveness makes the next ensure a pure adoption.
    settled = await owner.ensure()
    assert settled.outcome == "adopted"
    assert len(port.respawns) == 1


@pytest.mark.asyncio
async def test_partial_workspace_is_closed_and_rebuilt(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    port.drop_pane(first.workspace_uuid, first.lower.surface_uuid)

    rebuilt = await owner.ensure()

    assert rebuilt.outcome == "created"
    assert rebuilt.workspace_uuid != first.workspace_uuid
    assert first.workspace_uuid in port.closed
    assert rebuilt.generation == first.generation + 1
    assert bindings.active_orchestrator().workspace_uuid == (
        rebuilt.workspace_uuid
    )


@pytest.mark.asyncio
async def test_tabbed_single_pane_layout_is_not_two_side_by_side_panes(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    port.merge_panes(first.workspace_uuid)

    rebuilt = await owner.ensure()

    assert rebuilt.outcome == "created"
    assert rebuilt.workspace_uuid != first.workspace_uuid


@pytest.mark.asyncio
async def test_dead_workspace_is_recreated_under_successor_generation(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    await port.close_workspace(first.workspace_uuid)

    rebuilt = await owner.ensure()

    assert rebuilt.outcome == "created"
    assert rebuilt.generation == first.generation + 1
    assert rebuilt.workspace_uuid != first.workspace_uuid
    assert bindings.get(first.binding_id).state == "stale"
    # The successor generation this rebuild produces (through
    # ``CmuxSurfaceBindings.replace``) carries the same durable Hermes
    # session name forward -- restart recovery re-launches the exact
    # same ``--continue <name>``.
    successor = bindings.active_orchestrator()
    assert successor is not None
    assert successor.binding_id == rebuilt.binding_id
    assert successor.session_id == "orch"


@pytest.mark.asyncio
async def test_unowned_marker_workspaces_are_closed_as_orphans(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    orphan = port.seed_workspace(f"Orchestrator {MARKER}")
    unrelated = port.seed_workspace("Sol lead [hermes:intent-9]")
    owner = lifecycle(port, bindings)

    state = await owner.ensure()

    assert orphan in port.closed
    assert unrelated not in port.closed
    assert state.outcome == "created"
    assert len(await port.live_workspace_uuids()) == 2


@pytest.mark.asyncio
async def test_close_tears_down_and_retires_the_binding(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    state = await owner.ensure()

    closed = await owner.close()

    assert closed == (state.workspace_uuid,)
    assert state.workspace_uuid not in port.workspaces
    assert bindings.active_orchestrator() is None
    assert bindings.get(state.binding_id).state == "closed"


# ---------------------------------------------------------------------------
# Smoke driver on fakes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_smoke_produces_complete_two_pane_evidence(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)

    evidence = await run_smoke(OrchestratorWorkspaceOwner(owner))

    assert evidence["passed"] is True
    assert evidence["stack_direction"] == STACK_DIRECTION
    assert evidence["topology"] == "owner-driven"
    assert evidence["console_url"] == CONSOLE_URL
    assert evidence["hermes_command"] == HERMES_COMMAND
    assert evidence["role_expectations"] == {
        LOWER_ROLE: HERMES_COMMAND,
    }
    inspection = evidence["inspection"]
    assert inspection["pane_count"] == 2
    assert inspection["distinct_panes"] == 2
    assert inspection["both_panes_present"] is True
    assert inspection["both_roles_proven"] is True
    assert {row["role"] for row in inspection["surfaces"]} == {
        CONSOLE_ROLE,
        LOWER_ROLE,
    }
    assert evidence["stable_identities"] is True
    assert evidence["screens"][LOWER_ROLE]
    recovery = evidence["restart_recovery"]
    assert recovery["workspace_replaced"] is True
    assert recovery["generation_advanced"] is True
    assert recovery["inspection"]["both_roles_proven"] is True
    assert evidence["teardown"]["workspace_remains"] is False
    assert port.workspaces == {}


# ---------------------------------------------------------------------------
# CLI dispatch
# ---------------------------------------------------------------------------


def invoke(arguments: list[str]) -> tuple[int, str]:
    from hermes_orchestrator.cli import main

    stdout = StringIO()
    stderr = StringIO()
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = main(arguments)
    except SystemExit as error:
        exit_code = int(error.code)
    return exit_code, stdout.getvalue() + stderr.getvalue()


@pytest.fixture
def cli_port(monkeypatch: pytest.MonkeyPatch) -> FakeWorkspacePort:
    port = FakeWorkspacePort()

    def build_adapter(*args: object, **kwargs: object) -> FakeWorkspacePort:
        return port

    monkeypatch.setattr(
        "hermes_orchestrator.cli.CmuxCliAdapter", build_adapter
    )
    # The CLI composes the default ps-backed lineage source; the fake
    # port doubles as that source so role proof observes the fake's
    # pane command lines instead of the host's real processes.
    monkeypatch.setattr(
        "hermes_orchestrator.orchestrator_workspace.PsProcessLineage",
        lambda: port,
    )
    return port


def cli_arguments(
    configured_repo: tuple[Path, Path], *tail: str
) -> list[str]:
    repo_root, state_dir = configured_repo
    return [
        "--repo-root",
        str(repo_root),
        "--state-dir",
        str(state_dir),
        "orchestrator-workspace",
        *tail,
        "--cmux-cli",
        "/fake/cmux",
        "--json",
    ]


def test_cli_ensure_dispatches_and_reports_identities(
    configured_repo: tuple[Path, Path], cli_port: FakeWorkspacePort
) -> None:
    exit_code, output = invoke(
        cli_arguments(configured_repo, "ensure", "--name", "cli-test")
    )

    assert exit_code == 0
    payload = json.loads(output)
    assert payload["outcome"] == "created"
    workspace = cli_port.workspaces[payload["workspace_uuid"]]
    assert len(workspace.panes) == 2
    assert payload["upper_surface_uuid"] != payload["lower_surface_uuid"]


def test_cli_smoke_proves_two_real_side_by_side_panes_with_stable_identities(
    configured_repo: tuple[Path, Path], cli_port: FakeWorkspacePort
) -> None:
    # Sol correction f28e8484: CLI-level proof of exactly two real
    # panes in one workspace, side by side, with stable identities
    # across inspection calls — and teardown.
    exit_code, output = invoke(
        cli_arguments(
            configured_repo,
            "smoke",
            "--name",
            "cli-smoke",
            "--settle-seconds",
            "0",
        )
    )

    assert exit_code == 0
    evidence = json.loads(output)
    assert evidence["passed"] is True
    assert evidence["stack_direction"] == "horizontal"
    assert evidence["inspection"]["pane_count"] == 2
    assert evidence["inspection"]["distinct_panes"] == 2
    assert evidence["stable_identities"] is True
    assert evidence["teardown"]["workspace_remains"] is False
    surfaces = {
        row["role"]: row["surface_uuid"]
        for row in evidence["inspection"]["surfaces"]
    }
    assert surfaces[CONSOLE_ROLE] == (
        evidence["first_ensure"]["upper_surface_uuid"]
    )
    assert surfaces[LOWER_ROLE] == (
        evidence["first_ensure"]["lower_surface_uuid"]
    )
    assert cli_port.workspaces == {}


def test_cli_refuses_without_cmux_configuration(
    configured_repo: tuple[Path, Path],
) -> None:
    repo_root, state_dir = configured_repo
    exit_code, output = invoke(
        [
            "--repo-root",
            str(repo_root),
            "--state-dir",
            str(state_dir),
            "orchestrator-workspace",
            "ensure",
            "--json",
        ]
    )

    assert exit_code == 1
    assert "cmux is not configured" in json.loads(output)["error"]


# ---------------------------------------------------------------------------
# Sol correction a2dcdd61 packet 1 (Critical): ``orchestrator-workspace
# focus`` -- the non-mutating replacement for ``ensure --focus`` the
# launcher execs against a healthy running daemon.
# ---------------------------------------------------------------------------


def test_cli_focus_reports_the_committed_binding_and_focuses_it(
    configured_repo: tuple[Path, Path], cli_port: FakeWorkspacePort
) -> None:
    created_exit, created_output = invoke(
        cli_arguments(configured_repo, "ensure", "--name", "focus-src")
    )
    assert created_exit == 0
    created = json.loads(created_output)

    exit_code, output = invoke(
        cli_arguments(configured_repo, "focus", "--wait", "0")
    )

    assert exit_code == 0
    payload = json.loads(output)
    assert payload == {
        "workspace_uuid": created["workspace_uuid"],
        "console_surface_uuid": created["upper_surface_uuid"],
        "coordinator_surface_uuid": created["lower_surface_uuid"],
        "generation": created["generation"],
        "focused": True,
    }
    assert cli_port.focused == [created["workspace_uuid"]]
    # No mutation beyond the focus call itself.
    assert len(cli_port.created) == 1
    assert cli_port.closed == []
    assert cli_port.respawns == []


def test_cli_focus_refuses_with_the_documented_error_after_the_wait_elapses(
    configured_repo: tuple[Path, Path], cli_port: FakeWorkspacePort
) -> None:
    exit_code, output = invoke(
        cli_arguments(configured_repo, "focus", "--wait", "0")
    )

    assert exit_code == 1
    assert json.loads(output) == {
        "error": "no live orchestrator workspace binding after 0s"
    }
    # Zero effects: never creates, never focuses anything.
    assert cli_port.created == []
    assert cli_port.focused == []


def test_cli_focus_never_takes_the_workspace_fence(
    configured_repo: tuple[Path, Path], cli_port: FakeWorkspacePort
) -> None:
    """The evidenced defect: ``ensure --focus`` execs
    ``acquire_workspace_fence`` while the running production daemon
    owns it for its whole lifetime, so that path deterministically
    fails ``workspace lifecycle fence is held``. ``focus`` must never
    take that fence at all -- it succeeds even while a daemon (or any
    other mutator) holds it."""

    _, state_dir = configured_repo
    created_exit, created_output = invoke(
        cli_arguments(configured_repo, "ensure", "--name", "focus-src")
    )
    assert created_exit == 0
    created = json.loads(created_output)

    fence = acquire_workspace_fence(state_dir)
    try:
        exit_code, output = invoke(
            cli_arguments(configured_repo, "focus", "--wait", "0")
        )
    finally:
        fence.release()

    assert exit_code == 0
    payload = json.loads(output)
    assert payload["focused"] is True
    assert payload["workspace_uuid"] == created["workspace_uuid"]
    assert cli_port.focused == [created["workspace_uuid"]]
    assert len(cli_port.created) == 1
    assert cli_port.closed == []
    assert cli_port.respawns == []


@pytest.mark.asyncio
async def test_focus_focuses_the_committed_binding_and_mutates_nothing(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    state = await owner.ensure()

    result = await focus_orchestrator_workspace(port=port, bindings=bindings)

    assert result == {
        "workspace_uuid": state.workspace_uuid,
        "console_surface_uuid": state.upper.surface_uuid,
        "coordinator_surface_uuid": state.lower.surface_uuid,
        "generation": state.generation,
        "focused": True,
    }
    assert port.focused == [state.workspace_uuid]
    assert len(port.created) == 1
    assert port.closed == []
    assert port.respawns == []

    # Repeated/concurrent calls create nothing further: one workspace,
    # one console, one coordinator, no matter how many times focus runs.
    again = await focus_orchestrator_workspace(port=port, bindings=bindings)
    assert again == result
    assert port.focused == [state.workspace_uuid, state.workspace_uuid]
    assert len(port.created) == 1
    assert len(port.workspaces) == 1


@pytest.mark.asyncio
async def test_focus_polls_the_durable_binding_until_it_is_committed(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    calls = 0
    committed: object = None

    async def fake_sleep(_seconds: float) -> None:
        nonlocal calls, committed
        calls += 1
        if calls == 3:
            committed = await owner.ensure()

    result = await focus_orchestrator_workspace(
        port=port,
        bindings=bindings,
        wait_seconds=60.0,
        sleep=fake_sleep,
        clock=lambda: 0.0,
    )

    assert calls == 3
    assert result["focused"] is True
    assert result["workspace_uuid"] == committed.workspace_uuid
    assert port.focused == [committed.workspace_uuid]
    assert len(port.created) == 1


@pytest.mark.asyncio
async def test_focus_refuses_after_the_deadline_with_zero_writes(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    ticks = iter([0.0, 0.0, 5.0])

    def fake_clock() -> float:
        return next(ticks, 5.0)

    async def fake_sleep(_seconds: float) -> None:
        return None

    result = await focus_orchestrator_workspace(
        port=port,
        bindings=bindings,
        wait_seconds=1.0,
        sleep=fake_sleep,
        clock=fake_clock,
    )

    assert result == {
        "error": "no live orchestrator workspace binding after 1s"
    }
    assert port.created == []
    assert port.focused == []
    assert bindings.active_orchestrator() is None


@pytest.mark.asyncio
async def test_focus_never_takes_the_fence(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    state = await owner.ensure()

    held = acquire_workspace_fence(tmp_path / "state")
    try:
        result = await focus_orchestrator_workspace(
            port=port, bindings=bindings, wait_seconds=0.0
        )
    finally:
        held.release()

    assert result["focused"] is True
    assert result["workspace_uuid"] == state.workspace_uuid


# ---------------------------------------------------------------------------
# Sol correction 5f9650ac packet 1 (Critical), evidenced defect: closing the
# bound console while leaving the workspace/binding live used to make
# ``focus_orchestrator_workspace(wait_seconds=0)`` return ``focused=true``
# anyway (with ``console_surface_uuid`` naming the now-closed surface),
# calling ``focus_workspace`` before ever validating the layout. Focus must
# now prove the bound console surface is a live browser at the configured
# origin AND a distinct coordinator surface exists before ever focusing or
# reporting success; a partial/stale layout stays in the SAME polling loop
# for the daemon's own reconciliation to repair.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_focus_waits_for_daemon_repair_of_a_closed_console_before_focusing(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    await port.close_surface(first.upper)

    calls = 0
    repaired: object = None

    async def fake_sleep(_seconds: float) -> None:
        nonlocal calls, repaired
        calls += 1
        # Never focused, and never reported ready, while the bound
        # console stays closed -- exactly the evidenced defect.
        assert port.focused == []
        if calls == 3:
            repaired = await owner.ensure()

    result = await focus_orchestrator_workspace(
        port=port,
        bindings=bindings,
        wait_seconds=60.0,
        sleep=fake_sleep,
        clock=lambda: 0.0,
    )

    assert calls == 3
    assert repaired is not None
    assert repaired.outcome == "console_restored"
    assert result == {
        "workspace_uuid": first.workspace_uuid,
        "console_surface_uuid": repaired.upper.surface_uuid,
        "coordinator_surface_uuid": first.lower.surface_uuid,
        "generation": first.generation,
        "focused": True,
    }
    # Focused exactly once, only after the repair completed the layout.
    assert port.focused == [first.workspace_uuid]


@pytest.mark.asyncio
async def test_focus_never_ready_for_a_wrong_origin_bound_browser(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    port.navigate_console(first.upper.surface_uuid, "http://127.0.0.1:9999/")

    result = await focus_orchestrator_workspace(
        port=port, bindings=bindings, wait_seconds=0.0
    )

    assert result.get("focused") is not True
    assert "origin" in result["error"]
    assert port.focused == []


@pytest.mark.asyncio
async def test_focus_never_ready_when_no_distinct_coordinator_surface_remains(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    port.drop_pane(first.workspace_uuid, first.lower.surface_uuid)

    result = await focus_orchestrator_workspace(
        port=port, bindings=bindings, wait_seconds=0.0
    )

    assert result.get("focused") is not True
    assert "coordinator" in result["error"]
    assert port.focused == []


@pytest.mark.asyncio
async def test_focus_repeats_the_completed_layout_without_creating_a_second_workspace(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()

    first_focus = await focus_orchestrator_workspace(
        port=port, bindings=bindings, wait_seconds=0.0
    )
    second_focus = await focus_orchestrator_workspace(
        port=port, bindings=bindings, wait_seconds=0.0
    )

    assert first_focus["focused"] is True
    assert second_focus == first_focus
    assert first_focus["workspace_uuid"] == first.workspace_uuid
    assert port.focused == [first.workspace_uuid, first.workspace_uuid]
    # Exactly the one daemon-owned workspace/binding ``ensure()``
    # created -- never a second workspace, console, or owner from this
    # read-only focus path.
    assert len(port.created) == 1
    assert len(port.workspaces) == 1
    still_owned = bindings.active_orchestrator()
    assert still_owned is not None
    assert still_owned.binding_id == first.binding_id


# ---------------------------------------------------------------------------
# Sol packet 2 (575fe76c): role-specific process identity from typed
# metadata — never screen content.
# ---------------------------------------------------------------------------

from hermes_orchestrator.orchestrator_workspace import (  # noqa: E402
    SEAT_ENV_NAMES,
    OrchestratorWorkspaceOwner,
    evidence_document,
    hermes_process_shape,
    smoke_passed,
    verify_evidence_document,
)


@pytest.mark.parametrize(
    "names",
    [
        ["python3.11", "sleep", "zsh", "zsh"],
        ["zsh", "hermes", "node"],
        ["Python"],
    ],
)
def test_hermes_identity_accepts_expected_trees_with_wrappers(
    names: list[str],
) -> None:
    assert hermes_process_shape(names)


@pytest.mark.parametrize(
    "names",
    [
        ["zsh"],
        [],
        ["zsh", "vim"],
        ["zsh", "uv", "vim"],
        ["zsh", "python3.11", "ssh"],
    ],
)
def test_hermes_role_rejects_unrelated_or_empty_trees(
    names: list[str],
) -> None:
    assert not hermes_process_shape(names)


@pytest.mark.asyncio
async def test_unrelated_process_in_a_pane_is_not_adopted(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    port.set_processes(first.lower.surface_uuid, ["zsh", "vim"])

    recovered = await owner.ensure()

    assert recovered.outcome == "recovered"
    assert recovered.respawned == (LOWER_ROLE,)
    assert port.respawns[-1] == (first.lower, HERMES_COMMAND)
    assert len(port.created) == 1
    assert len(port.workspaces[first.workspace_uuid].panes) == 2


class StubbornRolePort(FakeWorkspacePort):
    """The lower pane always runs the WRONG durable session: its cmux
    name shape looks right (a python interpreter), but the observed
    argv lineage never carries the expected session name — and
    respawns are recorded without fixing it. Only command-specific
    proof (Sol K2) can catch this."""

    async def respawn_surface(
        self, ref: CmuxSurfaceRef, command: str
    ) -> None:
        self.respawns.append((ref, command))

    async def create_console_workspace(self, **kwargs: object):
        upper, lower = await super().create_console_workspace(**kwargs)
        self.set_processes(
            lower.surface_uuid,
            ["zsh", "python3.11"],
            command=(
                "/x/venv/bin/python /x/hermes chat --continue "
                "wrong-session --create-if-missing"
            ),
        )
        return upper, lower


@pytest.mark.asyncio
async def test_smoke_fails_unless_both_role_identities_are_proven(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = StubbornRolePort()
    owner = lifecycle(port, bindings)

    evidence = await run_smoke(OrchestratorWorkspaceOwner(owner))

    assert evidence["passed"] is False
    assert evidence["inspection"]["both_roles_proven"] is False
    lower = next(
        row
        for row in evidence["inspection"]["surfaces"]
        if row["role"] == LOWER_ROLE
    )
    # The shape looked right; only the command-specific lineage failed.
    assert lower["shape_ok"] is True
    assert lower["lineage_matches"] == []
    assert lower["role_proven"] is False


# ---------------------------------------------------------------------------
# Sol packet 1 (575fe76c): seated recursion guard and the stable owner.
# ---------------------------------------------------------------------------


def seated_lifecycle(
    port: FakeWorkspacePort, bindings: CmuxSurfaceBindings
) -> OrchestratorWorkspaceLifecycle:
    return OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        inside_marked_pane=True,
    )


@pytest.mark.asyncio
async def test_created_workspace_carries_the_seat_marker_env(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    await lifecycle(port, bindings).ensure()

    [created] = port.created
    # INFRA-394 stage 3: the marker is written under BOTH spellings, so a
    # pane is recognized as marked by a runtime from either side of the
    # rename. ``SEAT_ENV`` stays the Hermes one.
    assert created["env"] == {name: "orch" for name in SEAT_ENV_NAMES}


@pytest.mark.asyncio
async def test_marked_pane_lifecycle_refuses_every_operation(
    bindings: CmuxSurfaceBindings,
) -> None:
    # Sol K1: the seated-adopt branch is retired — the one supervising
    # daemon is never inside a pane. A lifecycle told it runs inside a
    # marked pane is an operator error and fails closed outright: no
    # adopt, no create, no close, before and after a workspace exists.
    port = FakeWorkspacePort()
    marked = seated_lifecycle(port, bindings)

    with pytest.raises(WorkspaceRefused, match="marked Orchestrator pane"):
        await marked.ensure()
    assert port.created == []

    first = await lifecycle(port, bindings).ensure()
    with pytest.raises(WorkspaceRefused, match="marked Orchestrator pane"):
        await marked.ensure()
    with pytest.raises(WorkspaceRefused, match="marked Orchestrator pane"):
        await marked.close()
    assert port.closed == []
    assert port.respawns == []
    assert len(port.created) == 1
    assert first.workspace_uuid in port.workspaces


@pytest.mark.asyncio
async def test_owner_start_ensures_and_ticks_adopt_idempotently(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceOwner(lifecycle(port, bindings))

    started = await owner.start()
    assert started is not None and started.outcome == "created"

    ticked = await owner.tick()
    assert ticked is not None and ticked.outcome == "adopted"
    assert ticked.workspace_uuid == started.workspace_uuid
    assert owner.ensures == 2
    assert len(port.created) == 1


@pytest.mark.asyncio
async def test_owner_tick_respawns_dead_lower_session_in_place(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceOwner(lifecycle(port, bindings))
    started = await owner.start()
    port.kill_process(started.lower.surface_uuid)

    ticked = await owner.tick()

    assert ticked is not None and ticked.outcome == "recovered"
    assert port.respawns[-1] == (started.lower, HERMES_COMMAND)
    assert len(port.created) == 1


@pytest.mark.asyncio
async def test_owner_tick_rebuilds_dead_workspace_generation_advancing(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceOwner(lifecycle(port, bindings))
    started = await owner.start()
    await port.close_workspace(started.workspace_uuid)

    rebuilt = await owner.tick()

    assert rebuilt is not None and rebuilt.outcome == "created"
    assert rebuilt.generation == started.generation + 1

    port.drop_pane(rebuilt.workspace_uuid, rebuilt.lower.surface_uuid)
    repaired = await owner.tick()
    assert repaired is not None and repaired.outcome == "created"
    assert repaired.generation == rebuilt.generation + 1


@pytest.mark.asyncio
async def test_restarted_owner_adopts_exactly_once_without_duplicates(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    first_owner = OrchestratorWorkspaceOwner(lifecycle(port, bindings))
    started = await first_owner.start()

    # An owner restart composes a fresh owner over the same durable
    # bindings and the same live cmux: it adopts, never re-creates.
    second_owner = OrchestratorWorkspaceOwner(lifecycle(port, bindings))
    adopted = await second_owner.start()

    assert adopted is not None and adopted.outcome == "adopted"
    assert adopted.workspace_uuid == started.workspace_uuid
    assert len(port.created) == 1
    assert len(port.workspaces) == 1


@pytest.mark.asyncio
async def test_owner_teardown_stops_reconciliation_deterministically(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceOwner(lifecycle(port, bindings))
    started = await owner.start()

    closed = await owner.teardown()

    assert closed == (started.workspace_uuid,)
    assert owner.stopped is True
    assert await owner.tick() is None
    assert len(port.created) == 1
    assert port.workspaces == {}
    assert bindings.active_orchestrator() is None


@pytest.mark.asyncio
async def test_owner_absorbs_refusals_and_records_them(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceOwner(seated_lifecycle(port, bindings))

    assert await owner.start() is None
    assert owner.last_error is not None
    assert "WorkspaceRefused" in owner.last_error
    assert port.created == []


# ---------------------------------------------------------------------------
# Sol packet 3 (575fe76c): mandatory replacement/generation clauses and
# the digest-sealed evidence document.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_smoke_pass_condition_requires_every_clause(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    evidence = await run_smoke(OrchestratorWorkspaceOwner(lifecycle(port, bindings)))
    assert smoke_passed(evidence) is True

    import copy

    def mutated(apply) -> dict:
        clone = copy.deepcopy(evidence)
        apply(clone)
        return clone

    failures = [
        mutated(
            lambda e: e["restart_recovery"].__setitem__(
                "workspace_replaced", False
            )
        ),
        mutated(
            lambda e: e["restart_recovery"].__setitem__(
                "generation_advanced", False
            )
        ),
        mutated(
            lambda e: e["inspection"].__setitem__(
                "both_roles_proven", False
            )
        ),
        mutated(
            lambda e: e["restart_recovery"]["inspection"].__setitem__(
                "both_roles_proven", False
            )
        ),
        mutated(
            lambda e: e.__setitem__("stable_identities", False)
        ),
        mutated(
            lambda e: e["teardown"].__setitem__("workspace_remains", True)
        ),
    ]
    for broken in failures:
        assert smoke_passed(broken) is False


class NonClosingPort(FakeWorkspacePort):
    """close-workspace acks but the workspace survives (a stuck close)."""

    async def close_workspace(self, workspace_uuid: str) -> None:
        self.closed.append(workspace_uuid)


@pytest.mark.asyncio
async def test_smoke_fails_when_the_workspace_is_not_replaced(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = NonClosingPort()
    evidence = await run_smoke(OrchestratorWorkspaceOwner(lifecycle(port, bindings)))

    assert evidence["restart_recovery"]["workspace_replaced"] is False
    assert evidence["restart_recovery"]["generation_advanced"] is False
    assert evidence["passed"] is False


@pytest.mark.asyncio
async def test_evidence_document_binds_the_run_and_revalidates(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    evidence = await run_smoke(OrchestratorWorkspaceOwner(lifecycle(port, bindings)))
    document = evidence_document(
        evidence,
        source_sha="52cd59dcafe",
        invocation=["hermes-orchestrator", "orchestrator-workspace", "smoke"],
        captured_at="2026-08-30T20:00:00+00:00",
    )

    assert document["schema"] == "infra-191-live-smoke/v1"
    assert document["source_sha"] == "52cd59dcafe"
    assert document["invocation"][1] == "orchestrator-workspace"
    body = document["evidence"]
    assert body["first_ensure"]["generation"] == 1
    assert body["restart_recovery"]["ensure"]["generation"] == 2
    lower_row = next(
        row
        for row in body["inspection"]["surfaces"]
        if row["role"] == LOWER_ROLE
    )
    assert lower_row["process_names"]
    assert body["teardown"]["workspace_remains"] is False
    assert verify_evidence_document(document) is True

    tampered = json.loads(json.dumps(document))
    tampered["evidence"]["passed"] = False
    assert verify_evidence_document(tampered) is False
    reforged = json.loads(json.dumps(document))
    reforged["self_digest"] = "0" * 64
    assert verify_evidence_document(reforged) is False


def test_cli_smoke_writes_a_digest_sealed_evidence_file(
    configured_repo: tuple[Path, Path],
    cli_port: FakeWorkspacePort,
    tmp_path: Path,
) -> None:
    evidence_file = tmp_path / "receipts" / "live-smoke.json"
    exit_code, output = invoke(
        cli_arguments(
            configured_repo,
            "smoke",
            "--name",
            "cli-evidence",
            "--settle-seconds",
            "0",
            "--evidence-file",
            str(evidence_file),
        )
    )

    assert exit_code == 0
    printed = json.loads(output)
    assert printed["evidence_file"] == str(evidence_file)
    document = json.loads(evidence_file.read_text(encoding="utf-8"))
    assert verify_evidence_document(document) is True
    assert printed["self_digest"] == document["self_digest"]
    assert document["invocation"][0] == "hermes-orchestrator"
    assert "smoke" in document["invocation"]
    assert isinstance(document["source_sha"], str)
    assert document["evidence"]["passed"] is True


# ---------------------------------------------------------------------------
# Sol K2 (a6bc7ca2): command-specific lineage discrimination.
# ---------------------------------------------------------------------------

from hermes_orchestrator.orchestrator_workspace import (  # noqa: E402
    RoleExpectation,
    file_sha256,
    lineage_matches,
)

LOWER_EXPECT = RoleExpectation(
    executable="hermes",
    arguments=("chat", "--continue", "orch", "--create-if-missing"),
)
UPPER_EXPECT = RoleExpectation(
    executable="hermes-orchestrator",
    arguments=tuple(UPPER_MARKER.split()[1:]),
)


def test_lineage_accepts_only_legitimate_wrapper_chains() -> None:
    # Sol M1: the bash launcher execs interpreter + hermes script; the
    # console script runs under the venv python; uv keeps the typed
    # argv. Each is an explicitly bounded chain with the expected
    # identity at the executable position and exact argument tokens.
    assert lineage_matches([LOWER_WRAPPED], LOWER_EXPECT) == (
        LOWER_WRAPPED,
    )
    assert lineage_matches([HERMES_COMMAND], LOWER_EXPECT) == (
        HERMES_COMMAND,
    )
    assert lineage_matches([UPPER_WRAPPED], UPPER_EXPECT) == (
        UPPER_WRAPPED,
    )
    assert lineage_matches([DASHBOARD_COMMAND], UPPER_EXPECT) == (
        DASHBOARD_COMMAND,
    )


@pytest.mark.parametrize(
    "line",
    [
        # Sol's counterexample: a python -c payload carrying the exact
        # Hermes command text is never at an executable position.
        (
            "/usr/bin/python3 -c 'import os; os.system("
            '"hermes chat --continue orch --create-if-missing")\''
        ),
        # Exact text as a later argument of an unrelated command.
        (
            'logger --note "hermes chat --continue orch '
            '--create-if-missing"'
        ),
        # Quoted text / comment forms.
        "echo 'hermes chat --continue orch --create-if-missing'",
        "# hermes chat --continue orch --create-if-missing",
        (
            "env NOTE='hermes chat --continue orch --create-if-missing' "
            "sleep 60"
        ),
        # Wrong or superstring sessions, wrong executables, extras.
        "hermes chat --continue other-session --create-if-missing",
        (
            "/x/venv/bin/python /x/hermes chat --continue orch2 "
            "--create-if-missing"
        ),
        "notreallyhermes chat --continue orch --create-if-missing",
        "hermes chat --continue orch --create-if-missing --and-more",
        "hermes send --continue orch --create-if-missing",
        # Untokenizable argv fails closed.
        "hermes chat --continue orch --create-if-missing '",
    ],
)
def test_lineage_rejects_non_executable_occurrences(line: str) -> None:
    assert lineage_matches([line], LOWER_EXPECT) == ()


@pytest.mark.parametrize(
    "line",
    [
        # Unrelated uv/python carrying the dashboard text as a later
        # argument (Sol's counterexample).
        f'uv run some-other-tool --banner "{UPPER_MARKER}"',
        f"/x/.venv/bin/python3 /x/bin/other-tool {UPPER_MARKER}",
        "uv run some-other-tool serve --json",
        # Wrong executable, subcommand, state dir, interval each fail.
        UPPER_WRAPPED.replace("hermes-orchestrator", "hermes-thing"),
        DASHBOARD_COMMAND.replace(" dashboard ", " daemon "),
        DASHBOARD_COMMAND.replace(
            "/state/orchestrator", "/state/other"
        ),
        DASHBOARD_COMMAND.replace("--interval 10", "--interval 11"),
        # uv without the literal run token.
        DASHBOARD_COMMAND.replace("uv run ", "uv "),
    ],
)
def test_dashboard_lineage_rejects_wrong_chain_or_arguments(
    line: str,
) -> None:
    assert lineage_matches([line], UPPER_EXPECT) == ()


@pytest.mark.asyncio
async def test_wrong_session_name_is_rejected_and_recovered(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    # Shape looks perfectly healthy — a python interpreter — but the
    # observed argv carries the WRONG durable session name.
    port.set_processes(
        first.lower.surface_uuid,
        ["zsh", "python3.11"],
        command=(
            "/x/venv/bin/python /x/hermes chat --continue impostor "
            "--create-if-missing"
        ),
    )

    recovered = await owner.ensure()

    assert recovered.outcome == "recovered"
    assert recovered.respawned == (LOWER_ROLE,)
    assert port.respawns[-1] == (first.lower, HERMES_COMMAND)
    assert len(port.created) == 1
    assert len(port.workspaces[first.workspace_uuid].panes) == 2


@pytest.mark.asyncio
async def test_bare_interpreter_name_alone_is_not_role_proof(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    # cmux still reports a plausible python tree, but no observed argv
    # lineage matches the expected command any more.
    port.set_processes(
        first.lower.surface_uuid, ["zsh", "python3.11"], command=None
    )

    recovered = await owner.ensure()

    assert recovered.outcome == "recovered"
    assert recovered.respawned == (LOWER_ROLE,)


# ---------------------------------------------------------------------------
# Sol K3 (a6bc7ca2): candidate-bound verification and dual digests.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verification_refuses_a_mismatched_candidate_sha(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    evidence = await run_smoke(
        OrchestratorWorkspaceOwner(lifecycle(port, bindings))
    )
    document = evidence_document(
        evidence,
        source_sha="cafe0191beef",
        invocation=["hermes-orchestrator", "orchestrator-workspace", "smoke"],
        captured_at="2026-08-31T00:00:00+00:00",
    )

    assert verify_evidence_document(document) is True
    assert (
        verify_evidence_document(
            document, expected_source_sha="cafe0191beef"
        )
        is True
    )
    # The wrong candidate never validates, even with an intact seal.
    assert (
        verify_evidence_document(
            document, expected_source_sha="0000000000"
        )
        is False
    )
    # And an intact expected sha never rescues a tampered seal.
    tampered = json.loads(json.dumps(document))
    tampered["evidence"]["passed"] = False
    assert (
        verify_evidence_document(
            tampered, expected_source_sha="cafe0191beef"
        )
        is False
    )


@pytest.mark.asyncio
async def test_receipt_declares_and_distinguishes_both_digests(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    port = FakeWorkspacePort()
    evidence = await run_smoke(
        OrchestratorWorkspaceOwner(lifecycle(port, bindings))
    )
    document = evidence_document(
        evidence,
        source_sha="cafe0191beef",
        invocation=["hermes-orchestrator", "orchestrator-workspace", "smoke"],
        captured_at="2026-08-31T00:00:00+00:00",
    )
    assert document["self_digest_kind"] == "sha256-of-canonical-json"

    receipt = tmp_path / "receipt.json"
    receipt.write_text(
        json.dumps(document, indent=1, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    import hashlib

    byte_digest = file_sha256(receipt)
    assert byte_digest == hashlib.sha256(receipt.read_bytes()).hexdigest()
    # Two digests, two kinds, never interchangeable: the canonical
    # payload seal is formatting-independent, the file hash is not.
    assert byte_digest != document["self_digest"]
    pretty = tmp_path / "pretty.json"
    pretty.write_text(
        json.dumps(document, indent=4, sort_keys=True), encoding="utf-8"
    )
    assert file_sha256(pretty) != byte_digest
    assert verify_evidence_document(
        json.loads(pretty.read_text(encoding="utf-8"))
    )


def test_cli_smoke_reports_both_digests_and_candidate_sha(
    configured_repo: tuple[Path, Path],
    cli_port: FakeWorkspacePort,
    tmp_path: Path,
) -> None:
    evidence_file = tmp_path / "receipts" / "k3.json"
    exit_code, output = invoke(
        cli_arguments(
            configured_repo,
            "smoke",
            "--name",
            "cli-k3",
            "--settle-seconds",
            "0",
            "--evidence-file",
            str(evidence_file),
        )
    )

    assert exit_code == 0
    printed = json.loads(output)
    assert printed["self_digest_kind"] == "sha256-of-canonical-json"
    assert printed["file_sha256"] == file_sha256(evidence_file)
    assert printed["file_sha256"] != printed["self_digest"]
    document = json.loads(evidence_file.read_text(encoding="utf-8"))
    assert (
        verify_evidence_document(
            document, expected_source_sha=printed["source_sha"]
        )
        is True
    )
    assert document["evidence"]["topology"] == "owner-driven"


# ---------------------------------------------------------------------------
# Sol L1 (9cbe7613): role proof is surface-bound — argv correlates only
# through the surface's own PIDs and descendants.
# ---------------------------------------------------------------------------

from hermes_orchestrator.orchestrator_workspace import (  # noqa: E402
    LineageCorrelationUnavailable,
    correlate_surface,
)


@pytest.mark.asyncio
async def test_expected_hermes_command_elsewhere_proves_nothing(
    bindings: CmuxSurfaceBindings,
) -> None:
    # Sol reproduced this: an unrelated python in the lower pane used
    # to become role_proven because the expected Hermes command ran
    # elsewhere on the host. Now lineage is scoped to the surface's
    # own pids: the unrelated pane is rejected and recovered.
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    port.add_host_process(LOWER_WRAPPED)  # exact expected cmd, elsewhere
    port.set_processes(
        first.lower.surface_uuid,
        ["zsh", "python3.11"],
        command="/usr/bin/python3 -m http.server 8080",
    )

    recovered = await owner.ensure()

    assert recovered.outcome == "recovered"
    assert recovered.respawned == (LOWER_ROLE,)
    assert port.respawns[-1] == (first.lower, HERMES_COMMAND)


@pytest.mark.asyncio
async def test_stale_expected_session_cannot_suppress_lower_recovery(
    bindings: CmuxSurfaceBindings,
) -> None:
    # A stale process running the exact expected session command
    # OUTSIDE the inspected workspace must not stop the dead lower
    # pane from being recovered.
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    port.add_host_process(LOWER_WRAPPED)
    port.kill_process(first.lower.surface_uuid)

    recovered = await owner.ensure()

    assert recovered.outcome == "recovered"
    assert recovered.respawned == (LOWER_ROLE,)
    assert port.respawns[-1] == (first.lower, HERMES_COMMAND)


@pytest.mark.asyncio
async def test_pid_disappearance_fails_closed_and_retries_without_adopting(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceOwner(lifecycle(port, bindings))
    started = await owner.start()
    assert started is not None
    port.vanish_from_table(started.lower.surface_uuid)

    # Direct ensure fails closed with zero mutations.
    with pytest.raises(LineageCorrelationUnavailable):
        await owner.lifecycle.ensure()
    assert len(port.created) == 1
    assert port.closed == []
    assert len(port.respawns) == 0

    # The owner absorbs it and the next cadence retries; once the
    # reads agree again, the same workspace is adopted — never rebuilt.
    assert await owner.tick() is None
    assert "LineageCorrelationUnavailable" in (owner.last_error or "")
    port.set_processes(
        started.lower.surface_uuid,
        ["zsh", "python3.11"],
        command=LOWER_WRAPPED,
    )
    ticked = await owner.tick()
    assert ticked is not None and ticked.outcome == "adopted"
    assert ticked.workspace_uuid == started.workspace_uuid


@pytest.mark.asyncio
async def test_suspected_pid_reuse_fails_closed_without_mutation(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    # cmux says the pid is a python; the observed argv at that pid is
    # something else entirely: the pid was likely reused between the
    # two reads. Not evidence — fail closed, mutate nothing.
    port.set_processes(
        first.lower.surface_uuid,
        ["zsh", "python3.11"],
        command="vim /tmp/notes.txt",
    )

    with pytest.raises(LineageCorrelationUnavailable, match="pid_reuse"):
        await owner.ensure()
    assert port.closed == []
    assert len(port.respawns) == 0
    assert len(port.created) == 1


def test_correlate_surface_scopes_to_descendants_only() -> None:
    surface = CmuxSurfaceProcesses(
        pane_uuid="pane-x",
        surface_uuid="surf-x",
        process_names=("zsh", "python3.11"),
        process_ids=(100, 101),
    )
    table = (
        ProcessRecord(pid=100, ppid=1, command="-zsh"),
        ProcessRecord(pid=101, ppid=100, command=LOWER_WRAPPED),
        ProcessRecord(pid=102, ppid=101, command="node tool-child"),
        ProcessRecord(pid=900, ppid=1, command=LOWER_WRAPPED),  # elsewhere
    )

    correlation = correlate_surface(surface, table)

    assert correlation.status == "ok"
    assert correlation.pids == (100, 101, 102)
    assert LOWER_WRAPPED in correlation.commands
    assert len(correlation.commands) == 3  # pid 900 never enters


@pytest.mark.asyncio
async def test_smoke_records_surface_scoped_pid_and_argv_lineage(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    evidence = await run_smoke(
        OrchestratorWorkspaceOwner(lifecycle(port, bindings))
    )

    assert evidence["passed"] is True
    for phase in (
        evidence["inspection"],
        evidence["restart_recovery"]["inspection"],
    ):
        for row in phase["surfaces"]:
            if row["role"] == LOWER_ROLE:
                assert row["correlation"] == "ok"
                assert row["process_ids"]
                assert row["surface_pids"]
                assert row["lineage_matches"]
            else:
                assert row["role"] == CONSOLE_ROLE
                assert row["kind"] == "browser"
                assert row["url"] == CONSOLE_URL
            assert row["role_proven"] is True


# ---------------------------------------------------------------------------
# INFRA-216 W1: healthy lower-pane preservation (do not respawn/rebuild
# a live chat over its own tool children). The active-runtime dashboard
# launcher tests are retired with the dashboard terminal itself
# (INFRA-341): the console role no longer composes or proves any
# process-lineage command at all.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_lower_pane_with_extra_tool_children_is_adopted_without_respawn(
    bindings: CmuxSurfaceBindings,
) -> None:
    # The reproduced defect: a chat-launched `uv run
    # hermes-orchestrator dashboard` (here modeled with uv,
    # hermes-orchestrator, and git tool children) used to fail
    # hermes_process_shape and cause _adopt to respawn the lower pane
    # — closing a healthy chat mid-turn is one ensure() away from
    # there. The exact live `hermes chat --continue orch
    # --create-if-missing` lineage is still observed on this surface's
    # own correlated tree, so the pane is now adopted unchanged: no
    # respawn, no close, no rebuild.
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    port.set_processes(
        first.lower.surface_uuid,
        ["zsh", "hermes", "uv", "hermes-orchestrator", "git"],
        command=HERMES_COMMAND,
    )

    adopted = await owner.ensure()

    assert adopted.outcome == "adopted"
    assert adopted.respawned == ()
    assert adopted.workspace_uuid == first.workspace_uuid
    assert adopted.lower == first.lower
    assert port.respawns == []
    assert port.closed == []
    inspection = await inspect_workspace(owner, adopted)
    lower = next(
        row for row in inspection["surfaces"] if row["role"] == LOWER_ROLE
    )
    # The shape check fails (uv/hermes-orchestrator/git are not
    # accepted lower-role names) but no longer vetoes a proven lineage.
    assert lower["shape_ok"] is False
    assert lower["lineage_matches"] == [HERMES_COMMAND]
    assert lower["role_proven"] is True

    # A second ensure stays a pure adoption: proof, not luck.
    settled = await owner.ensure()
    assert settled.outcome == "adopted"
    assert settled.respawned == ()
    assert port.respawns == []
    assert port.closed == []


@pytest.mark.asyncio
async def test_lower_pane_without_expected_lineage_still_respawns(
    bindings: CmuxSurfaceBindings,
) -> None:
    # The flip side of the previous test, spelled out explicitly: the
    # SAME extra tool children, but the launcher-index process no
    # longer carries the expected session argv (dead/unrelated), so
    # nothing on this surface proves the role and the pane is
    # respawned exactly as before INFRA-216 W1.
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    first = await owner.ensure()
    port.set_processes(
        first.lower.surface_uuid,
        ["zsh", "hermes", "uv", "hermes-orchestrator", "git"],
        command=None,
    )

    recovered = await owner.ensure()

    assert recovered.outcome == "recovered"
    assert recovered.respawned == (LOWER_ROLE,)
    assert port.respawns[-1] == (first.lower, HERMES_COMMAND)
    assert len(port.created) == 1
    assert len(port.workspaces[first.workspace_uuid].panes) == 2


# ---------------------------------------------------------------------------
# Sol L2 (9cbe7613): one exclusive ownership fence for every mutator.
# ---------------------------------------------------------------------------

from hermes_orchestrator.runtime import (  # noqa: E402
    DaemonAlreadyRunning,
    acquire_workspace_fence,
)


def test_manual_ensure_refuses_while_the_fence_is_held(
    configured_repo: tuple[Path, Path], cli_port: FakeWorkspacePort
) -> None:
    _, state_dir = configured_repo
    fence = acquire_workspace_fence(state_dir)
    try:
        exit_code, output = invoke(
            cli_arguments(configured_repo, "ensure", "--name", "fenced")
        )
    finally:
        fence.release()

    assert exit_code == 1
    payload = json.loads(output)
    assert payload["error"] == "workspace lifecycle fence is held"
    # Zero binding/cmux effects on refusal.
    assert cli_port.created == []
    assert cli_port.closed == []
    assert cli_port.respawns == []
    assert cli_port.workspaces == {}


def test_manual_smoke_refuses_while_the_fence_is_held(
    configured_repo: tuple[Path, Path], cli_port: FakeWorkspacePort
) -> None:
    _, state_dir = configured_repo
    fence = acquire_workspace_fence(state_dir)
    try:
        exit_code, output = invoke(
            cli_arguments(
                configured_repo,
                "smoke",
                "--name",
                "fenced-smoke",
                "--settle-seconds",
                "0",
            )
        )
    finally:
        fence.release()

    assert exit_code == 1
    assert (
        json.loads(output)["error"] == "workspace lifecycle fence is held"
    )
    assert cli_port.created == []


def test_temp_state_smoke_stays_permitted_under_a_foreign_fence(
    configured_repo: tuple[Path, Path],
    cli_port: FakeWorkspacePort,
    tmp_path: Path,
) -> None:
    # The production state dir's fence is held (the daemon runs), but
    # a smoke against its own isolated state dir takes that isolated
    # dir's own fence and proceeds: it cannot address production
    # bindings at all.
    production_state = tmp_path / "production-state"
    fence = acquire_workspace_fence(production_state)
    try:
        exit_code, output = invoke(
            cli_arguments(
                configured_repo,
                "smoke",
                "--name",
                "temp-state",
                "--settle-seconds",
                "0",
            )
        )
    finally:
        fence.release()

    assert exit_code == 0
    assert json.loads(output)["passed"] is True


def test_two_simultaneous_mutators_yield_exactly_one_owner(
    tmp_path: Path,
) -> None:
    first = acquire_workspace_fence(tmp_path / "state")
    try:
        with pytest.raises(DaemonAlreadyRunning):
            acquire_workspace_fence(tmp_path / "state")
    finally:
        first.release()


def test_fence_transfers_deterministically_after_release(
    tmp_path: Path,
) -> None:
    # flock releases on process death; release() is the in-process
    # analog. The next acquirer becomes the one owner immediately.
    first = acquire_workspace_fence(tmp_path / "state")
    first.release()
    second = acquire_workspace_fence(tmp_path / "state")
    try:
        with pytest.raises(DaemonAlreadyRunning):
            acquire_workspace_fence(tmp_path / "state")
    finally:
        second.release()


# ---------------------------------------------------------------------------
# Sol packet 21a9edaf: namespaced ownership tokens — an isolated state
# directory can never claim or close another directory's workspaces.
# ---------------------------------------------------------------------------


def _lifecycle_for(
    port: FakeWorkspacePort,
    database: Database,
    state_dir: Path,
    name: str = "orchestrator",
) -> tuple[OrchestratorWorkspaceLifecycle, CmuxSurfaceBindings]:
    bindings_for = CmuxSurfaceBindings(
        database=database, events=EventStore(database)
    )
    return (
        OrchestratorWorkspaceLifecycle(
            port=port,
            bindings=bindings_for,
            repo_root=REPO_ROOT,
            state_dir=state_dir,
            name=name,
            lineage=port,
        ),
        bindings_for,
    )


@pytest.mark.asyncio
async def test_isolated_default_smoke_leaves_production_untouched(
    tmp_path: Path,
) -> None:
    # Sol's defect scenario, all defaults: production and the isolated
    # smoke share one cmux and both use --name orchestrator. The
    # namespace (canonical state dir digest) keeps the production
    # workspace and binding invisible to the smoke.
    port = FakeWorkspacePort()
    production_db = Database.open(tmp_path / "production.db")
    isolated_db = Database.open(tmp_path / "isolated.db")
    try:
        production, production_bindings = _lifecycle_for(
            port, production_db, tmp_path / "production-state"
        )
        production_state = await production.ensure()

        isolated, _ = _lifecycle_for(
            port, isolated_db, tmp_path / "isolated-state"
        )
        evidence = await run_smoke(OrchestratorWorkspaceOwner(isolated))

        assert evidence["passed"] is True
        assert production_state.workspace_uuid in port.workspaces
        binding = production_bindings.active_orchestrator()
        assert binding is not None
        assert binding.workspace_uuid == production_state.workspace_uuid
        assert binding.state == "active"
        assert production_state.workspace_uuid not in port.closed
        assert (
            production_state.workspace_uuid
            in evidence["preexisting"]["workspaces"]
        )
        assert evidence["preexisting"]["survived_untouched"] is True
    finally:
        production_db.close()
        isolated_db.close()


@pytest.mark.asyncio
async def test_two_state_dirs_same_name_touch_only_their_own_workspaces(
    tmp_path: Path,
) -> None:
    port = FakeWorkspacePort()
    db_a = Database.open(tmp_path / "a.db")
    db_b = Database.open(tmp_path / "b.db")
    try:
        side_a, _ = _lifecycle_for(port, db_a, tmp_path / "state-a", "orch")
        side_b, _ = _lifecycle_for(port, db_b, tmp_path / "state-b", "orch")
        state_a = await side_a.ensure()
        state_b = await side_b.ensure()
        assert state_a.workspace_uuid != state_b.workspace_uuid
        assert len(port.workspaces) == 2

        # A recovers only its own pane; B's workspace is untouched.
        port.kill_process(state_a.lower.surface_uuid)
        recovered = await side_a.ensure()
        assert recovered.outcome == "recovered"
        assert recovered.workspace_uuid == state_a.workspace_uuid
        adopted_b = await side_b.ensure()
        assert adopted_b.outcome == "adopted"

        # B tears down only its own exact workspace.
        closed = await side_b.close()
        assert closed == (state_b.workspace_uuid,)
        assert state_a.workspace_uuid in port.workspaces
        assert state_b.workspace_uuid not in port.workspaces
    finally:
        db_a.close()
        db_b.close()


@pytest.mark.asyncio
async def test_orphan_cleanup_ignores_foreign_namespace_markers(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    foreign = port.seed_workspace(
        "Orchestrator [hermes-orch:abababababab:orch]"
    )
    own_orphan = port.seed_workspace(f"Orchestrator {MARKER}")
    owner = lifecycle(port, bindings)

    state = await owner.ensure()

    assert own_orphan in port.closed
    assert foreign not in port.closed
    assert foreign in port.workspaces
    assert state.outcome == "created"


@pytest.mark.asyncio
async def test_legacy_binding_migrates_and_foreign_legacy_is_refused(
    tmp_path: Path,
) -> None:
    port = FakeWorkspacePort()
    owning_db = Database.open(tmp_path / "owning.db")
    isolated_db = Database.open(tmp_path / "isolated.db")
    try:
        # A legacy production workspace, bound in ITS OWN database.
        upper, _lower = await port.create_two_pane_workspace(
            title=f"Orchestrator {LEGACY_MARKER}",
            cwd=REPO_ROOT,
            upper_command=(
                "uv run hermes-orchestrator --repo-root /repo/orchestrator "
                f"--state-dir {tmp_path}/owning-state dashboard "
                "--interval 10"
            ),
            lower_command=HERMES_COMMAND,
        )
        owning, owning_bindings = _lifecycle_for(
            port, owning_db, tmp_path / "owning-state", "orch"
        )
        legacy_binding = owning_bindings.bind_orchestrator(upper)

        # An isolated database sees the legacy marker but does not own
        # it: refused for adoption AND cleanup, visibly, never closed.
        isolated, _ = _lifecycle_for(
            port, isolated_db, tmp_path / "isolated-state", "orch"
        )
        isolated_state = await isolated.ensure()
        assert upper.workspace_uuid in isolated_state.ignored_legacy
        assert upper.workspace_uuid not in port.closed
        assert isolated_state.workspace_uuid != upper.workspace_uuid

        # The owning database migrates deterministically: renamed to
        # the namespaced token, journaled through replace(). INFRA-287
        # correction (Reviewer packet 2 of correction d708e19c):
        # ``bind_orchestrator(upper)`` above left ``session_id`` NULL
        # (a bound-before-INFRA-215 legacy row, exactly what this test
        # simulates) -- an unproven durable session, so the marker
        # migration's own successor binding STILL carries no durable
        # session, and this same ``ensure()`` call must go on to
        # reconcile it through the identical rebuild path a genuine
        # session mismatch uses: a brand-new workspace, under the
        # binding's next generation again, with the durable session
        # finally recorded.
        migrated = await owning.ensure()
        assert migrated.outcome == "identity_reconciled"
        assert migrated.workspace_uuid != upper.workspace_uuid
        assert upper.workspace_uuid not in port.workspaces
        assert migrated.generation == legacy_binding.generation + 2
        assert port.workspaces[migrated.workspace_uuid].title == (
            f"Orchestrator {owning.marker}"
        )
        assert owning_bindings.get(legacy_binding.binding_id).state == (
            "stale"
        )
        assert owning_bindings.get(migrated.binding_id).session_id == "orch"
        assert migrated.ignored_legacy == ()
        # Idempotent: the next ensure has nothing left to reconcile --
        # the durable session is now proven and the actual title agrees
        # exactly with the configured one.
        again = await owning.ensure()
        assert again.outcome in ("adopted", "recovered")
        assert again.generation == migrated.generation
        assert again.workspace_uuid == migrated.workspace_uuid
    finally:
        owning_db.close()
        isolated_db.close()


# ---------------------------------------------------------------------------
# INFRA-287 correction (Reviewer correction d708e19c, two packets): exact
# title proof (never a whitespace-delimited SUBSTRING match) and a missing
# durable session treated as unproven identity requiring reconciliation.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_title_only_suffix_change_reconciles_to_the_exact_title(
    bindings: CmuxSurfaceBindings,
) -> None:
    """Reviewer packet 1: ``_identity_matches`` used to prove title
    agreement with ``find_workspace_uuids`` -- a whitespace-delimited-
    boundary SUBSTRING search, not exact equality. Create under
    "Harness Architecture Coordinator", then reconfigure to just
    "Coordinator" (a suffix of the prior title, sharing a whitespace
    boundary right where "Harness Architecture " ends): the old code
    read this as an already-matching identity (the short new composed
    text sits right after a space in the longer live title) and never
    reconciled. The actual resulting title must equal EXACTLY the new
    composed text."""

    port = FakeWorkspacePort()
    long_owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Harness Architecture Coordinator",
        lineage=port,
    )
    created = await long_owner.ensure()
    assert created.outcome == "created"
    assert port.workspaces[created.workspace_uuid].title == (
        f"Harness Architecture Coordinator {long_owner.marker}"
    )

    short_owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Coordinator",
        lineage=port,
    )
    reconciled = await short_owner.ensure()

    assert reconciled.outcome == "adopted"
    assert reconciled.generation == created.generation
    assert reconciled.workspace_uuid == created.workspace_uuid
    assert port.closed == []
    assert port.respawns == []
    assert port.workspaces[reconciled.workspace_uuid].title == (
        f"Coordinator {short_owner.marker}"
    )
    assert reconciled.payload()["workspace_identity"]["title"] == "Coordinator"

    # Idempotent: a second ensure under the SAME (shortened) configured
    # title never rebuilds a second time.
    again = await short_owner.ensure()
    assert again.outcome in ("adopted", "recovered")
    assert again.generation == reconciled.generation
    assert again.workspace_uuid == reconciled.workspace_uuid


@pytest.mark.asyncio
async def test_title_only_prefix_change_the_other_direction_also_reconciles(
    bindings: CmuxSurfaceBindings,
) -> None:
    """The reverse of the above: lengthening the title (the prior
    title is a prefix of the new one, up to the marker) must also
    reconcile to the exact new title -- exact-equality proof holds
    both ways, not merely in the direction the reviewer reproduced."""

    port = FakeWorkspacePort()
    short_owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Coordinator",
        lineage=port,
    )
    created = await short_owner.ensure()
    assert created.outcome == "created"

    long_owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Harness Architecture Coordinator",
        lineage=port,
    )
    reconciled = await long_owner.ensure()

    assert reconciled.outcome == "adopted"
    assert reconciled.generation == created.generation
    assert reconciled.workspace_uuid == created.workspace_uuid
    assert port.closed == []
    assert port.respawns == []
    assert port.workspaces[reconciled.workspace_uuid].title == (
        f"Harness Architecture Coordinator {long_owner.marker}"
    )
    assert (
        reconciled.payload()["workspace_identity"]["title"]
        == "Harness Architecture Coordinator"
    )

    again = await long_owner.ensure()
    assert again.outcome in ("adopted", "recovered")
    assert again.generation == reconciled.generation
    assert again.workspace_uuid == reconciled.workspace_uuid


@pytest.mark.asyncio
async def test_missing_durable_session_is_reconciled_not_silently_adopted(
    database: Database, bindings: CmuxSurfaceBindings
) -> None:
    """Reviewer packet 2: an ACTIVE legacy binding whose ``session_id``
    was never durably recorded (``NULL`` -- e.g. a bound-before-
    INFRA-215 row, seeded here directly in ``cmux_surface_bindings``,
    exactly as the reviewer's reproduction did, with no package
    binding and no provider-session receipt) is UNPROVEN identity --
    never adopted as though the request's session already agreed with
    it. A session-only ``ensure()`` must reconcile it through the same
    supported rebuild path a genuine session mismatch uses: the
    durable binding ends up actually carrying the newly configured
    session, the lower pane runs that session's command, and
    generation ownership advances to the rebuilt binding."""

    port = FakeWorkspacePort()
    upper, _lower = await port.create_two_pane_workspace(
        title=f"Orchestrator {MARKER}",
        cwd=REPO_ROOT,
        upper_command=DASHBOARD_COMMAND,
        lower_command=HERMES_COMMAND,
    )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO cmux_surface_bindings("
            "binding_id, role, project_key, cell_id, session_id, "
            "profile_alias, workspace_uuid, surface_uuid, generation, "
            "state, lane_role, created_at, updated_at) VALUES ("
            "'legacy-orch-null-session', 'orchestrator', NULL, NULL, "
            "NULL, NULL, ?, ?, 1, 'active', 'development', ?, ?)",
            (
                upper.workspace_uuid,
                upper.surface_uuid,
                "2020-01-01T00:00:00+00:00",
                "2020-01-01T00:00:00+00:00",
            ),
        )

    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        session_name="new-session",
        lineage=port,
    )

    reconciled = await owner.ensure()

    assert reconciled.outcome == "identity_reconciled"
    assert reconciled.generation == 2
    assert reconciled.workspace_uuid != upper.workspace_uuid
    assert upper.workspace_uuid not in port.workspaces
    durable = bindings.get(reconciled.binding_id)
    assert durable.session_id == "new-session"
    assert port.created[-1]["lower_command"] == hermes_pane_command(
        "new-session"
    )
    assert reconciled.payload()["workspace_identity"] == {
        "name": "orch",
        "session_name": "new-session",
        "title": "Orchestrator",
    }

    # Idempotent: repeating ensure with the SAME configured identity
    # never rebuilds a second time -- the durable session is now
    # proven.
    again = await owner.ensure()
    assert again.outcome in ("adopted", "recovered")
    assert again.generation == reconciled.generation
    assert again.workspace_uuid == reconciled.workspace_uuid


@pytest.mark.asyncio
async def test_smoke_evidence_proves_preexisting_workspaces_survive(
    tmp_path: Path,
) -> None:
    # Sol test 5's receipt schema: the evidence records the identities
    # that pre-existed on the shared cmux and that isolated teardown
    # left every one of them alive.
    port = FakeWorkspacePort()
    production = port.seed_workspace("Orchestrator")
    legacy = port.seed_workspace(f"Old seat {LEGACY_MARKER}")
    smoke_db = Database.open(tmp_path / "smoke.db")
    try:
        smoke_lifecycle, _ = _lifecycle_for(
            port, smoke_db, tmp_path / "smoke-state", "orch"
        )
        evidence = await run_smoke(
            OrchestratorWorkspaceOwner(smoke_lifecycle)
        )
    finally:
        smoke_db.close()

    assert evidence["passed"] is True
    pre = evidence["preexisting"]
    assert production in pre["workspaces"]
    assert legacy in pre["workspaces"]
    assert pre["legacy_marker_workspaces"] == [legacy]
    assert pre["survived_untouched"] is True
    assert production in port.workspaces
    assert legacy in port.workspaces

    # The clause is mandatory: a receipt claiming a disturbed
    # pre-existing workspace fails the smoke.
    import copy

    broken = copy.deepcopy(evidence)
    broken["preexisting"]["survived_untouched"] = False
    assert smoke_passed(broken) is False


@pytest.mark.asyncio
async def test_acknowledgement_retries_until_the_provider_session_appears(
    bindings: CmuxSurfaceBindings, provider_sessions: ProviderSessionReceipts
) -> None:
    """INFRA-215 Slice A canary finding (smoke 20260907T191618): the Hermes
    session row appears shortly AFTER the pane command is typed, so a single
    immediate lookup misses it. The lifecycle re-asks within a bounded window
    and records the receipt once a genuine reference appears; an acknowledger
    that never answers records nothing after the bound."""

    calls: list[str] = []

    async def _late(session_name: str) -> str | None:
        calls.append(session_name)
        return "prov-observed-late" if len(calls) >= 3 else None

    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package=_package(model="gpt-5.6-sol"),
        provider_sessions=provider_sessions,
        session_acknowledger=_late,
        acknowledge_attempts=5,
        acknowledge_delay=0.0,
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
    )
    state = await owner.ensure()
    assert state.outcome == "created"
    assert len(calls) == 3
    [receipt] = provider_sessions.for_seat("orch", state.generation)
    assert receipt.session_ref == "prov-observed-late"

    never: list[str] = []

    async def _never(session_name: str) -> str | None:
        never.append(session_name)
        return None

    port2 = FakeWorkspacePort()
    owner2 = OrchestratorWorkspaceLifecycle(
        port=port2,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch2",
        title="Orchestrator 2",
        lineage=port2,
        package=_package(model="gpt-5.6-sol"),
        provider_sessions=provider_sessions,
        session_acknowledger=_never,
        acknowledge_attempts=4,
        acknowledge_delay=0.0,
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
    )
    state2 = await owner2.ensure()
    assert len(never) == 4
    assert provider_sessions.for_seat("orch2", state2.generation) == []


@pytest.mark.asyncio
async def test_acknowledgement_retry_sleeps_exactly_between_attempts(
    bindings: CmuxSurfaceBindings, provider_sessions: ProviderSessionReceipts
) -> None:
    """Causal timing/count proof: with N attempts and delay D the lifecycle
    asks N times and sleeps exactly N-1 times for D through the injected
    sleeper (never the real clock); the fast default is one attempt and no
    sleep at all."""

    asked: list[str] = []
    slept: list[float] = []

    async def _none(session_name: str) -> str | None:
        asked.append(session_name)
        return None

    async def _sleeper(seconds: float) -> None:
        slept.append(seconds)

    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        lineage=port,
        package=_package(model="gpt-5.6-sol"),
        provider_sessions=provider_sessions,
        session_acknowledger=_none,
        acknowledge_attempts=3,
        acknowledge_delay=1.5,
        acknowledge_sleep=_sleeper,
    )
    await owner.ensure()
    assert len(asked) == 3
    assert slept == [1.5, 1.5]

    asked.clear()
    slept.clear()
    port2 = FakeWorkspacePort()
    default = OrchestratorWorkspaceLifecycle(
        port=port2,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch2",
        title="Orchestrator 2",
        lineage=port2,
        package=_package(model="gpt-5.6-sol"),
        provider_sessions=provider_sessions,
        session_acknowledger=_none,
        acknowledge_sleep=_sleeper,
    )
    await default.ensure()
    assert len(asked) == 1
    assert slept == []


@pytest.mark.asyncio
async def test_missing_title_defers_without_interrupting_and_next_tick_recovers(
    bindings: CmuxSurfaceBindings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceOwner(lifecycle(port, bindings))
    created = await owner.start()
    assert created is not None
    original = port.workspace_title

    async def missing(workspace_uuid: str) -> str | None:
        return None

    monkeypatch.setattr(port, "workspace_title", missing)
    for _ in range(2):
        assert await owner.tick() is None
        assert "title unavailable" in (owner.last_error or "")
        assert bindings.active_orchestrator().binding_id == created.binding_id
    assert port.closed == []
    assert port.respawns == []
    assert len(port.created) == 1
    monkeypatch.setattr(port, "workspace_title", original)
    recovered = await owner.tick()
    assert recovered is not None
    assert recovered.workspace_uuid == created.workspace_uuid
    assert recovered.generation == created.generation
    assert owner.last_error is None


@pytest.mark.asyncio
async def test_title_drift_preserves_running_tool_child_and_logs_mismatch(
    bindings: CmuxSurfaceBindings, caplog: pytest.LogCaptureFixture,
) -> None:
    port = FakeWorkspacePort()
    owner = lifecycle(port, bindings)
    created = await owner.ensure()
    port.workspaces[created.workspace_uuid].title = "Coordinator (busy)"
    port.set_processes(created.lower.surface_uuid, ["zsh", "python", "python"],
                       command=LOWER_WRAPPED)
    pids = list(port._pane(created.lower.surface_uuid).pids)
    recovered = await owner.ensure()
    assert recovered.binding_id == created.binding_id
    assert port._pane(created.lower.surface_uuid).pids == pids
    assert port.closed == []
    assert port.respawns == []
    assert port.workspaces[created.workspace_uuid].title == f"Orchestrator {MARKER}"
    assert "Coordinator (busy)" in caplog.text
    assert f"Orchestrator {MARKER}" in caplog.text


@pytest.mark.asyncio
async def test_unconfirmed_title_repair_defers_without_rebuilding(
    bindings: CmuxSurfaceBindings, monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceOwner(lifecycle(port, bindings))
    created = await owner.start()
    port.workspaces[created.workspace_uuid].title = "Changed title"

    async def ignored(workspace_uuid: str, title: str) -> None:
        pass

    monkeypatch.setattr(port, "rename_workspace", ignored)
    assert await owner.tick() is None
    assert "title repair unconfirmed" in owner.last_error
    assert port.closed == []
    assert port.respawns == []
    assert bindings.active_orchestrator().binding_id == created.binding_id


# ---------------------------------------------------------------------------
# INFRA-393/395 "Coordinator on the claude-code runtime": per-runtime pane
# composers, the ps-shaped role proof, adopt-binding, and the claude-code
# launch marker.
# ---------------------------------------------------------------------------

import shlex as _shlex  # noqa: E402

from hermes_orchestrator.cmux import (  # noqa: E402
    AUTO_COMPACT_WINDOW_ENV,
    RESPAWN_COMMAND_MAX_LENGTH,
    CmuxUnavailable,
    RespawnCommandRefused,
    validate_respawn_command,
)
from hermes_orchestrator.cmux_surfaces import CmuxBindingConflict  # noqa: E402
from hermes_orchestrator.orchestrator_workspace import (  # noqa: E402
    DEFAULT_COORDINATOR_KICKOFF,
    AdoptBindingResult,
    ComposedPaneCommand,
    argv_matches_expectation,
    claude_coordinator_pane_command,
    compose_pane_command,
)

SHIPPED_COORDINATOR_PROMPT = (
    Path(__file__).resolve().parents[1] / "prompts" / "claude-coordinator.md"
)
PROFILE_DIRS = {"max-a": Path("/Users/op/.claude-max-a")}


# The ``--settings`` argument cmux's ``CMUX_CLAUDE_WRAPPER_SHIM``
# injects ahead of every flag the launcher typed. Its JSON VALUE
# contains spaces, so on an unquoted ``ps`` line it splits into many
# BARE tokens sitting between argv[0] and ``--name`` (critique C-A).
CMUX_SHIM_SETTINGS = (
    '{"preferredNotifChannel":"x","hooks":{"Stop":[{"hooks":[{"type":'
    '"command","command":"cmux hooks feed --source claude","timeout":125}]}]}}'
)


def ps_shaped(command: str, *, cmux_shim: bool = False) -> str:
    """What ``ps -o command=`` prints for the process a shell launches
    from the typed ``command``: the argv joined by single spaces with
    NO quoting, control characters escaped (a newline inside one
    argument prints as the four characters ``\\012``).

    ``cmux_shim=True`` is the shape a cmux-launched Claude pane really
    has on this host: the wrapper shim's ``--settings <JSON containing
    spaces>`` inserted directly after argv[0]."""

    tokens = _shlex.split(command)
    if tokens and tokens[0] == "env":
        # ``env NAME=value ... utility args`` execs the utility: the
        # process ps observes is the utility itself.
        tokens = tokens[1:]
        while tokens and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[0]):
            tokens = tokens[1:]
    if cmux_shim and tokens:
        tokens = [tokens[0], "--settings", CMUX_SHIM_SETTINGS, *tokens[1:]]
    return " ".join(token.replace("\n", "\\012") for token in tokens)


@dataclass
class ValidatingWorkspacePort(FakeWorkspacePort):
    """``FakeWorkspacePort`` plus the two things the production cmux
    adapter and the production process table do that the plain fake
    does not: every pane/respawn command passes the REAL
    ``validate_respawn_command`` (``CmuxCliAdapter`` calls exactly this
    and raises ``RespawnCommandRefused``), and the process table shows
    each launched command as ``ps`` prints it (:func:`ps_shaped`), not
    as it was typed. ``fail_creates`` injects a crash at the create
    boundary (after any close, before any pane exists); ``cmux_shim``
    prints the pane the way cmux's wrapper shim really launches it."""

    fail_creates: int = 0
    cmux_shim: bool = False

    async def create_console_workspace(  # type: ignore[override]
        self, *, lower_command: str, **kwargs: Any
    ) -> tuple[CmuxSurfaceRef, CmuxSurfaceRef]:
        validate_respawn_command(lower_command, what="a pane command")
        if self.fail_creates > 0:
            self.fail_creates -= 1
            raise CmuxUnavailable("injected crash at workspace create")
        upper, lower = await super().create_console_workspace(
            lower_command=lower_command, **kwargs
        )
        self._pane(lower.surface_uuid).command = ps_shaped(
            lower_command, cmux_shim=self.cmux_shim
        )
        return upper, lower

    async def respawn_surface(self, ref: CmuxSurfaceRef, command: str) -> None:
        validate_respawn_command(command, what="a respawn command")
        await super().respawn_surface(ref, command)
        pane = self._pane(ref.surface_uuid)
        pane.command = ps_shaped(command, cmux_shim=self.cmux_shim)
        pane.processes = ["zsh", pane.command.split()[0]]
        self._assign_pids(pane)


@dataclass
class SurvivingWrapperPort(ValidatingWorkspacePort):
    """``ValidatingWorkspacePort`` that can print rows the plain fake
    cannot: a pane whose WRAPPER shell still carries the launch string
    in argv after the ``claude`` process itself is gone, and arbitrary
    extra descendants under a live pane (a sub-agent child line).

    ``wrapper_shell`` only takes effect while the pane is dead
    (``pane.command is None``), so a respawn restores the ordinary
    shape by itself.
    """

    wrapper_shell: dict[str, str] = field(default_factory=dict)
    wrapper_children: dict[str, list[str]] = field(default_factory=dict)
    extra_children: dict[str, list[str]] = field(default_factory=dict)

    def process_table(self) -> tuple[ProcessRecord, ...]:
        records = list(super().process_table())
        for workspace in self.workspaces.values():
            for pane in workspace.panes:
                if pane.vanished or not pane.pids:
                    continue
                anchor_pid = pane.pids[0]
                dead = pane.command is None
                shell = self.wrapper_shell.get(pane.surface_uuid)
                if dead and shell is not None:
                    records = [
                        ProcessRecord(
                            pid=row.pid, ppid=row.ppid, command=shell
                        )
                        if row.pid == anchor_pid
                        else row
                        for row in records
                    ]
                extra = list(self.extra_children.get(pane.surface_uuid, ()))
                if dead:
                    extra += self.wrapper_children.get(pane.surface_uuid, ())
                for command in extra:
                    records.append(
                        ProcessRecord(
                            pid=self._next_pid(),
                            ppid=anchor_pid,
                            command=command,
                        )
                    )
        return tuple(records)


def _claude_package(
    tmp_path: Path,
    *,
    model: str = "claude-fable-5",
    instructions: str = "You are the Coordinator.",
    instructions_sha256: str | None = None,
    record_digest: bool = True,
    profile: str | None = "max-a",
    unattended: bool = False,
    content_hash: str = "b" * 64,
) -> LaunchPackage:
    import hashlib as _hashlib

    instructions_path = tmp_path / "instructions.md"
    instructions_path.write_text(instructions, encoding="utf-8")
    digest = (
        instructions_sha256
        if instructions_sha256 is not None
        else _hashlib.sha256(instructions.encode("utf-8")).hexdigest()
    )
    return LaunchPackage(
        content_hash=content_hash,
        role="orchestrator",
        runtime="claude-code",
        model=model,
        capabilities=("structured-control",),
        instructions_path=instructions_path,
        required_skills=(),
        optional_skills=(),
        goal="",
        provider=None,
        agents_path=None,
        package_id="claude-coordinator-v1",
        policy_hash="4" * 64,
        goal_sha256="5" * 64,
        instructions_sha256=digest if record_digest else None,
        profile=profile,
        unattended=unattended,
    )


def _claude_lifecycle(
    port: FakeWorkspacePort,
    bindings: CmuxSurfaceBindings,
    *,
    package: LaunchPackage | None,
    package_resolver: Callable[[int], LaunchPackage | None] | None = None,
    package_previewer: (
        Callable[[int | None], LaunchPackage | None] | None
    ) = None,
    profile_dirs: dict[str, Path] | None = None,
    provider_sessions: ProviderSessionReceipts | None = None,
    session_name: str = "harness-coordinator",
    auto_compact_window: int | None = None,
) -> OrchestratorWorkspaceLifecycle:
    directory = PROFILE_DIRS if profile_dirs is None else profile_dirs
    return OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        console_url=CONSOLE_URL,
        session_name=session_name,
        lineage=port,
        package=package,
        package_resolver=package_resolver,
        package_previewer=package_previewer,
        profile_config_dirs=directory.__getitem__,
        provider_sessions=provider_sessions,
        software_revision="deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
        auto_compact_window=auto_compact_window,
    )


# --- the claude-code composer (pure; no state, no external effect) ----------


def test_claude_coordinator_pane_command_exact_composition(
    tmp_path: Path,
) -> None:
    package = _claude_package(tmp_path)

    composed = claude_coordinator_pane_command(
        package,
        "harness-coordinator",
        "start working",
        config_dir=Path("/Users/op/.claude-max-a"),
    )

    assert composed == ComposedPaneCommand(
        command=(
            "claude --name harness-coordinator --model claude-fable-5 "
            f"--append-system-prompt-file {package.instructions_path} "
            "'start working'"
        ),
        env={"CLAUDE_CONFIG_DIR": "/Users/op/.claude-max-a"},
    )
    # No secret/ambient leakage: exactly one env key, ever.
    assert set(composed.env) == {"CLAUDE_CONFIG_DIR"}


def test_claude_coordinator_pane_command_never_carries_an_mcp_flag(
    tmp_path: Path,
) -> None:
    """INFRA-556 Token S4: the worker seat's ``worker_strict_mcp_config``
    policy is threaded onto ``cmux_surfaces.classic_channel_command``
    only -- this function takes no ``settings``/policy argument at all,
    so it is structurally impossible for that flag (or any future one)
    to add ``--mcp-config``/``--strict-mcp-config`` here. The
    Coordinator's Notion access, whatever it is, comes from its own
    profile, never a Harness-generated MCP config."""

    package = _claude_package(tmp_path)

    composed = claude_coordinator_pane_command(
        package,
        "harness-coordinator",
        "start working",
        config_dir=Path("/Users/op/.claude-max-a"),
    )

    assert "--mcp-config" not in composed.command
    assert "--strict-mcp-config" not in composed.command


def test_claude_coordinator_pane_command_with_no_ceiling_is_byte_identical(
    tmp_path: Path,
) -> None:
    """INFRA-553 Token S1, flag off (the default): omitting
    ``auto_compact_window`` -- exactly what every caller did before
    this ticket -- composes the identical command and env
    ``test_claude_coordinator_pane_command_exact_composition`` already
    pins. Passing ``auto_compact_window=None`` explicitly must be the
    same call, since that is what ``coordinator_context_ceiling=False``
    threads in production."""

    package = _claude_package(tmp_path)

    without_kwarg = claude_coordinator_pane_command(
        package,
        "harness-coordinator",
        "start working",
        config_dir=Path("/Users/op/.claude-max-a"),
    )
    with_none = claude_coordinator_pane_command(
        package,
        "harness-coordinator",
        "start working",
        config_dir=Path("/Users/op/.claude-max-a"),
        auto_compact_window=None,
    )

    assert without_kwarg == with_none
    assert set(without_kwarg.env) == {"CLAUDE_CONFIG_DIR"}
    assert AUTO_COMPACT_WINDOW_ENV not in without_kwarg.env


def test_claude_coordinator_pane_command_with_ceiling_carries_the_env(
    tmp_path: Path,
) -> None:
    """INFRA-553 Token S1, flag on: the Coordinator's separate pane
    composer (``orchestrator_workspace.py``, not
    ``cmux_surfaces.CmuxLeadSeater``) grows the same
    ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` env key INFRA-436 already gives
    the Builder, closing the documented Coordinator gap. The command
    text itself is untouched -- only ``env`` carries the ceiling."""

    package = _claude_package(tmp_path)

    composed = claude_coordinator_pane_command(
        package,
        "harness-coordinator",
        "start working",
        config_dir=Path("/Users/op/.claude-max-a"),
        auto_compact_window=200_000,
    )

    assert composed.env == {
        "CLAUDE_CONFIG_DIR": "/Users/op/.claude-max-a",
        AUTO_COMPACT_WINDOW_ENV: "200000",
    }
    assert composed.command == (
        "claude --name harness-coordinator --model claude-fable-5 "
        f"--append-system-prompt-file {package.instructions_path} "
        "'start working'"
    )


def test_claude_coordinator_pane_command_ceiling_zero_composes_nothing(
    tmp_path: Path,
) -> None:
    """A ceiling of ``0`` is this codebase's spelling for "off"
    (``auto_compact_window_token(0) is None``, per ``cmux.py``). The
    Coordinator composer reuses that exact grammar rather than
    inventing its own, so ``0`` here behaves the same as omitting the
    argument."""

    package = _claude_package(tmp_path)

    composed = claude_coordinator_pane_command(
        package,
        "harness-coordinator",
        "start working",
        config_dir=Path("/Users/op/.claude-max-a"),
        auto_compact_window=0,
    )

    assert set(composed.env) == {"CLAUDE_CONFIG_DIR"}


def test_compose_pane_command_threads_auto_compact_window_for_claude_code(
    tmp_path: Path,
) -> None:
    """The ``compose_pane_command`` dispatcher -- the entry point
    ``runtime.py``/``cli.py`` actually call -- forwards
    ``auto_compact_window`` through to the claude-code branch."""

    package = _claude_package(tmp_path)

    composed = compose_pane_command(
        "claude-code",
        session_name="orch",
        package=package,
        kickoff="go",
        profile_config_dir=Path("/x/.claude"),
        auto_compact_window=160_000,
    )

    assert composed.env == {
        "CLAUDE_CONFIG_DIR": "/x/.claude",
        AUTO_COMPACT_WINDOW_ENV: "160000",
    }


def test_compose_pane_command_hermes_ignores_auto_compact_window() -> None:
    """The hermes branch of the dispatcher never reads
    ``auto_compact_window`` -- the Coordinator's ceiling flag only
    reaches the claude-code runtime, and a value passed alongside a
    hermes package changes nothing."""

    composed = compose_pane_command(
        "hermes",
        session_name="orch",
        package=None,
        auto_compact_window=160_000,
    )

    assert composed == ComposedPaneCommand(command=HERMES_COMMAND, env={})


def test_the_shipped_prompt_composes_a_command_the_real_port_accepts(
    tmp_path: Path,
) -> None:
    """Critique C1: with the SHIPPED ``prompts/claude-coordinator.md``
    (about 20k characters over 400 lines) the composed command is one
    bounded printable line the real ``validate_respawn_command``
    accepts, because the prompt travels by path and is never in argv."""

    prompt = SHIPPED_COORDINATOR_PROMPT.read_text(encoding="utf-8")
    assert len(prompt) > RESPAWN_COMMAND_MAX_LENGTH
    assert "\n" in prompt and "'" in prompt
    package = _claude_package(tmp_path, instructions=prompt, unattended=True)

    composed = compose_pane_command(
        "claude-code",
        session_name="harness-architecture-coordinator",
        package=package,
        profile_config_dir=Path("/Users/op/.claude-max-a"),
    )

    assert validate_respawn_command(composed.command) == composed.command
    assert len(composed.command) < 600
    assert "\n" not in composed.command
    assert "standing loop" in composed.command  # the kickoff, and only it
    assert prompt[:40] not in composed.command
    assert _shlex.split(composed.command)[-1] == DEFAULT_COORDINATOR_KICKOFF


def _coordinator_card_intents() -> dict[str, set[str]]:
    """The ``hermes-command`` intents the shipped Coordinator contract's
    generated command card (INFRA-545) catalogues, each with its field
    names (``[x]`` optional, ``x=a|b`` a literal choice)."""

    from hermes_orchestrator.capabilities import card_of

    card = card_of(SHIPPED_COORDINATOR_PROMPT.read_text(encoding="utf-8"))
    assert card is not None, "the Coordinator contract must carry its card"
    catalogue = card.split("\nIntents:", 1)[1]
    intents: dict[str, set[str]] = {}
    pattern = r"^- [RW] `([a-z_]+)(?: \{([^}]*)\})?`"
    for match in re.finditer(pattern, catalogue, re.M):
        fields = {
            re.sub(r"=.*$", "", word.strip("[]"))
            for word in (match.group(2) or "").split()
        }
        intents[match.group(1)] = fields
    return intents


def test_the_shipped_prompt_tells_the_coordinator_to_ack_each_wake() -> None:
    """Critique I-A: `pending_wakes` returns the same rows until they
    are marked delivered, so a prompt that never names `ack_wake`
    leaves the durable wake ledger growing unacknowledged from the
    first unmanaged pass.

    Critique 3 I-2: naming the call in prose is not enough -- each of
    the two inbox reads and their three closeouts must also be
    catalogued with the payload the code actually accepts. INFRA-545:
    that catalogue is now the generated command card."""

    prompt = SHIPPED_COORDINATOR_PROMPT.read_text(encoding="utf-8")
    intents = _coordinator_card_intents()
    for intent in (
        "pending_instructions",
        "fetch_instruction",
        "instruction_disposition",
        "pending_wakes",
        "ack_wake",
    ):
        assert intent in intents, intent

    # The exact field names ``hermes_tools`` accepts, verbatim.
    assert intents["ack_wake"] == {"wake_id", "consumer"}
    assert "operation_id" in intents["fetch_instruction"]
    # ``consumer`` is optional -- ``wake_id`` alone suffices.
    assert "`wake_id` -- `consumer` is optional" in prompt
    # Ack timing stays after-the-fact.
    assert "only AFTER you have acted on it" in prompt


def test_every_intent_the_shipped_prompt_catalogues_is_registered() -> None:
    """Critique 3 I-2: the card is the Coordinator's only catalogue of
    authorized calls, so an entry naming an intent ``hermes_tools`` does
    not register would instruct a command that can only ever refuse to
    parse. Hold the catalogue against the real registry."""

    from hermes_orchestrator.hermes_tools import _ALLOWED_INTENTS

    catalogued = set(_coordinator_card_intents())

    assert catalogued, "the prompt must catalogue its hermes-command intents"
    assert catalogued <= set(_ALLOWED_INTENTS), sorted(
        catalogued - set(_ALLOWED_INTENTS)
    )
    assert {"pending_wakes", "ack_wake", "pending_instructions"} <= catalogued


def test_every_field_the_shipped_prompt_catalogues_is_a_real_command_field() -> None:
    """INFRA-399: every field name is copied verbatim from ``hermes_tools``
    and an unrecognized field makes the whole command refuse to parse
    (``extra="forbid"``). Hold each catalogued field against the command
    model the intent discriminates to."""

    import typing

    from hermes_orchestrator.hermes_tools import HermesCommand

    models = {
        typing.get_args(model.model_fields["intent"].annotation)[0]: model
        for model in typing.get_args(typing.get_args(HermesCommand)[0])
    }
    assert "queue_issue" in models and "reprioritize" in models

    prompt = SHIPPED_COORDINATOR_PROMPT.read_text(encoding="utf-8")
    documented = {
        intent: fields
        for intent, fields in _coordinator_card_intents().items()
        if intent in models
    }
    assert documented, "the prompt must catalogue its intent fields"
    for intent, keys in sorted(documented.items()):
        unknown = keys - set(models[intent].model_fields)
        assert not unknown, f"{intent} documents unknown field(s): {sorted(unknown)}"

    # INFRA-399: the requester handle is documented exactly where it is
    # accepted, and nowhere it is not.
    assert "requested_by" in documented["reprioritize"]
    assert "requested_by" not in documented["instruction_disposition"]
    assert "--requested-by coordinator" in prompt
    # No CLI form for it is catalogued, so the prompt must not name it.
    assert "--instruction-provenance" not in prompt


def test_the_default_kickoff_carries_no_quote_or_shell_metacharacter() -> None:
    """Critique C2: ``ps`` prints argv unquoted, so one apostrophe in
    the kickoff made every observed line untokenizable."""

    for character in "'\"`\\$&|<>()[]{}*?!#~\n\t":
        assert character not in DEFAULT_COORDINATOR_KICKOFF
    assert _shlex.split(ps_shaped(_shlex.quote(DEFAULT_COORDINATOR_KICKOFF)))


@pytest.mark.parametrize(
    "bad_kickoff",
    [
        "",
        "   ",
        "the launcher's read commands",
        'say "go"',
        "two\nlines",
        "-leading-option",
        "run $(id)",
        "a; b",
        "x" * 600,
    ],
)
def test_claude_coordinator_pane_command_refuses_an_unsafe_kickoff(
    tmp_path: Path, bad_kickoff: str
) -> None:
    package = _claude_package(tmp_path)

    with pytest.raises(WorkspaceRefused) as excinfo:
        claude_coordinator_pane_command(
            package, "orch", bad_kickoff, config_dir=Path("/x/.claude")
        )

    assert excinfo.value.reason == "coordinator_kickoff_invalid"


def test_skip_permissions_comes_only_from_the_frozen_package(
    tmp_path: Path,
) -> None:
    """Critique I5: the composer takes no ``unattended`` argument at
    all -- the flag is whatever the generation's package froze."""

    attended = claude_coordinator_pane_command(
        _claude_package(tmp_path, unattended=False),
        "orch",
        "go",
        config_dir=Path("/x/.claude"),
    )
    unattended = claude_coordinator_pane_command(
        _claude_package(tmp_path, unattended=True),
        "orch",
        "go",
        config_dir=Path("/x/.claude"),
    )

    assert "--dangerously-skip-permissions" not in attended.command
    tokens = unattended.command.split()
    assert tokens[tokens.index("--dangerously-skip-permissions") + 1] == "go"


def test_claude_coordinator_pane_command_refuses_non_claude_code_runtime(
    tmp_path: Path,
) -> None:
    package = _claude_package(tmp_path)
    hermes_shaped = LaunchPackage(
        content_hash=package.content_hash,
        role="orchestrator",
        runtime="hermes",
        model="gpt-5.6-sol",
        capabilities=package.capabilities,
        instructions_path=package.instructions_path,
        required_skills=(),
        optional_skills=(),
        goal="",
    )

    with pytest.raises(WorkspaceRefused):
        claude_coordinator_pane_command(
            hermes_shaped, "orch", "go", config_dir=Path("/x/.claude")
        )


@pytest.mark.parametrize(
    "bad_name", ["", "two words", "semi;colon", "-leading"]
)
def test_claude_coordinator_pane_command_refuses_bad_session_name(
    tmp_path: Path, bad_name: str
) -> None:
    package = _claude_package(tmp_path)

    with pytest.raises(WorkspaceRefused):
        claude_coordinator_pane_command(
            package, bad_name, "go", config_dir=Path("/x/.claude")
        )


@pytest.mark.parametrize(
    "bad_model", ["", "-leading", "two words", "$(rm -rf /)"]
)
def test_claude_coordinator_pane_command_refuses_bad_model(
    tmp_path: Path, bad_model: str
) -> None:
    package = _claude_package(tmp_path, model=bad_model)

    with pytest.raises(WorkspaceRefused):
        claude_coordinator_pane_command(
            package, "orch", "go", config_dir=Path("/x/.claude")
        )


def test_claude_coordinator_pane_command_refuses_unsafe_config_dir(
    tmp_path: Path,
) -> None:
    package = _claude_package(tmp_path)

    with pytest.raises(WorkspaceRefused):
        claude_coordinator_pane_command(
            package, "orch", "go", config_dir=Path("/x/two words")
        )


def test_claude_coordinator_pane_command_refuses_an_unsafe_instructions_path(
    tmp_path: Path,
) -> None:
    unsafe = tmp_path / "two words"
    unsafe.mkdir()
    package = _claude_package(unsafe)

    with pytest.raises(WorkspaceRefused) as excinfo:
        claude_coordinator_pane_command(
            package, "orch", "go", config_dir=Path("/x/.claude")
        )

    assert excinfo.value.reason == "materialized_package_unsafe_path"


def test_launch_form_requires_the_materialized_file_preflight_does_not(
    tmp_path: Path,
) -> None:
    package = _claude_package(tmp_path)
    package.instructions_path.unlink()

    with pytest.raises(WorkspaceRefused) as excinfo:
        claude_coordinator_pane_command(
            package, "orch", "go", config_dir=Path("/x/.claude")
        )
    assert excinfo.value.reason == "materialized_package_unreadable"

    preflight = claude_coordinator_pane_command(
        package,
        "orch",
        "go",
        config_dir=Path("/x/.claude"),
        require_materialized=False,
    )
    assert f"--append-system-prompt-file {package.instructions_path}" in (
        preflight.command
    )

    package.instructions_path.write_text("", encoding="utf-8")
    with pytest.raises(WorkspaceRefused):
        claude_coordinator_pane_command(
            package, "orch", "go", config_dir=Path("/x/.claude")
        )


def test_a_command_the_port_would_refuse_is_a_typed_refusal(
    tmp_path: Path,
) -> None:
    """Critique C1: the REAL validator runs inside the composer, so an
    over-long command is ``WorkspaceRefused``, never the port's bare
    ``ValueError`` after a workspace was already closed."""

    package = _claude_package(tmp_path)
    too_long = LaunchPackage(
        content_hash=package.content_hash,
        role="orchestrator",
        runtime="claude-code",
        model=package.model,
        capabilities=package.capabilities,
        instructions_path=Path("/" + "/".join(["d" * 200] * 20) + "/i.md"),
        required_skills=(),
        optional_skills=(),
        goal="",
        profile="max-a",
    )

    with pytest.raises(WorkspaceRefused) as excinfo:
        claude_coordinator_pane_command(
            too_long,
            "orch",
            "go",
            config_dir=Path("/x/.claude"),
            require_materialized=False,
        )

    assert excinfo.value.reason == "pane_command_refused"
    assert isinstance(excinfo.value.__cause__, RespawnCommandRefused)


# --- compose_pane_command dispatch -----------------------------------------


def test_compose_pane_command_dispatches_hermes() -> None:
    composed = compose_pane_command(
        "hermes", session_name="orch", package=None
    )

    assert composed == ComposedPaneCommand(command=HERMES_COMMAND, env={})


def test_compose_pane_command_hermes_is_byte_identical_with_a_package() -> None:
    package = _package(model="gpt-5.6-sol")

    assert compose_pane_command(
        "hermes", session_name="orch", package=package
    ).command == hermes_pane_command("orch", package=package)


def test_compose_pane_command_dispatches_claude_code(tmp_path: Path) -> None:
    package = _claude_package(tmp_path)

    composed = compose_pane_command(
        "claude-code",
        session_name="orch",
        package=package,
        kickoff="go",
        profile_config_dir=Path("/x/.claude"),
    )

    assert composed.command.startswith("claude --name orch ")
    assert composed.env == {"CLAUDE_CONFIG_DIR": "/x/.claude"}


def test_compose_pane_command_defaults_the_kickoff(tmp_path: Path) -> None:
    composed = compose_pane_command(
        "claude-code",
        session_name="orch",
        package=_claude_package(tmp_path),
        profile_config_dir=Path("/x/.claude"),
    )

    assert _shlex.split(composed.command)[-1] == DEFAULT_COORDINATOR_KICKOFF


def test_compose_pane_command_claude_code_requires_package() -> None:
    with pytest.raises(WorkspaceRefused):
        compose_pane_command(
            "claude-code",
            session_name="orch",
            package=None,
            kickoff="go",
            profile_config_dir=Path("/x/.claude"),
        )


def test_compose_pane_command_claude_code_requires_profile_config_dir(
    tmp_path: Path,
) -> None:
    package = _claude_package(tmp_path)

    with pytest.raises(WorkspaceRefused) as excinfo:
        compose_pane_command(
            "claude-code",
            session_name="orch",
            package=package,
            kickoff="go",
        )

    assert excinfo.value.reason == "coordinator_profile_unresolved"


def test_compose_pane_command_refuses_unregistered_runtime() -> None:
    with pytest.raises(WorkspaceRefused) as excinfo:
        compose_pane_command("codex", session_name="orch", package=None)

    assert excinfo.value.reason == "unsupported_pane_runtime:codex"


# --- RoleExpectation "contains_pair" mode, on ps-shaped lines ---------------

_COORDINATOR_EXPECTATION = RoleExpectation(
    executable="claude",
    arguments=("--name", "harness-coordinator"),
    mode="contains_pair",
)


def test_contains_pair_proves_the_composed_command_as_ps_prints_it(
    tmp_path: Path,
) -> None:
    """Critique C2: the observed line is the composed command as ``ps``
    shows it -- unquoted, ending in the multi-word shipped kickoff."""

    composed = compose_pane_command(
        "claude-code",
        session_name="harness-coordinator",
        package=_claude_package(tmp_path, unattended=True),
        profile_config_dir=Path("/x/.claude"),
    )
    observed = ps_shaped(composed.command)

    assert "'" not in observed
    assert observed.endswith("your system prompt describes.")
    assert argv_matches_expectation(observed, _COORDINATOR_EXPECTATION)
    assert argv_matches_expectation(
        f"/Users/op/.local/bin/{observed}", _COORDINATOR_EXPECTATION
    )


def test_contains_pair_survives_an_unbalanced_quote_in_the_observed_line() -> None:
    """``ps`` output is not shell syntax: an apostrophe and an escaped
    newline (``\\012``) in a LATER free-text argument must not make a
    genuine pane unprovable (shlex failed closed on exactly this)."""

    observed = (
        "claude --name harness-coordinator --model claude-fable-5 "
        "Read the launcher's inbox\\012then act"
    )
    with pytest.raises(ValueError):
        _shlex.split(observed)

    assert argv_matches_expectation(observed, _COORDINATOR_EXPECTATION)


def test_contains_pair_reads_the_whole_line_not_just_leading_options() -> None:
    """Critique C-A: the leading-options walk is GONE. A real
    cmux-launched pane carries ``--settings <JSON with spaces>`` before
    ``--name``, so bare tokens routinely precede the pair; a walk that
    stopped at the first bare token never reached it.

    The property that actually holds is narrower than the deleted one:
    the adjacent pair is matched ANYWHERE after the executable
    position, so free text -- a prompt or a kickoff -- CAN prove the
    role. What makes that safe is tree-scoping (``correlate_surface``
    anchors on cmux's own surface PIDs and walks only their
    descendants), plus the fact that no pane this repo composes carries
    its prompt inline: it travels by file path, and the kickoff is a
    fixed constant with no ``--name``."""

    assert argv_matches_expectation(
        f"claude --settings {CMUX_SHIM_SETTINGS} --name harness-coordinator "
        "--model claude-fable-5 go",
        _COORDINATOR_EXPECTATION,
    )
    assert argv_matches_expectation(
        "claude kickoff --name harness-coordinator", _COORDINATOR_EXPECTATION
    )


def test_contains_pair_requires_claude_as_argv0_and_the_exact_value() -> None:
    assert argv_matches_expectation(
        "claude --model x --name harness-coordinator extra",
        _COORDINATOR_EXPECTATION,
    )
    assert argv_matches_expectation(
        "claude --dangerously-skip-permissions --name harness-coordinator",
        _COORDINATOR_EXPECTATION,
    )
    assert not argv_matches_expectation(
        "claude --name some-other-name", _COORDINATOR_EXPECTATION
    )
    assert not argv_matches_expectation(
        "claude --name", _COORDINATOR_EXPECTATION
    )
    assert not argv_matches_expectation(
        "notclaude --name harness-coordinator", _COORDINATOR_EXPECTATION
    )
    # Critique M-A: ONE wrapper policy for both modes -- an npm-global
    # install is a node shim, so the interpreter form proves here too,
    # but only when the script at the executable position IS claude.
    assert argv_matches_expectation(
        "node /opt/nvm/bin/claude --name harness-coordinator",
        _COORDINATOR_EXPECTATION,
    )
    assert not argv_matches_expectation(
        "node /opt/nvm/bin/other-tool --name harness-coordinator",
        _COORDINATOR_EXPECTATION,
    )
    assert not argv_matches_expectation(
        "zsh -c claude --name harness-coordinator", _COORDINATOR_EXPECTATION
    )
    assert not argv_matches_expectation("", _COORDINATOR_EXPECTATION)


def test_argv_matches_expectation_exact_mode_unchanged() -> None:
    expectation = RoleExpectation(
        executable="hermes",
        arguments=("chat", "--continue", "orch", "--create-if-missing"),
    )
    assert expectation.mode == "exact"
    assert argv_matches_expectation(
        "hermes chat --continue orch --create-if-missing", expectation
    )
    assert not argv_matches_expectation(
        "hermes chat --continue orch --create-if-missing --extra",
        expectation,
    )


# --- launch through ensure(): the daemon tick's own entry point -------------


@pytest.mark.asyncio
async def test_claude_coordinator_is_proven_and_never_respawned_across_ticks(
    bindings: CmuxSurfaceBindings,
    provider_sessions: ProviderSessionReceipts,
    tmp_path: Path,
) -> None:
    """Critiques C1 + C2 together, through the owner the daemon drives:
    the SHIPPED prompt, a port that runs the REAL validator, and a
    process table shaped like ``ps``. The pane is created once, proven,
    and two further ticks respawn nothing and record nothing new."""

    port = ValidatingWorkspacePort()
    package = _claude_package(
        tmp_path,
        instructions=SHIPPED_COORDINATOR_PROMPT.read_text(encoding="utf-8"),
        unattended=True,
    )
    owner = OrchestratorWorkspaceOwner(
        _claude_lifecycle(
            port, bindings, package=package, provider_sessions=provider_sessions
        )
    )

    state = await owner.start()

    assert owner.last_error is None
    assert state is not None and state.outcome == "created"
    launched = port.created[-1]
    assert validate_respawn_command(launched["lower_command"])
    assert launched["env"] == {
        "CLAUDE_CONFIG_DIR": "/Users/op/.claude-max-a",
        **{name: "orch" for name in SEAT_ENV_NAMES},
    }
    surfaces = await port.workspace_processes(state.workspace_uuid)
    lower_surface = next(
        s for s in surfaces if s.surface_uuid == state.lower.surface_uuid
    )
    proof = owner.lifecycle.role_proof(
        LOWER_ROLE, lower_surface, owner.lifecycle.observed_table()
    )
    assert proof["role_proven"] is True

    for _ in range(2):
        ticked = await owner.tick()
        assert ticked is not None and ticked.outcome == "adopted"
        assert ticked.respawned == ()
    assert port.respawns == []
    assert len(port.created) == 1
    assert port.closed == []

    # Critique M1: one receipt, labelled as the launch marker it is.
    [receipt] = provider_sessions.for_seat("orch", state.generation)
    assert receipt.transport == "claude_code_pane"
    assert receipt.session_ref == "harness-coordinator"
    assert receipt.runtime == "claude-code"


@pytest.mark.asyncio
async def test_coordinator_ceiling_flag_on_carries_the_env_end_to_end(
    bindings: CmuxSurfaceBindings,
    provider_sessions: ProviderSessionReceipts,
    tmp_path: Path,
) -> None:
    """INFRA-553 Token S1, flag on, through the full production path:
    ``OrchestratorWorkspaceLifecycle`` (what ``runtime.py``/``cli.py``
    actually construct) down through ``_compose`` ->
    ``compose_pane_command`` -> ``claude_coordinator_pane_command``.
    Mirrors the flag-off assertion in
    ``test_claude_coordinator_is_proven_and_never_respawned_across_ticks``
    but with the ceiling wired on, proving the launched pane's env
    carries the same ``CLAUDE_CODE_AUTO_COMPACT_WINDOW`` key INFRA-436
    already gives the Builder."""

    port = ValidatingWorkspacePort()
    package = _claude_package(
        tmp_path,
        instructions=SHIPPED_COORDINATOR_PROMPT.read_text(encoding="utf-8"),
        unattended=True,
    )
    owner = OrchestratorWorkspaceOwner(
        _claude_lifecycle(
            port,
            bindings,
            package=package,
            provider_sessions=provider_sessions,
            auto_compact_window=200_000,
        )
    )

    state = await owner.start()

    assert owner.last_error is None
    assert state is not None and state.outcome == "created"
    launched = port.created[-1]
    assert validate_respawn_command(launched["lower_command"])
    assert launched["env"] == {
        "CLAUDE_CONFIG_DIR": "/Users/op/.claude-max-a",
        AUTO_COMPACT_WINDOW_ENV: "200000",
        **{name: "orch" for name in SEAT_ENV_NAMES},
    }


@pytest.mark.asyncio
async def test_the_real_cmux_shim_argv_proves_the_coordinator(
    bindings: CmuxSurfaceBindings,
    tmp_path: Path,
) -> None:
    """Critique C-A, at the entry point the daemon tick uses: cmux's
    wrapper shim injects ``--settings <JSON containing spaces>`` ahead
    of ``--name``, so the pane's ``ps`` line carries BARE tokens before
    the pair. The pane must still be proven -- and respawned zero
    times across two consecutive ticks."""

    port = ValidatingWorkspacePort(cmux_shim=True)
    seat = _claude_lifecycle(
        port,
        bindings,
        package=_claude_package(
            tmp_path,
            instructions=SHIPPED_COORDINATOR_PROMPT.read_text(encoding="utf-8"),
            unattended=True,
        ),
    )

    state = await seat.ensure()

    surfaces = await port.workspace_processes(state.workspace_uuid)
    lower_surface = next(
        s for s in surfaces if s.surface_uuid == state.lower.surface_uuid
    )
    observed = port._pane(state.lower.surface_uuid).command
    assert observed.startswith("claude --settings {")
    assert "cmux hooks feed --source claude" in observed
    assert " --name harness-coordinator " in observed
    proof = seat.role_proof(LOWER_ROLE, lower_surface, seat.observed_table())
    assert proof["role_proven"] is True

    for _ in range(2):
        ticked = await seat.ensure()
        assert ticked.outcome == "adopted"
        assert ticked.respawned == ()
    assert port.respawns == []
    assert len(port.created) == 1


@pytest.mark.asyncio
async def test_a_surviving_wrapper_shell_does_not_prove_a_dead_coordinator(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Critique 3 M-3, at the level where it bites. The role proof now
    matches ``--name <session>`` ANYWHERE after the executable
    position, so the one shape that must still fail is a dead
    Coordinator whose WRAPPER carries the launch string: the login
    shell cmux ran (``/bin/zsh -lic claude --name ...``) and a
    ``sh -c`` re-exec are both in the pane's tree, but no ``claude``
    process is. Neither ``zsh`` nor ``sh`` is an accepted interpreter,
    so nothing sits at an executable position -- the pane is NOT
    proven and is respawned exactly once.

    A sub-agent-shaped child under the LIVE pane (the second half) must
    not change the live result either way.
    """

    session = "harness-coordinator"
    port = SurvivingWrapperPort()
    seat = _claude_lifecycle(
        port, bindings, package=_claude_package(tmp_path), session_name=session
    )
    state = await seat.ensure()
    surface_uuid = state.lower.surface_uuid

    # A sub-agent the live Coordinator spawned: a real extra ``claude``
    # in the very same tree, carrying no ``--name`` pair of its own.
    port.extra_children[surface_uuid] = [
        "claude --print --model claude-haiku-5 subagent task",
        "git status --porcelain",
    ]

    async def proof() -> dict[str, Any]:
        surfaces = await port.workspace_processes(state.workspace_uuid)
        lower = next(
            s for s in surfaces if s.surface_uuid == surface_uuid
        )
        return seat.role_proof(LOWER_ROLE, lower, seat.observed_table())

    assert (await proof())["role_proven"] is True
    live = await seat.ensure()
    assert live.outcome == "adopted"
    assert port.respawns == []

    # Now the Coordinator dies but its wrapper shells survive with the
    # launch string still in their argv.
    port.wrapper_shell[surface_uuid] = (
        f"/bin/zsh -lic claude --name {session} --model claude-fable-5 go"
    )
    port.wrapper_children[surface_uuid] = [
        f"sh -c claude --name {session} --model claude-fable-5 go"
    ]
    port.kill_process(surface_uuid)
    table = seat.observed_table()
    # The pair really is observable -- on the wrapper rows only.
    carriers = [row.command for row in table if f"--name {session}" in row.command]
    assert carriers and all(
        row.split()[0].rsplit("/", 1)[-1] in {"zsh", "sh"} for row in carriers
    ), carriers
    # A ``claude`` process does survive -- the orphaned sub-agent -- but
    # it carries no ``--name`` pair, and the two facts live on different
    # rows, which is exactly what per-command matching must keep apart.
    assert any(
        row.command.split()[0].rsplit("/", 1)[-1] == "claude" for row in table
    )

    assert (await proof())["role_proven"] is False

    recovered = await seat.ensure()
    again = await seat.ensure()

    assert recovered.outcome == "recovered"
    assert again.outcome == "adopted"
    assert len(port.respawns) == 1
    assert port.closed == []


@pytest.mark.asyncio
async def test_a_dead_claude_pane_is_respawned_once_with_the_same_command(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    port = ValidatingWorkspacePort()
    seat = _claude_lifecycle(port, bindings, package=_claude_package(tmp_path))
    state = await seat.ensure()
    port.kill_process(state.lower.surface_uuid)

    recovered = await seat.ensure()
    again = await seat.ensure()

    assert recovered.outcome == "recovered"
    # Critique M4: ``respawn-pane`` takes no environment, so the respawn
    # carries CLAUDE_CONFIG_DIR itself rather than relying on cmux
    # retaining the workspace environment.
    assert [command for _ref, command in port.respawns] == [
        "env CLAUDE_CONFIG_DIR=/Users/op/.claude-max-a "
        + port.created[0]["lower_command"]
    ]
    assert again.outcome == "adopted"
    assert again.generation == state.generation
    assert len(port.respawns) == 1


@pytest.mark.asyncio
async def test_a_hermes_respawn_is_the_launch_command_byte_for_byte(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = ValidatingWorkspacePort()
    seat = _hermes_lifecycle(port, bindings)
    state = await seat.ensure()
    port.kill_process(state.lower.surface_uuid)

    await seat.ensure()

    assert [command for _ref, command in port.respawns] == [HERMES_COMMAND]


def test_lower_expectation_is_contains_pair_for_claude_code(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    seat = _claude_lifecycle(
        FakeWorkspacePort(), bindings, package=_claude_package(tmp_path)
    )

    assert seat.lower_expectation == _COORDINATOR_EXPECTATION


@pytest.mark.asyncio
async def test_an_unresolvable_frozen_profile_is_a_typed_refusal_at_launch(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Critiques I1/M6: the registry's own lookup error never escapes,
    and the lifecycle stays constructible -- so ``adopt-binding`` can
    still move the role off this generation."""

    port = ValidatingWorkspacePort()
    seat = _claude_lifecycle(
        port,
        bindings,
        package=_claude_package(tmp_path, profile="gone"),
    )
    assert seat.lower_expectation == _COORDINATOR_EXPECTATION

    with pytest.raises(WorkspaceRefused) as excinfo:
        await seat.ensure()

    assert excinfo.value.reason == "coordinator_profile_unresolved"
    assert port.created == []
    assert bindings.active_orchestrator() is None


@pytest.mark.asyncio
async def test_a_failed_create_leaves_the_active_expectation_untouched(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Critique M3: the successor's runtime/env/command are committed
    only after the workspace exists and its binding is durable."""

    port = ValidatingWorkspacePort()
    claude = _claude_package(tmp_path)
    seat = _claude_lifecycle(
        port,
        bindings,
        package=None,
        package_resolver=lambda generation: None if generation == 1 else claude,
        session_name="orch",
    )
    created = await seat.ensure()
    port.workspaces.pop(created.workspace_uuid)
    port.fail_creates = 1

    with pytest.raises(CmuxUnavailable):
        await seat.ensure()

    assert seat.hermes_command == HERMES_COMMAND
    assert seat.lower_expectation.mode == "exact"
    assert seat.package is None
    active = bindings.active_orchestrator()
    assert active is not None and active.generation == 1

    recovered = await seat.ensure()
    assert recovered.generation == 2
    assert seat.lower_expectation.mode == "contains_pair"
    assert len(await port.live_workspace_uuids()) == 1


@pytest.mark.asyncio
async def test_a_rebuild_that_cannot_compose_never_closes_the_incumbent(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Critique C1, the ``ensure`` rebuild path: the successor is
    composed and validated BEFORE ``close_workspace``."""

    port = ValidatingWorkspacePort()
    unlaunchable = _claude_package(tmp_path, profile="gone")
    seat = _claude_lifecycle(
        port,
        bindings,
        package=None,
        package_resolver=(
            lambda generation: None if generation == 1 else unlaunchable
        ),
        session_name="orch",
    )
    created = await seat.ensure()
    port.drop_pane(created.workspace_uuid, created.lower.surface_uuid)

    owner = OrchestratorWorkspaceOwner(seat)
    assert await owner.tick() is None

    assert "coordinator_profile_unresolved" in (owner.last_error or "") or (
        "frozen profile alias" in (owner.last_error or "")
    )
    assert port.closed == []
    assert created.workspace_uuid in await port.live_workspace_uuids()
    active = bindings.active_orchestrator()
    assert active is not None and active.binding_id == created.binding_id


@pytest.mark.asyncio
async def test_the_owner_absorbs_a_port_value_error_as_a_typed_diagnostic(
    bindings: CmuxSurfaceBindings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Critique C1: ``RespawnCommandRefused`` is a ``ValueError``; from
    ``start()`` it would abort daemon startup, from the suppressed tick
    it would skip every later maintenance step."""

    port = FakeWorkspacePort()
    owner = OrchestratorWorkspaceOwner(
        OrchestratorWorkspaceLifecycle(
            port=port,
            bindings=bindings,
            repo_root=REPO_ROOT,
            state_dir=STATE_DIR,
            name="orch",
            title="Orchestrator",
            lineage=port,
        )
    )

    async def refusing(**kwargs: Any) -> Any:
        raise RespawnCommandRefused("a pane command must be one bounded line")

    monkeypatch.setattr(port, "create_console_workspace", refusing)

    assert await owner.start() is None
    assert await owner.tick() is None
    assert owner.last_error is not None
    assert owner.last_error.startswith(
        "workspace_reconcile_refused: RespawnCommandRefused"
    )
    assert bindings.active_orchestrator() is None


# --- the claude-code launch marker (critique M1) ----------------------------


@pytest.mark.asyncio
async def test_claude_launch_marker_acknowledges_on_matching_digest(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    seat = _claude_lifecycle(
        FakeWorkspacePort(), bindings, package=_claude_package(tmp_path)
    )

    assert (
        await seat._acknowledge_claude_coordinator_marker()
        == "harness-coordinator"
    )


@pytest.mark.asyncio
async def test_claude_launch_marker_refuses_digest_mismatch(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    seat = _claude_lifecycle(
        FakeWorkspacePort(),
        bindings,
        package=_claude_package(tmp_path, instructions_sha256="0" * 64),
    )

    assert await seat._acknowledge_claude_coordinator_marker() is None


@pytest.mark.asyncio
async def test_claude_launch_marker_refuses_a_package_with_no_digest(
    bindings: CmuxSurfaceBindings,
    provider_sessions: ProviderSessionReceipts,
    tmp_path: Path,
) -> None:
    """It used to pass ANY non-empty file when no digest was recorded."""

    port = ValidatingWorkspacePort()
    seat = _claude_lifecycle(
        port,
        bindings,
        package=_claude_package(tmp_path, record_digest=False),
        provider_sessions=provider_sessions,
    )

    state = await seat.ensure()

    assert await seat._acknowledge_claude_coordinator_marker() is None
    assert list(provider_sessions.for_seat("orch", state.generation)) == []


@pytest.mark.asyncio
async def test_claude_launch_marker_refuses_missing_file(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    package = _claude_package(tmp_path)
    seat = _claude_lifecycle(FakeWorkspacePort(), bindings, package=package)
    package.instructions_path.unlink()

    assert await seat._acknowledge_claude_coordinator_marker() is None


@pytest.mark.asyncio
async def test_hermes_runtime_never_uses_the_claude_marker(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    called = False

    async def spy(session_id: str) -> str | None:
        nonlocal called
        called = True
        return "acked"

    seat = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        console_url=CONSOLE_URL,
        lineage=port,
        session_acknowledger=spy,
        acknowledge_attempts=1,
    )

    result = await seat._acknowledge_session()

    assert called is True
    assert result == "acked"


# --- adopt_binding: identity and target selection ---------------------------
# (The production entry point, ``orchestrator-workspace adopt-binding``, and
# its crash/replay/rollback/fence cases are driven in tests/test_cli.py over
# the real package store. These cover the lifecycle's own decisions with a
# scripted ``adoption`` read.)


@dataclass(frozen=True)
class _Adoption:
    desired_content_hash: str | None
    delivered_content_hash: str | None


def _adoption(
    desired: str | None, delivered: dict[int, str]
) -> Callable[[int], _Adoption]:
    return lambda generation: _Adoption(desired, delivered.get(generation))


def _hermes_lifecycle(
    port: FakeWorkspacePort,
    bindings: CmuxSurfaceBindings,
    **kwargs: Any,
) -> OrchestratorWorkspaceLifecycle:
    return _claude_lifecycle(
        port, bindings, package=None, session_name="orch", **kwargs
    )


@pytest.mark.asyncio
async def test_adopt_binding_refuses_stale_expected_generation_zero_writes(
    bindings: CmuxSurfaceBindings, database: Database
) -> None:
    port = ValidatingWorkspacePort()
    seat = _hermes_lifecycle(port, bindings)
    created = await seat.ensure()
    events_before = database.scalar("SELECT count(*) FROM events")

    with pytest.raises(WorkspaceRefused) as excinfo:
        await seat.adopt_binding(
            adoption=_adoption("new-hash", {1: "old-hash"}),
            expected_generation=99,
        )

    assert excinfo.value.reason == "binding_generation_stale"
    active = bindings.active_orchestrator()
    assert active is not None
    assert (active.generation, active.binding_id) == (1, created.binding_id)
    assert len(port.created) == 1
    assert port.closed == []
    assert database.scalar("SELECT count(*) FROM events") == events_before


@pytest.mark.asyncio
async def test_adopt_binding_refuses_when_no_active_binding(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = ValidatingWorkspacePort()
    seat = _hermes_lifecycle(port, bindings)

    with pytest.raises(WorkspaceRefused) as excinfo:
        await seat.adopt_binding(adoption=_adoption("x", {}))

    assert excinfo.value.reason == "orchestrator_unbound"
    assert port.created == []
    assert port.closed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("desired", ["same-hash", None])
async def test_adopt_binding_unchanged_is_a_true_no_op(
    bindings: CmuxSurfaceBindings, database: Database, desired: str | None
) -> None:
    """Equal hashes, or nothing configured to adopt at all."""

    port = ValidatingWorkspacePort()
    seat = _hermes_lifecycle(port, bindings)
    created = await seat.ensure()
    events_before = database.scalar("SELECT count(*) FROM events")

    result = await seat.adopt_binding(
        adoption=_adoption(desired, {1: "same-hash"})
    )

    assert result == AdoptBindingResult(
        outcome="unchanged",
        generation=created.generation,
        workspace_uuid=created.workspace_uuid,
        binding_id=created.binding_id,
    )
    assert len(port.created) == 1
    assert port.closed == []
    assert database.scalar("SELECT count(*) FROM events") == events_before


@pytest.mark.asyncio
async def test_adopt_binding_rebuilds_once_and_a_second_adopter_is_unchanged(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Competing/duplicate adopters, serialized by the fence: the second
    one re-reads the NOW-active generation through ``adoption`` and
    finds nothing to do -- never a second rebuild from stale hashes."""

    port = ValidatingWorkspacePort()
    claude = _claude_package(tmp_path)
    bound: dict[int, str] = {1: "hermes-hash"}

    def resolver(generation: int) -> LaunchPackage | None:
        if generation == 1:
            return None
        bound[generation] = "claude-hash"
        return claude

    first_adopter = _hermes_lifecycle(port, bindings, package_resolver=resolver)
    created = await first_adopter.ensure()
    second_adopter = _hermes_lifecycle(port, bindings, package_resolver=resolver)

    first = await first_adopter.adopt_binding(
        adoption=_adoption("claude-hash", bound), expected_generation=1
    )
    second = await second_adopter.adopt_binding(
        adoption=_adoption("claude-hash", bound)
    )

    assert first.outcome == "rebuilt"
    assert (first.generation, first.skipped_generations) == (2, ())
    assert port.closed == [created.workspace_uuid]
    assert len(port.created) == 2
    assert port.created[-1]["lower_command"].startswith("claude --name orch ")
    assert second == AdoptBindingResult(
        outcome="unchanged",
        generation=2,
        workspace_uuid=first.workspace_uuid,
        binding_id=first.binding_id,
    )
    assert len(port.created) == 2
    # The loser holding the OLD generation number is refused, zero-write.
    with pytest.raises(WorkspaceRefused) as excinfo:
        await second_adopter.adopt_binding(
            adoption=_adoption("claude-hash", bound), expected_generation=1
        )
    assert excinfo.value.reason == "binding_generation_stale"
    assert await port.live_workspace_uuids() == frozenset(
        {first.workspace_uuid}
    )


@pytest.mark.asyncio
async def test_adopt_binding_refuses_an_unresolvable_desired_package(
    bindings: CmuxSurfaceBindings, database: Database
) -> None:
    """INFRA-395 correction 5688ee45, packet 1: ``adoption_state``
    reports an UNRESOLVABLE desired package with the same ``None`` hash
    it reports an unconfigured one with, so ``unchanged`` was a silent
    success on exactly the drift ``roles status`` reports. The
    zero-write previewer separates the two: here it raises, so the
    adoption refuses with that typed reason and writes nothing."""

    port = ValidatingWorkspacePort()
    previewed: list[int] = []

    def previewer(generation: int | None) -> LaunchPackage | None:
        previewed.append(generation)
        raise WorkspaceRefused(
            "the orchestrator role package the current topology "
            "resolves could not be previewed: no such file: "
            "prompts/claude-coordinator.md; cleared by "
            "'runtime-activate --apply'",
            reason="orchestrator_package_unbound",
        )

    seat = _hermes_lifecycle(port, bindings, package_previewer=previewer)
    created = await seat.ensure()
    events_before = database.scalar("SELECT count(*) FROM events")

    with pytest.raises(WorkspaceRefused) as excinfo:
        await seat.adopt_binding(adoption=_adoption(None, {1: "hermes-hash"}))

    assert excinfo.value.reason == "orchestrator_package_unbound"
    # Critique 5eeaada8 MINOR-2: the DESIRED resolution, not a
    # generation -- a prebound successor must not be able to answer.
    assert previewed == [None]
    active = bindings.active_orchestrator()
    assert active is not None
    assert (active.generation, active.binding_id) == (1, created.binding_id)
    assert len(port.created) == 1
    assert port.closed == []
    assert database.scalar("SELECT count(*) FROM events") == events_before


@pytest.mark.asyncio
async def test_adopt_binding_refuses_an_unresolvable_desired_package_with_a_prebound_successor(  # noqa: E501
    bindings: CmuxSurfaceBindings, database: Database, tmp_path: Path
) -> None:
    """Critique 5eeaada8 MINOR-2: the same silent success, one shape
    deeper. The previewer that separates "unconfigured" from
    "unresolvable" used to be asked about generation N+1, and
    ``preview_orchestrator_package`` answers an ALREADY-BOUND
    generation from its frozen snapshot without ever re-resolving the
    topology. So a prebound successor (the write-ahead row an
    interrupted rebuild leaves) made the probe succeed, ``adopt_binding``
    returned ``unchanged`` and the CLI exited 0 -- on exactly the drift
    ``roles status`` reports. The probe asks the DESIRED resolution
    instead, so the prebound row cannot answer for it. Wired to the
    real production previewer, not a double."""

    from hermes_orchestrator.runtime import (
        preview_orchestrator_package,
        resolve_orchestrator_package,
    )

    settings = _configured_settings(tmp_path)
    port = ValidatingWorkspacePort()
    seat = _hermes_lifecycle(
        port,
        bindings,
        package_previewer=(
            lambda generation: preview_orchestrator_package(
                settings, database=database, generation=generation
            )
        ),
    )
    created = await seat.ensure()
    # The write-ahead bind of an interrupted rebuild: generation 2 is
    # already bound to a real package snapshot.
    assert (
        resolve_orchestrator_package(
            settings, database=database, cmux_bindings=bindings, generation=2
        )
        is not None
    )
    # ...and the desired package then stops resolving (the activated
    # runtime rolled back under it), so ``adoption`` reports a ``None``
    # desired hash -- indistinguishable from "nothing configured".
    (tmp_path / "prompts" / "hermes-orchestrator.md").unlink()
    events_before = database.scalar("SELECT count(*) FROM events")

    with pytest.raises(WorkspaceRefused) as excinfo:
        await seat.adopt_binding(adoption=_adoption(None, {1: "hermes-hash"}))

    assert excinfo.value.reason == "orchestrator_package_unbound"
    active = bindings.active_orchestrator()
    assert active is not None
    assert (active.generation, active.binding_id) == (1, created.binding_id)
    assert len(port.created) == 1
    assert port.closed == []
    assert database.scalar("SELECT count(*) FROM events") == events_before


@pytest.mark.asyncio
async def test_adopt_binding_preflight_refusal_is_zero_write(
    bindings: CmuxSurfaceBindings, database: Database, tmp_path: Path
) -> None:
    """Critique C1: the successor's command is composed and validated
    from a write-free preview BEFORE anything is bound or closed."""

    port = ValidatingWorkspacePort()
    resolved: list[int] = []

    def resolver(generation: int) -> LaunchPackage | None:
        resolved.append(generation)
        return None

    seat = _hermes_lifecycle(
        port,
        bindings,
        package_resolver=resolver,
        package_previewer=lambda generation: _claude_package(
            tmp_path, profile="gone"
        ),
    )
    created = await seat.ensure()
    resolved.clear()
    events_before = database.scalar("SELECT count(*) FROM events")

    with pytest.raises(WorkspaceRefused) as excinfo:
        await seat.adopt_binding(
            adoption=_adoption("claude-hash", {1: "hermes-hash"})
        )

    assert excinfo.value.reason == "coordinator_profile_unresolved"
    assert resolved == []  # the successor was never bound
    assert port.closed == []
    assert len(port.created) == 1
    assert created.workspace_uuid in await port.live_workspace_uuids()
    active = bindings.active_orchestrator()
    assert active is not None and active.binding_id == created.binding_id
    assert database.scalar("SELECT count(*) FROM events") == events_before


@pytest.mark.asyncio
async def test_adopt_binding_steps_over_a_disagreeing_prebound_successor(
    bindings: CmuxSurfaceBindings, tmp_path: Path
) -> None:
    """Recovery for a successor prebound with an abandoned/unlaunchable
    package: it was never launched, so the rebuild targets the first
    generation above it -- even when the ACTIVE generation already
    matches the topology."""

    port = ValidatingWorkspacePort()
    good = _claude_package(tmp_path)
    resolved: list[int] = []

    def resolver(generation: int) -> LaunchPackage | None:
        resolved.append(generation)
        return None if generation == 1 else good

    seat = _hermes_lifecycle(port, bindings, package_resolver=resolver)
    created = await seat.ensure()
    resolved.clear()

    result = await seat.adopt_binding(
        adoption=_adoption("good", {1: "good", 2: "poisoned"})
    )

    assert result.outcome == "rebuilt"
    assert result.generation == 3
    assert result.skipped_generations == (2,)
    assert resolved == [3]
    assert port.closed == [created.workspace_uuid]
    active = bindings.active_orchestrator()
    assert active is not None and active.generation == 3
    assert bindings.next_orchestrator_generation() == 4


@pytest.mark.asyncio
async def test_adopt_binding_refuses_when_marked(
    bindings: CmuxSurfaceBindings,
) -> None:
    port = FakeWorkspacePort()
    seat = OrchestratorWorkspaceLifecycle(
        port=port,
        bindings=bindings,
        repo_root=REPO_ROOT,
        state_dir=STATE_DIR,
        name="orch",
        title="Orchestrator",
        console_url=CONSOLE_URL,
        lineage=port,
        inside_marked_pane=True,
    )

    with pytest.raises(WorkspaceRefused) as excinfo:
        await seat.adopt_binding(adoption=_adoption("x", {1: "y"}))
    # INFRA-395 correction 5688ee45, packet 2: its own reason code, so
    # the CLI never falls back to the untyped
    # ``orchestrator_binding_adopt_refused``; and the message tells the
    # refused session to raise a decision. Critique 5eeaada8 MINOR-1:
    # pin what the message SAYS plus the property (it never instructs
    # the refused Coordinator to stop the daemon, in any wording), not
    # one substring the text could walk around -- "with the daemon
    # stopped" passed the old `"stop the daemon" not in ...` pin.
    message = str(excinfo.value)
    assert excinfo.value.reason == "orchestrator_pane_marked"
    assert "raise it as an operator decision" in message
    assert "docs/operations/role-runtime-switch.md" in message
    assert "stop" not in message.lower()  # in ANY wording
    assert "outside this pane" in message
    assert port.created == []


def test_replace_commits_an_explicit_successor_generation(
    bindings: CmuxSurfaceBindings,
) -> None:
    first = bindings.bind_orchestrator(
        CmuxSurfaceRef(workspace_uuid="ws-a", surface_uuid="surf-a"),
        session_id="orch",
    )

    with pytest.raises(CmuxBindingConflict):
        bindings.replace(
            first.binding_id,
            CmuxSurfaceRef(workspace_uuid="ws-b", surface_uuid="surf-b"),
            reason="test",
            successor_generation=1,
        )
    assert bindings.active_orchestrator() == first

    successor = bindings.replace(
        first.binding_id,
        CmuxSurfaceRef(workspace_uuid="ws-b", surface_uuid="surf-b"),
        reason="test",
        successor_generation=3,
    )

    assert successor.generation == 3
    assert bindings.get(first.binding_id).state == "stale"
    assert bindings.next_orchestrator_generation() == 4
